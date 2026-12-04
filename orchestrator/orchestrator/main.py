"""Orchestrator API (Step 2.8): the one API the workbench calls. FastAPI on :8000.

    uv run uvicorn orchestrator.main:app --port 8000      # Swagger: http://localhost:8000/docs

    POST /auth/login                  dev only: a JWT for a fixed demo user (never a chosen role)
    GET  /auth/demo-users             dev only: the users login accepts (the workbench's login page)
    GET  /claims                      work queue (claims-api, with the caller's token)
    GET  /claims/{claim_id}           claim detail; adjusters also get the member's contact details
    POST /agent/run/{claim_id}        start an AI review in the background → 202 {thread_id}
    GET  /agent/{thread_id}           queued | running | awaiting_decision | decided | failed (+ evidence)
    GET  /claims/{claim_id}/review    the claim's latest review, also after a restart
    POST /agent/{thread_id}/resume    the human decision {action, reason} (the only way a claim changes)
    GET  /audit?claim_id=             auditor only: the claim's audit trail, related rows, the chain check

- Every route but login and health needs a bearer token; who may call what is
  one table, guardrails.rbac. The services check roles again themselves.
- The caller's own token is forwarded for everything done for that person
  (queue, claim, PII, decision), so each service sees and audits the real
  person. The agent keeps its own `claims_agent` identity for its tools.
- Reviews run in a small thread pool (default 2 at once, 10 waiting at most,
  one per claim): a review takes minutes on Groq, longer than a browser waits.
- Errors are a short code and a safe message; downstream refusals keep their
  status (403/409) and reason, anything else is 502/503 with no internals.
- No CORS: the workbench (Streamlit) calls this API from its server, so no
  browser origin is allowed. The token travels in the Authorization header,
  never a cookie. Every response is `Cache-Control: no-store`.

POC: dev login with demo users and no password. Production: the identity
provider (OIDC) issues tokens; this API only verifies them.
"""

from __future__ import annotations

import logging
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

from dotenv import load_dotenv
from fastapi import Body, Depends, FastAPI, HTTPException, Path, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from langchain_core.language_models import BaseChatModel
from langgraph.checkpoint.base import BaseCheckpointSaver
from pydantic import BaseModel, ConfigDict, Field

from guardrails import AuditError, AuditLog, AuthError, Principal, create_token, verify_token
from guardrails.auth import jwt_secret
from guardrails.rbac import allowed, roles_for

from .agent import ServiceClients, ServiceSettings
from .agent.auditing import open_audit
from .agent.graph import build_graph, resume_review, start_review
from .agent.hitl import open_checkpointer
from .agent.tools import CLAIM_ID_RE
from .llm import LLMConfigError, LLMSettings, get_llm

log = logging.getLogger("orchestrator.api")

# Fixed demo users: login picks a user, never a role. Never claims_agent.
DEMO_USERS: dict[str, str] = {
    "alice": "adjuster",
    "bob": "adjuster",
    "sam": "senior_adjuster",
    "carol": "clinical_reviewer",
    "ada": "auditor",
}
THREAD_ID_RE = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
CLAIM_ID_PATTERN = CLAIM_ID_RE.pattern
PII_PURPOSE = "payment"


@dataclass(frozen=True)
class ApiSettings:
    jwt_secret: str | None = None  # None: $JWT_SECRET
    dev_login: bool = False
    token_ttl_minutes: int = 30
    cors_origins: tuple[str, ...] = ()  # browser origins allowed to call the API; none (server-side workbench)
    max_concurrent_reviews: int = 2
    max_pending_reviews: int = 10  # queued + running

    @classmethod
    def from_env(cls) -> "ApiSettings":
        return cls(
            jwt_secret=os.environ.get("JWT_SECRET") or None,
            dev_login=os.environ.get("DEV_LOGIN", "false").strip().lower() == "true",
            max_concurrent_reviews=int(os.environ.get("MAX_CONCURRENT_REVIEWS", cls.max_concurrent_reviews)),
        )


