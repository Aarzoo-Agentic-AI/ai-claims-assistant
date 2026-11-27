"""Mock Customer API (port 8002).

Run:  uv run uvicorn customer_api.main:app --port 8002 --reload
Docs: http://localhost:8002/docs  (Authorize with a token from `uv run python scripts/dev_token.py`)
"""

from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from datetime import date

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from guardrails import AuthError, Principal, verify_token
from guardrails.audit import AuditError, AuditLog
from guardrails.auth import jwt_secret
from tokenization import TokenVault, TokenVaultError

from .config import Settings
from .db import MemberStore, connect_readonly
from .models import Address, Eligibility, Health, MemberContact, MemberSummary

MEMBER_TOKEN_RE = re.compile(r"^MBR-[0-9a-f]{12}$")

# Who may read plan and eligibility data (the agent included).
READ_ROLES = ("claims_agent", "adjuster", "senior_adjuster", "clinical_reviewer", "auditor")
# Who may see a member's identity and contact details. Never the agent.
PII_ROLES = ("adjuster", "senior_adjuster")
PII_PURPOSES = frozenset({"payment", "member_contact"})

_bearer = HTTPBearer(auto_error=False, description="Dev JWT: uv run python scripts/dev_token.py <user> <role>")
_NOT_FOUND = HTTPException(status.HTTP_404_NOT_FOUND, "member not found")


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        s = settings or Settings.from_env()
        jwt_secret(s.jwt_secret)  # fail at startup, not on the first request
        audit = AuditLog(s.audit_log, service="customer-api")
        app.state.settings = s
        app.state.audit = audit
        app.state.store = MemberStore(connect_readonly(s.customer_db))
        app.state.vault = TokenVault(s.vault_db, s.vault_key, on_detokenize=audit.vault_hook)
        try:
            yield
        finally:
            app.state.store.close()
            app.state.vault.close()

    app = FastAPI(
        title="Customer API (mock)",
        version="0.1.0",
        description="Members and eligibility. The agent gets plan and benefit data only, never identity.",
        lifespan=lifespan,
    )

    # ---------------------------------------------------------------- auth

    def principal(
        request: Request, creds: HTTPAuthorizationCredentials | None = Depends(_bearer)
    ) -> Principal:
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

    def store(request: Request) -> MemberStore:
        return request.app.state.store

    def summary_row(member_token: str, s: MemberStore):
        # Malformed and unknown tokens get the same answer: no hint whether a member exists.
        row = s.summary(member_token) if MEMBER_TOKEN_RE.match(member_token) else None
        if row is None:
            raise _NOT_FOUND
        return row

    # -------------------------------------------------------------- routes

    @app.get("/health", response_model=Health, tags=["ops"])
    def health() -> Health:
        return Health(status="ok")

    @app.get("/members/{member_token}", response_model=MemberSummary, tags=["members"])
    def get_member(member_token: str, _: Principal = Depends(reader), s: MemberStore = Depends(store)):
        """Plan, eligibility window and accumulators. Used by the agent's `getCustomer` tool."""
        r = summary_row(member_token, s)
        return MemberSummary(
            member_token=r["member_token"],
            plan_id=r["plan_id"],
            group_number=r["group_number"],
            relationship=r["relationship"],
            eligibility_start=r["eligibility_start"],
            eligibility_end=r["eligibility_end"],
            deductible_in_network=r["deductible_in_network"],
            deductible_met=r["deductible_met"],
            deductible_remaining=max(r["deductible_in_network"] - r["deductible_met"], 0),
            oop_max_in_network=r["oop_max_in_network"],
            oop_met=r["oop_met"],
            oop_remaining=max(r["oop_max_in_network"] - r["oop_met"], 0),
        )

    @app.get("/members/{member_token}/eligibility", response_model=Eligibility, tags=["members"])
    def get_eligibility(
        member_token: str,
        on: date = Query(alias="date", description="Date of service, YYYY-MM-DD"),
        _: Principal = Depends(reader),
        s: MemberStore = Depends(store),
    ):
        """Was the member covered on the date of service?"""
        r = summary_row(member_token, s)
        start = date.fromisoformat(r["eligibility_start"])
        end = date.fromisoformat(r["eligibility_end"]) if r["eligibility_end"] else None
        if on < start:
            reason = "before_coverage_start"
        elif end is not None and on > end:
            reason = "coverage_ended"
        else:
            reason = "active"
        return Eligibility(
            member_token=r["member_token"],
            plan_id=r["plan_id"],
            date=on,
            eligible=reason == "active",
            reason=reason,
            eligibility_start=start,
            eligibility_end=end,
        )

    @app.get("/members/{member_token}/pii", response_model=MemberContact, tags=["members (workbench only)"])
    def get_member_pii(
        request: Request,
        response: Response,
        member_token: str,
        purpose: str = Header(alias="X-Purpose-Of-Use", description="payment | member_contact"),
        p: Principal = Depends(principal),
        s: MemberStore = Depends(store),
    ):
        """Identity and contact details for the adjuster workbench. Never called by the agent.
        Requires an adjuster role and a purpose of use; every call is audited. The SSN is never returned."""
        audit: AuditLog = request.app.state.audit
        vault: TokenVault = request.app.state.vault
        base = {"actor": p.subject, "roles": sorted(p.roles), "purpose": purpose, "member_token": member_token}

        def deny(code: int, detail: str, outcome: str):
            try:
                audit.record("member_pii_access", outcome=outcome, **base)
            except AuditError:
                pass  # already refusing; nothing is disclosed either way
            raise HTTPException(code, detail)

        if not p.has_any(*PII_ROLES):
            deny(status.HTTP_403_FORBIDDEN, "role not allowed", "denied_role")
        if purpose not in PII_PURPOSES:
            deny(status.HTTP_403_FORBIDDEN, "purpose of use not allowed", "denied_purpose")
        row = s.contact_tokens(member_token) if MEMBER_TOKEN_RE.match(member_token) else None
        if row is None:
            deny(status.HTTP_404_NOT_FOUND, "member not found", "not_found")

        # Fail closed: no audit record, no PII.
        fields = ["first_name", "last_name", "dob", "address", "phone", "email"]
        try:
            audit.record("member_pii_access", outcome="granted", fields=fields, **base)
        except AuditError:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "audit unavailable; PII not returned")

        actor = f"{p.subject} via customer-api"
        try:
            value = {f: vault.detokenize(row[f"{f}_token"], actor=actor, purpose=purpose) for f in fields}
        except (TokenVaultError, AuditError):
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "PII unavailable")

        response.headers["Cache-Control"] = "no-store"
        return MemberContact(
            member_token=member_token,
            first_name=value["first_name"],
            last_name=value["last_name"],
            dob=value["dob"],
            address=Address(**json.loads(value["address"])),
            phone=value["phone"],
            email=value["email"],
        )

    return app


load_dotenv()
app = create_app()
