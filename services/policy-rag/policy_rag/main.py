"""Policy RAG search API (port 8003).

Run:  uv run uvicorn policy_rag.main:app --port 8003 --reload
Docs: http://localhost:8003/docs  (Authorize with a token from `uv run python scripts/dev_token.py`)

Every request:  JWT -> AccessContext -> Chroma pre-filter -> RetrievalGuard -> audit -> results.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from contextlib import asynccontextmanager
from datetime import date
from typing import Callable

from dotenv import load_dotenv
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from guardrails import AuthError, Principal, scan_injection, verify_token
from guardrails.audit import AuditError, AuditLog
from guardrails.auth import jwt_secret
from sanitization import Sanitizer

from .access import AccessContext
from .config import Settings
from .guard import RetrievalGuard, RetrievedChunk
from .index import Embedder, OnnxMiniLM, PolicyIndex, collection_name, open_client
from .models import Health, PolicyResult, SearchRequest, SearchResponse

READ_ROLES = ("claims_agent", "adjuster", "senior_adjuster", "clinical_reviewer", "auditor")
CHUNK_ID_RE = re.compile(r"^[A-Z0-9-]{2,40}::[0-9.]{1,12}::\d{1,3}$")
ON_BEHALF_RE = re.compile(r"^[A-Za-z0-9._@-]{1,100}$")

_bearer = HTTPBearer(auto_error=False, description="Dev JWT: uv run python scripts/dev_token.py <user> <role>")
_query_sanitizer = Sanitizer()  # label mode: PII in a query is removed, never needed for search


def create_app(settings: Settings | None = None, embedder_factory: Callable[[], Embedder] = OnnxMiniLM) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        s = settings or Settings.from_env()
        jwt_secret(s.jwt_secret)  # fail at startup, not on the first request
        embedder = embedder_factory()
        index = PolicyIndex(open_client(s.chroma_path), embedder)
        stats = index.stats(s.tenant_id)
        if not stats["chunks"]:
            raise RuntimeError(
                f"no policy index for tenant {s.tenant_id} in {s.chroma_path}. "
                "Run: uv run python -m policy_rag.prepare; uv run python -m policy_rag.index"
            )
        if stats["embedding_model"] != embedder.name:
            raise RuntimeError(
                f"index {collection_name(s.tenant_id)} was built with {stats['embedding_model']}, "
                f"not {embedder.name}. Re-run policy_rag.index"
            )
        app.state.settings = s
        app.state.index = index
        app.state.guard = RetrievalGuard()
        app.state.audit = AuditLog(s.audit_log, service="policy-rag")
        yield

    app = FastAPI(
        title="Policy RAG (mock)",
        version="0.1.0",
        description="Guarded policy search. Access comes from the login token; every result passes the retrieval guard.",
        lifespan=lifespan,
    )

    # ---------------------------------------------------------------- auth

    def principal(request: Request, creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> Principal:
        if creds is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing bearer token", {"WWW-Authenticate": "Bearer"})
        try:
            return verify_token(creds.credentials, secret=request.app.state.settings.jwt_secret)
        except AuthError:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid token", {"WWW-Authenticate": "Bearer"})

    def reader(p: Principal = Depends(principal)) -> Principal:
        if not p.has_any(*READ_ROLES):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "role not allowed")
        return p

    def on_behalf(value: str | None) -> str | None:
        """Reviewer the agent works for. Recorded in the audit log only; grants nothing."""
        if value is None:
            return None
        if not ON_BEHALF_RE.match(value):
            raise HTTPException(422, "invalid X-On-Behalf-Of")
        return value

    def context(request: Request, p: Principal, plan_id: str | None, service_date: date | None) -> AccessContext:
        # Tenant, roles and clearance: from the token and config, never from the request body.
        return AccessContext(
            user_id=p.subject,
            roles=p.roles,
            tenant_id=request.app.state.settings.tenant_id,
            purpose="payment",
            plan_id=plan_id,
            service_date=service_date.isoformat() if service_date else None,
        )

    def audit(request: Request, event: str, **fields) -> None:
        try:
            request.app.state.audit.record(event, **fields)
        except AuditError:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "audit unavailable; results not returned")

    def to_result(c: RetrievedChunk) -> PolicyResult:
        m = c.metadata
        return PolicyResult(
            citation=m["citation"], chunk_id=c.id, doc_id=m["doc_id"], doc_type=m.get("doc_type", ""),
            section=m["section"], section_title=m.get("section_title", ""), quote=c.text,
            page_start=m.get("page_start", 0), page_end=m.get("page_end", 0),
            effective_date=m.get("effective_date"), end_date=m.get("end_date"), score=c.score,
        )

    # -------------------------------------------------------------- routes

    @app.get("/health", response_model=Health, tags=["ops"])
    def health(request: Request) -> Health:
        stats = request.app.state.index.stats(request.app.state.settings.tenant_id)
        return Health(status="ok", **stats)

    @app.post("/search", response_model=SearchResponse, tags=["policy"])
    def search(
        request: Request,
        body: SearchRequest = Body(...),
        x_on_behalf_of: str | None = Header(None, alias="X-On-Behalf-Of"),
        p: Principal = Depends(reader),
    ):
        """Policy sections for the agent's `searchPolicy` tool, after the retrieval guard."""
        behalf = on_behalf(x_on_behalf_of)
        ctx = context(request, p, body.plan_id, body.service_date)

        # The query is written by the LLM: drop any PII before it is embedded or logged.
        clean = _query_sanitizer.sanitize_text(body.query)
        injection = scan_injection(body.query)

        hits = request.app.state.index.search(clean.text, ctx, k=body.k, fetch_k=body.k * 3)
        guarded = request.app.state.guard.apply(hits, ctx)
        results = guarded.allowed[: body.k]
        search_id = str(uuid.uuid4())

        audit(
            request, "policy_search", search_id=search_id, actor=p.subject, roles=sorted(p.roles),
            on_behalf_of=behalf, query_sha256=hashlib.sha256(clean.text.encode()).hexdigest(),
            query_chars=len(body.query), query_pii_redacted=len(clean.findings),
            query_injection_flagged=injection.flagged, query_injection_rules=injection.rules,
            plan_id=body.plan_id, service_date=body.service_date, k=body.k,
            returned=[c.id for c in results], blocked=guarded.blocked, pii_redacted=guarded.pii_redacted,
        )
        return SearchResponse(
            search_id=search_id,
            results=[to_result(c) for c in results],
            blocked=len(guarded.blocked),
            query_pii_redacted=len(clean.findings),
        )

    @app.get("/chunks/{chunk_id}", response_model=PolicyResult, tags=["policy"])
    def get_chunk(
        request: Request,
        chunk_id: str,
        plan_id: str | None = Query(None, pattern=r"^[A-Z0-9-]{3,40}$"),
        service_date: date | None = Query(None),
        x_on_behalf_of: str | None = Header(None, alias="X-On-Behalf-Of"),
        p: Principal = Depends(reader),
    ):
        """One cited section (e.g. `GOLD-PPO-EOC-2026::7.4::0`), through the same guard.
        Not found and not allowed look the same (404)."""
        behalf = on_behalf(x_on_behalf_of)
        ctx = context(request, p, plan_id, service_date)
        chunk = request.app.state.index.get(chunk_id, ctx) if CHUNK_ID_RE.match(chunk_id) else None
        guarded = request.app.state.guard.apply([chunk], ctx) if chunk else None
        found = bool(guarded and guarded.allowed)
        audit(
            request, "policy_chunk_read", actor=p.subject, roles=sorted(p.roles), on_behalf_of=behalf,
            chunk_id=chunk_id, returned=found, blocked=guarded.blocked if guarded else [],
        )
        if not found:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "policy section not found")
        return to_result(guarded.allowed[0])

    return app


load_dotenv()
app = create_app()