# ------------------------------------------------------------------ schemas


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LoginIn(_Strict):
    username: str = Field(min_length=1, max_length=50, examples=["alice"],
                          description="A demo user: alice or bob (adjuster), sam (senior_adjuster), "
                                      "carol (clinical_reviewer), ada (auditor)")


class DemoUser(_Strict):
    user: str
    role: str


class LoginOut(_Strict):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
    user: str
    role: str


class DecisionIn(_Strict):
    """The reviewer is the login token's subject, never a field here."""

    action: Literal["APPROVE", "DENY", "PEND"]
    reason: str = Field(min_length=3, max_length=1000, examples=["No prior authorization on file."])


class RunAccepted(_Strict):
    thread_id: str
    claim_id: str
    status: Literal["queued"] = "queued"
    poll: str


ReviewStatus = Literal["queued", "running", "awaiting_decision", "decided", "failed"]


class ReviewOut(_Strict):
    thread_id: str
    claim_id: str | None
    status: ReviewStatus
    run_status: str | None = None  # how the agent finished: completed, llm_error, ...
    stop_reason: str | None = None
    recommendation: dict[str, Any] | None = None
    review: dict[str, Any] | None = None  # what the reviewer is shown while paused
    decision: dict[str, Any] | None = None
    last_refusal: dict[str, Any] | None = None
    # What the agent saw: each policy passage it retrieved (once), and each tool call's outcome.
    evidence: list[dict[str, Any]] | None = None
    tool_log: list[dict[str, Any]] | None = None
    error: str | None = None  # failed runs: a short code only
    started_by: str | None = None
    started_at: str | None = None


class DecisionOut(_Strict):
    thread_id: str
    claim_id: str | None
    decision: dict[str, Any]


class ChainOut(_Strict):
    ok: bool
    rows: int
    head_seq: int
    head_hash: str
    first_bad_seq: int | None
    problem: str | None


class AuditOut(_Strict):
    claim_id: str
    entries: list[dict[str, Any]]
    # Rows without this claim ID that belong to its trail (Step 3.5), each with `link`:
    # "search" (a policy search the claim's analyses made) or "member" (the member's contact details viewed).
    related: list[dict[str, Any]] = []
    related_complete: bool = True  # False when the claim's member could not be looked up
    chain: ChainOut


# ------------------------------------------------------------------ jobs


@dataclass
class Job:
    thread_id: str
    claim_id: str
    started_by: str
    started_at: str
    status: Literal["queued", "running", "done", "failed"] = "queued"
    error: str | None = None


@dataclass
class Jobs:
    """Reviews started by this process. The checkpoint is the record; this only tracks what's in flight."""

    by_thread: dict[str, Job] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def active(self) -> list[Job]:
        return [j for j in self.by_thread.values() if j.status in ("queued", "running")]


def _error_code(exc: Exception) -> str:
    if isinstance(exc, AuditError):
        return "audit_unavailable"
    if isinstance(exc, LLMConfigError):
        return "llm_not_configured"
    return "review_failed"


# ------------------------------------------------------------------ app


