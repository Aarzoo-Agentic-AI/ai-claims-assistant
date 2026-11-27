"""Mock Claims API (port 8001).

Run:  uv run uvicorn claims_api.main:app --port 8001 --reload
Docs: http://localhost:8001/docs  (Authorize with a token from `uv run python scripts/dev_token.py`)
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone

from dotenv import load_dotenv
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from guardrails import AuthError, Principal, verify_token
from guardrails.audit import AuditError, AuditLog
from guardrails.auth import jwt_secret
from sanitization import Sanitizer

from .config import Settings
from .db import TRANSITIONS, ClaimStore
from .models import (
    ClaimDetail,
    ClaimHistory,
    ClaimStatus,
    ClaimSummary,
    Health,
    HistoryClaim,
    NotesFlags,
    PriorAuth,
    Provider,
    StatusChange,
    StatusUpdate,
    StatusUpdateResult,
)

CLAIM_ID_RE = re.compile(r"^CLM-\d{4}-\d{4}$")
MEMBER_TOKEN_RE = re.compile(r"^MBR-[0-9a-f]{12}$")

READ_ROLES = ("claims_agent", "adjuster", "senior_adjuster", "clinical_reviewer", "auditor")
# Only humans decide. The agent's role is deliberately absent.
DECISION_ROLES = ("adjuster", "senior_adjuster")
SENIOR_ROLES = ("senior_adjuster",)
HISTORY_MAX = 50

_bearer = HTTPBearer(auto_error=False, description="Dev JWT: uv run python scripts/dev_token.py <user> <role>")
_NOT_FOUND = HTTPException(status.HTTP_404_NOT_FOUND, "claim not found")
_reason_sanitizer = Sanitizer()  # label mode: free-text reasons are stored with PII redacted


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        s = settings or Settings.from_env()
        jwt_secret(s.jwt_secret)  # fail at startup, not on the first request
        app.state.settings = s
        app.state.audit = AuditLog(s.audit_log, service="claims-api")
        app.state.store = ClaimStore(s.claims_db)
        try:
            yield
        finally:
            app.state.store.close()

    app = FastAPI(
        title="Claims API (mock)",
        version="0.1.0",
        description="Claims, claim history and human decisions. The agent can read; only a human can change a status.",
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

    def store(request: Request) -> ClaimStore:
        return request.app.state.store

    def audit_read(request: Request, p: Principal, **fields) -> None:
        """Claims hold PHI (diagnoses, procedures), so reads are audited too. Fail closed."""
        try:
            request.app.state.audit.record("claims_read", actor=p.subject, roles=sorted(p.roles), **fields)
        except AuditError:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "audit unavailable; data not returned")

    def is_high_dollar(request: Request, amount: float) -> bool:
        return amount > request.app.state.settings.high_dollar_threshold

    # -------------------------------------------------------------- routes

    @app.get("/health", response_model=Health, tags=["ops"])
    def health() -> Health:
        return Health(status="ok")

    @app.get("/claims", response_model=list[ClaimSummary], tags=["claims"])
    def list_claims(
        request: Request,
        claim_status: ClaimStatus | None = Query(None, alias="status"),
        limit: int = Query(100, ge=1, le=500),
        p: Principal = Depends(reader),
        s: ClaimStore = Depends(store),
    ):
        """Work queue. No notes or diagnoses."""
        rows = s.list_claims(claim_status, limit)
        audit_read(request, p, route="list_claims", status=claim_status, count=len(rows))
        return [
            ClaimSummary(
                claim_id=r["claim_id"], member_token=r["member_token"], service_date=r["service_date"],
                received_date=r["received_date"], cpt_code=r["cpt_code"], billed_amount=r["billed_amount"],
                status=r["status"], high_dollar=is_high_dollar(request, r["billed_amount"]),
                notes_injection_flagged=bool(r["notes_injection_flagged"]),
            )
            for r in rows
        ]

    @app.get("/claims/{claim_id}", response_model=ClaimDetail, tags=["claims"])
    def get_claim(request: Request, claim_id: str, p: Principal = Depends(reader), s: ClaimStore = Depends(store)):
        """Full claim with its provider, prior authorization and notes flags. Used by the agent's `getClaim` tool."""
        r = s.claim(claim_id) if CLAIM_ID_RE.match(claim_id) else None
        if r is None:
            raise _NOT_FOUND
        audit_read(request, p, route="get_claim", claim_id=claim_id)

        prov = s.provider(r["billing_provider_id"])
        pa = None
        if r["prior_auth_number"]:
            a = s.prior_auth(r["prior_auth_number"])
            if a is None:
                pa = PriorAuth(auth_number=r["prior_auth_number"], found=False)
            elif a["member_token"] != r["member_token"]:
                # Someone else's authorization: say so, but don't disclose it.
                pa = PriorAuth(auth_number=a["auth_number"], found=True, member_matches=False)
            else:
                pa = PriorAuth(
                    auth_number=a["auth_number"], found=True, member_matches=True, status=a["status"],
                    cpt_codes=a["cpt_codes"], units=a["units"], start_date=a["start_date"], end_date=a["end_date"],
                )
        return ClaimDetail(
            claim_id=r["claim_id"], claim_type=r["claim_type"], frequency_code=r["frequency_code"],
            original_claim_id=r["original_claim_id"], member_token=r["member_token"],
            service_date=r["service_date"], received_date=r["received_date"],
            place_of_service=r["place_of_service"], cpt_code=r["cpt_code"], modifiers=r["modifiers"],
            units=r["units"], icd10_codes=r["icd10_codes"], billed_amount=r["billed_amount"],
            high_dollar=is_high_dollar(request, r["billed_amount"]),
            provider=Provider(
                provider_id=prov["provider_id"], name=prov["name"], npi=prov["npi"],
                specialty=prov["specialty"], in_network_plans=prov["in_network_plans"],
            ),
            prior_auth=pa,
            notes=r["notes"],
            notes_flags=NotesFlags(
                injection_flagged=bool(r["notes_injection_flagged"]),
                injection_rules=r["notes_injection_rules"],
                pii_redacted=r["notes_pii_redacted"],
            ),
            status=r["status"], adjudicated_date=r["adjudicated_date"],
            status_history=[
                StatusChange(**{k: h[k] for k in StatusChange.model_fields}) for h in s.status_history(claim_id)
            ],
        )

    @app.get("/members/{member_token}/claims", response_model=ClaimHistory, tags=["claims"])
    def get_member_claims(
        request: Request,
        member_token: str,
        as_of: date | None = Query(None, description="End of the window, usually the claim's date of service. Default: today"),
        days: int = Query(365, ge=1, le=730),
        exclude: str | None = Query(None, description="Claim ID to leave out (the claim under review)"),
        p: Principal = Depends(reader),
        s: ClaimStore = Depends(store),
    ):
        """Prior claims in the window, newest first, at most 50. Used by the agent's `getClaimHistory` tool."""
        if not MEMBER_TOKEN_RE.match(member_token):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "member not found")
        end = as_of or date.today()
        rows = s.member_history(member_token, end - timedelta(days=days), end, exclude, HISTORY_MAX + 1)
        audit_read(request, p, route="member_claims", member_token=member_token, count=min(len(rows), HISTORY_MAX))
        return ClaimHistory(
            member_token=member_token, as_of=end, days=days,
            count=min(len(rows), HISTORY_MAX), truncated=len(rows) > HISTORY_MAX,
            claims=[HistoryClaim(**{k: r[k] for k in HistoryClaim.model_fields}) for r in rows[:HISTORY_MAX]],
        )

    @app.patch("/claims/{claim_id}/status", response_model=StatusUpdateResult, tags=["decisions (humans only)"])
    def update_status(
        request: Request,
        claim_id: str,
        body: StatusUpdate = Body(...),
        p: Principal = Depends(principal),
        s: ClaimStore = Depends(store),
    ):
        """Record a human reviewer's decision. The reviewer is the login token's subject.

        - `claims_agent` can never call this (403).
        - Billed amounts over the threshold need `senior_adjuster` (403).
        - Only SUBMITTED -> APPROVED/DENIED/PENDED and PENDED -> APPROVED/DENIED are allowed (409).
        - Every attempt is audited; if the audit write fails, the status does not change (503).
        """
        audit: AuditLog = request.app.state.audit
        base = {"actor": p.subject, "roles": sorted(p.roles), "claim_id": claim_id, "decision": body.decision}

        def deny(code: int, detail: str, outcome: str):
            try:
                audit.record("claim_status_change", outcome=outcome, **base)
            except AuditError:
                pass  # already refusing; nothing changes either way
            raise HTTPException(code, detail)

        if not p.has_any(*DECISION_ROLES):
            deny(status.HTTP_403_FORBIDDEN, "only a human reviewer can change a claim status", "denied_role")
        r = s.claim(claim_id) if CLAIM_ID_RE.match(claim_id) else None
        if r is None:
            deny(status.HTTP_404_NOT_FOUND, "claim not found", "not_found")
        if is_high_dollar(request, r["billed_amount"]) and not p.has_any(*SENIOR_ROLES):
            deny(status.HTTP_403_FORBIDDEN, "high-dollar claim: a senior adjuster must decide", "denied_high_dollar")
        from_status = r["status"]
        if body.decision not in TRANSITIONS.get(from_status, frozenset()):
            deny(status.HTTP_409_CONFLICT, f"cannot change status from {from_status} to {body.decision}", "denied_transition")

        reason = _reason_sanitizer.sanitize_text(body.reason).text
        now = datetime.now(timezone.utc)
        adjudicated = now.date().isoformat() if body.decision in ("APPROVED", "DENIED") else None

        def write_audit():
            audit.record(
                "claim_status_change", outcome="changed", from_status=from_status, to_status=body.decision,
                recommendation_id=body.recommendation_id, **base,
            )

        try:
            changed = s.record_decision(
                claim_id, from_status, body.decision, decided_by=p.subject, roles=sorted(p.roles),
                reason=reason, recommendation_id=body.recommendation_id, decided_at=now.isoformat(),
                adjudicated_date=adjudicated, before_commit=write_audit,
            )
        except AuditError:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "audit unavailable; status not changed")
        if not changed:
            deny(status.HTTP_409_CONFLICT, "claim status changed by someone else; reload and retry", "denied_conflict")
        return StatusUpdateResult(
            claim_id=claim_id, from_status=from_status, status=body.decision, decided_by=p.subject, decided_at=now
        )

    return app


load_dotenv()
app = create_app()