def create_app(
    settings: ApiSettings | None = None,
    *,
    llm: BaseChatModel | None = None,
    llm_provider: str | None = None,
    model: str | None = None,
    clients: ServiceClients | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
    audit: AuditLog | None = None,
) -> FastAPI:
    """The API. Everything defaults from the environment; tests pass their own pieces."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        s = settings or ApiSettings.from_env()
        jwt_secret(s.jwt_secret)  # fail at startup, not on the first request
        st = app.state
        st.settings = s
        st.audit = audit if audit is not None else open_audit()  # needs AUDIT_KEY: fails at startup
        st.clients = clients or ServiceClients(ServiceSettings.from_env())
        st.checkpointer = checkpointer if checkpointer is not None else open_checkpointer()
        st.graph = build_graph(None, st.checkpointer)  # reads and resumes; never calls the LLM
        st.jobs = Jobs()
        st.pool = ThreadPoolExecutor(max_workers=s.max_concurrent_reviews, thread_name_prefix="review")
        st.llm = (llm, llm_provider, model) if llm is not None else None
        st.llm_lock = threading.Lock()
        try:
            yield
        finally:
            st.pool.shutdown(wait=False, cancel_futures=True)
            if clients is None:
                st.clients.close()
            if checkpointer is None:
                st.checkpointer.conn.close()

    app = FastAPI(
        title="AI Claims Assistant — Orchestrator API",
        version="0.1.0",
        description="Workbench API: login (dev), claims, AI review with a human decision, audit trail. "
                    "Click **Authorize** and paste the `access_token` from `POST /auth/login`.",
        lifespan=lifespan,
    )
    s_cors = (settings or ApiSettings()).cors_origins
    if s_cors:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(s_cors),
            allow_methods=["GET", "POST"],
            allow_headers=["Authorization", "Content-Type"],
            allow_credentials=False,
        )

    @app.middleware("http")
    async def no_store(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"  # claims and recommendations are PHI
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    # -------------------------------------------------------------- auth

    bearer = HTTPBearer(auto_error=False)

    def caller(request: Request, creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> Principal:
        if creds is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing bearer token", {"WWW-Authenticate": "Bearer"})
        try:
            p = verify_token(creds.credentials, secret=request.app.state.settings.jwt_secret)
        except AuthError:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid token", {"WWW-Authenticate": "Bearer"})
        request.state.token = creds.credentials  # forwarded to the services for this caller only
        return p

    def require(permission: str):
        def check(p: Principal = Depends(caller)) -> Principal:
            if not allowed(p, permission):
                raise HTTPException(status.HTTP_403_FORBIDDEN,
                                    f"requires one of: {', '.join(sorted(roles_for(permission)))}")
            return p
        return check

    def token_of(request: Request) -> str:
        return request.state.token

    def downstream(code: int, body: Any, service: str) -> HTTPException:
        """A service refusal for the caller: its status and reason for 4xx; nothing internal for the rest."""
        if 400 <= code < 500 and code != 422:
            detail = body.get("detail") if isinstance(body, dict) and isinstance(body.get("detail"), str) else "refused"
            return HTTPException(code, detail)
        if code == 0:
            return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"{service} is not reachable")
        return HTTPException(status.HTTP_502_BAD_GATEWAY, f"{service} returned an error")

    def audit_or_503(request: Request, event: str, **fields: Any) -> None:
        try:
            request.app.state.audit.record(event, **fields)
        except AuditError:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "audit unavailable")

    # -------------------------------------------------------------- routes

    @app.get("/health", tags=["ops"])
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/auth/demo-users", response_model=list[DemoUser], tags=["auth (dev only)"])
    def demo_users(request: Request) -> list[DemoUser]:
        """**Development only** (`DEV_LOGIN=true`): the users `POST /auth/login` accepts, for the workbench's
        login page. 404 when dev login is off (sign-in then belongs to the identity provider)."""
        if not request.app.state.settings.dev_login:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
        return [DemoUser(user=u, role=r) for u, r in DEMO_USERS.items()]

    @app.post("/auth/login", response_model=LoginOut, tags=["auth (dev only)"])
    def login(request: Request, body: LoginIn = Body(...)) -> LoginOut:
        """**Development only** (`DEV_LOGIN=true`): a 30-minute token for a fixed demo user. No password;
        the role comes from the user, never from the request. Production: the identity provider."""
        s: ApiSettings = request.app.state.settings
        if not s.dev_login:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
        role = DEMO_USERS.get(body.username)
        if role is None:
            audit_or_503(request, "login", outcome="unknown_user")  # the attempted name is not stored
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "unknown user")
        audit_or_503(request, "login", actor=body.username, roles=[role], outcome="ok")
        token = create_token(body.username, [role], secret=s.jwt_secret, ttl_minutes=s.token_ttl_minutes)
        return LoginOut(access_token=token, expires_in=s.token_ttl_minutes * 60, user=body.username, role=role)

    @app.get("/claims", tags=["claims"])
    def list_claims(
        request: Request,
        claim_status: Literal["SUBMITTED", "PENDED", "APPROVED", "DENIED", "PAID"] | None = Query(None, alias="status"),
        limit: int = Query(100, ge=1, le=500),
        p: Principal = Depends(require("claims:read")),
    ) -> list[dict[str, Any]]:
        """The work queue (no notes or diagnoses), from claims-api with your own token."""
        code, body = request.app.state.clients.as_user(
            "claims", "GET", "/claims", token=token_of(request), params={"status": claim_status, "limit": limit})
        if code != 200 or not isinstance(body, list):
            raise downstream(code, body, "claims-api")
        return body

    @app.get("/claims/{claim_id}", tags=["claims"])
    def get_claim(
        request: Request,
        claim_id: str = Path(pattern=CLAIM_ID_PATTERN),
        p: Principal = Depends(require("claims:read")),
    ) -> dict[str, Any]:
        """The claim. Adjusters also get `member_contact` (name, DOB, address, phone, email; never the SSN)
        from customer-api's audited PII route. Every other role sees tokens only. Notes stay tokenized."""
        clients: ServiceClients = request.app.state.clients
        code, claim = clients.as_user("claims", "GET", f"/claims/{claim_id}", token=token_of(request))
        if code != 200 or not isinstance(claim, dict):
            raise downstream(code, claim, "claims-api")
        out: dict[str, Any] = {**claim, "member_contact": None}
        if allowed(p, "claims:pii"):
            pcode, contact = clients.as_user(
                "customer", "GET", f"/members/{claim['member_token']}/pii", token=token_of(request),
                headers={"X-Purpose-Of-Use": PII_PURPOSE})
            if pcode == 200 and isinstance(contact, dict):
                out["member_contact"] = contact
            else:
                out["member_contact_error"] = "unavailable" if pcode in (0, 503) or pcode >= 500 else "refused"
        return out

    @app.post("/agent/run/{claim_id}", response_model=RunAccepted, status_code=status.HTTP_202_ACCEPTED, tags=["agent"])
    def run_agent(
        request: Request,
        claim_id: str = Path(pattern=CLAIM_ID_PATTERN),
        p: Principal = Depends(require("agent:run")),
    ) -> RunAccepted:
        """Start an AI review of the claim. It runs in the background (minutes on Groq): poll
        `GET /agent/{thread_id}` until `awaiting_decision`. Nothing changes the claim until a human decides."""
        st = request.app.state
        code, claim = st.clients.as_user("claims", "GET", f"/claims/{claim_id}", token=token_of(request))
        if code != 200:  # exists, and you may read it
            raise downstream(code, claim, "claims-api")
        jobs: Jobs = st.jobs
        with jobs.lock:
            active = jobs.active()
            if any(j.claim_id == claim_id for j in active):
                raise HTTPException(status.HTTP_409_CONFLICT, "a review of this claim is already running")
            if len(active) >= st.settings.max_pending_reviews:
                raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many reviews in progress; try again later")
            job = Job(thread_id=str(uuid.uuid4()), claim_id=claim_id, started_by=p.subject,
                      started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
            jobs.by_thread[job.thread_id] = job
        role = sorted(p.roles & roles_for("agent:run"))[0]
        st.pool.submit(_run_job, st, job, p.subject, role)
        return RunAccepted(thread_id=job.thread_id, claim_id=claim_id, poll=f"/agent/{job.thread_id}")

    @app.get("/agent/{thread_id}", response_model=ReviewOut, tags=["agent"])
    def get_review(
        request: Request,
        thread_id: str = Path(pattern=THREAD_ID_RE),
        p: Principal = Depends(require("agent:status")),
    ) -> ReviewOut:
        """Where the review is. `awaiting_decision` includes the recommendation, what the reviewer is shown,
        and the evidence: the policy passages the agent retrieved and the tools it called."""
        out = _review_out(request.app.state, thread_id)
        if out is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "review not found")
        return out

    @app.get("/claims/{claim_id}/review", response_model=ReviewOut, tags=["agent"])
    def latest_review(
        request: Request,
        claim_id: str = Path(pattern=CLAIM_ID_PATTERN),
        p: Principal = Depends(require("agent:status")),
    ) -> ReviewOut:
        """The claim's latest review: running, waiting for a decision or decided. Found from this process's
        reviews first, then from the saved checkpoints, so a waiting review is found again after a restart."""
        st = request.app.state
        thread_id = _latest_thread(st, claim_id)
        out = _review_out(st, thread_id) if thread_id else None
        if out is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no review for this claim")
        return out

    @app.post("/agent/{thread_id}/resume", response_model=DecisionOut, tags=["agent"])
    def resume(
        request: Request,
        thread_id: str = Path(pattern=THREAD_ID_RE),
        body: DecisionIn = Body(...),
        p: Principal = Depends(require("agent:decide")),
    ) -> DecisionOut:
        """Decide a paused review: APPROVE, DENY or PEND, with a reason. Sent to claims-api with **your** token;
        claims-api decides whether you may (high-dollar claims need a senior adjuster). A refusal leaves the
        review waiting for someone else."""
        st = request.app.state
        job: Job | None = st.jobs.by_thread.get(thread_id)
        if job is not None and job.status in ("queued", "running"):
            raise HTTPException(status.HTTP_409_CONFLICT, "the review is still running")
        try:
            d = resume_review(thread_id, body.model_dump(), token_of(request), checkpointer=st.checkpointer,
                              clients=st.clients, audit=st.audit)
        except AuditError:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "audit unavailable")
        if d.decided:
            return DecisionOut(thread_id=thread_id, claim_id=d.claim_id, decision=d.decision)
        r = d.refusal or {}
        code = _REFUSAL_STATUS.get(r.get("outcome"), status.HTTP_400_BAD_REQUEST)
        raise HTTPException(code, {"outcome": r.get("outcome"), "detail": r.get("detail"),
                                   "awaiting_decision": d.awaiting_decision})

    @app.get("/audit", response_model=AuditOut, tags=["audit (auditor only)"])
    def audit_trail(
        request: Request,
        claim_id: str = Query(pattern=CLAIM_ID_PATTERN),
        p: Principal = Depends(require("audit:read")),
    ) -> AuditOut:
        """The claim's audit trail, oldest first, and a check of the whole hash chain. Reading it is audited.

        `related`: rows that carry no claim ID but belong to the trail: the policy searches its analyses
        made (by `search_ids`) and every view of its member's contact details (by member token; customer-api
        doesn't know which claim the viewer had open). The member is looked up with your token, which
        claims-api audits as a claim read."""
        st = request.app.state
        audit_or_503(request, "audit_read", actor=p.subject, roles=sorted(p.roles), claim_id=claim_id)
        code, claim = st.clients.as_user("claims", "GET", f"/claims/{claim_id}", token=token_of(request))
        member = claim.get("member_token") if code == 200 and isinstance(claim, dict) else None
        try:
            entries = st.audit.entries(claim_id=claim_id)
            related = _related(st.audit, entries, member)
            r = st.audit.verify_chain()
        except AuditError:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "audit unavailable")
        return AuditOut(claim_id=claim_id, entries=entries, related=related,
                        related_complete=code in (200, 404), chain=ChainOut(
            ok=r.ok, rows=r.rows, head_seq=r.head_seq, head_hash=r.head_hash,
            first_bad_seq=r.first_bad_seq, problem=r.problem))

    return app


_REFUSAL_STATUS = {
    "unknown_thread": status.HTTP_404_NOT_FOUND,
    "not_awaiting_decision": status.HTTP_409_CONFLICT,
    "unauthorized": status.HTTP_401_UNAUTHORIZED,
    "forbidden": status.HTTP_403_FORBIDDEN,
    "reviewer_mismatch": status.HTTP_403_FORBIDDEN,
    "not_found": status.HTTP_404_NOT_FOUND,
    "conflict": status.HTTP_409_CONFLICT,
    "invalid_decision": status.HTTP_422_UNPROCESSABLE_CONTENT,
    "invalid_request": status.HTTP_422_UNPROCESSABLE_CONTENT,
    "service_unavailable": status.HTTP_503_SERVICE_UNAVAILABLE,
}


def _related(audit: AuditLog, entries: list[dict[str, Any]], member_token: str | None) -> list[dict[str, Any]]:
    """Policy searches made by the claim's analyses, and views of its member's contact details, oldest first."""
    searches = {s for e in entries if e.get("event") == "agent_analysis" for s in e.get("search_ids") or []}
    out = []
    for e in audit.entries():
        if e.get("claim_id"):
            continue  # rows with a claim ID are in `entries` (this claim) or belong to another claim
        if e["event"] == "policy_search" and e.get("search_id") in searches:
            out.append({**e, "link": "search"})
        elif e["event"] == "member_pii_access" and member_token and e.get("member_token") == member_token:
            out.append({**e, "link": "member"})
    return out


def _evidence(searches: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Each passage the agent retrieved, once, in the order it first saw it. Policy text only."""
    seen: dict[str, dict[str, Any]] = {}
    for s in searches or []:
        for r in s.get("results", []):
            if r.get("chunk_id") and r["chunk_id"] not in seen:
                seen[r["chunk_id"]] = {k: r.get(k) for k in ("chunk_id", "citation", "doc_id", "section", "text")}
    return list(seen.values())


def _review_out(st: Any, thread_id: str) -> ReviewOut | None:
    job: Job | None = st.jobs.by_thread.get(thread_id)
    base = {"thread_id": thread_id, "started_by": job.started_by if job else None,
            "started_at": job.started_at if job else None}
    if job is not None and job.status in ("queued", "running", "failed"):
        return ReviewOut(**base, claim_id=job.claim_id, status=job.status, error=job.error)
    snap = st.graph.get_state({"configurable": {"thread_id": thread_id}})
    v = snap.values
    if not v:
        return None
    common = dict(base, claim_id=v.get("claim_id"), run_status=v.get("status"), stop_reason=v.get("stop_reason"),
                  recommendation=v.get("recommendation"), decision=v.get("decision"), last_refusal=v.get("refusal"),
                  evidence=_evidence(v.get("evidence")), tool_log=v.get("tool_log"))
    if "human_review" in snap.next:
        shown = snap.tasks[0].interrupts[0].value if snap.tasks and snap.tasks[0].interrupts else None
        return ReviewOut(**common, status="awaiting_decision", review=shown)
    if v.get("decision"):
        return ReviewOut(**common, status="decided")
    return ReviewOut(**common, status="failed", error="review_incomplete")


def _latest_thread(st: Any, claim_id: str) -> str | None:
    """This process's newest review of the claim, else the newest saved one (checkpoint metadata)."""
    with st.jobs.lock:
        mine = [j for j in st.jobs.by_thread.values() if j.claim_id == claim_id]
    if mine:
        return mine[-1].thread_id  # dicts keep insertion order: the last one started
    newest = None
    for t in st.checkpointer.list(None, filter={"claim_id": claim_id}):
        ts = t.checkpoint.get("ts", "")
        if newest is None or ts > newest[0]:
            newest = (ts, t.config["configurable"]["thread_id"])
    return newest[1] if newest else None


def _llm(st: Any) -> tuple[BaseChatModel, str | None, str | None]:
    """The chat model, built once on first use (a missing key fails the run, not the startup)."""
    with st.llm_lock:
        if st.llm is None:
            s = LLMSettings.from_env()
            st.llm = (get_llm(s), s.provider, s.resolved_model())
        return st.llm


def _run_job(st: Any, job: Job, reviewer: str, role: str) -> None:
    job.status = "running"
    try:
        llm, provider, model = _llm(st)
        start_review(job.claim_id, reviewer, checkpointer=st.checkpointer, llm=llm, clients=st.clients,
                     llm_provider=provider, model=model, audit=st.audit, reviewer_role=role, thread_id=job.thread_id)
        job.status = "done"
    except Exception as exc:  # the code only; never the message (may echo provider or claim text)
        job.status, job.error = "failed", _error_code(exc)
        log.warning("review %s of %s failed: %s", job.thread_id, job.claim_id, type(exc).__name__)


load_dotenv()
app = create_app()
