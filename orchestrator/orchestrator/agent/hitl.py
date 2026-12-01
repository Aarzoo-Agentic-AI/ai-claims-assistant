"""Human in the loop (Step 2.6): the run pauses for a reviewer; only the reviewer's decision changes a claim.

    report → human_review ⏸ interrupt(review request)
                  ▲          │ resume {action, reason[, reviewer]}
                  │          ▼
                  └─ refused ─ apply_decision → END        (PATCH with the reviewer's own JWT)

- human_review pauses with the recommendation (never the messages). On resume it
  checks the payload: action APPROVE, DENY or PEND (a human never "escalates":
  that is how the agent hands the claim to a human), reason 3 to 1000
  characters, and an optional reviewer that must match the login token.
- apply_decision calls claims-api `PATCH /claims/{id}/status` with the
  reviewer's own token. claims-api is the authority: it refuses `claims_agent`
  and non-reviewer roles, requires `senior_adjuster` above the high-dollar
  threshold, allows only valid transitions, and audits every attempt.
- A refusal (bad payload, no token, 401/403/404/409, service down) is stored in
  the state and the run pauses again, so someone else can decide. It never ends
  the run, and the claim is untouched.
- A repeat after a lost answer is safe: on 409 the claim's history is read, and a
  change already recorded by this reviewer for this recommendation counts as done.

Secrets and PII in the checkpoint (data/local/checkpoints.db):
- The reviewer's token reaches the graph inside a ReviewerSession object in the
  run config. LangGraph copies the config's *string* values into every
  checkpoint's metadata; an object is never copied, so the token is never stored.
- The resume value is written to the checkpoint before any node runs, so
  resume_review redacts PII in the reason before building Command(resume=...).
  Always resume through resume_review.
- The checkpoint holds the agent's conversation as the LLM saw it: vault tokens,
  never raw identifiers, but claim facts (CPT/ICD codes) are PHI. POC: a local,
  git-ignored file. Production: an encrypted database with access control and a
  retention purge (`checkpointer.delete_thread(thread_id)`).
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from guardrails import Principal, verify_token
from sanitization import Sanitizer

from .clients import ServiceClients

SESSION_KEY = "reviewer_session"
DEFAULT_CHECKPOINT_DB = "data/local/checkpoints.db"

HumanAction = Literal["APPROVE", "DENY", "PEND"]
ACTIONS: tuple[str, ...] = ("APPROVE", "DENY", "PEND")
TO_STATUS = {"APPROVE": "APPROVED", "DENY": "DENIED", "PEND": "PENDED"}
# The agent's answer in the reviewer's terms, to record agreement. ESCALATE has no answer to agree with.
_AGENT_AS_ACTION = {"APPROVE": "APPROVE", "DENY": "DENY", "PEND_FOR_INFO": "PEND"}

_REFUSALS = {
    0: ("service_unavailable", "claims-api could not be reached; the claim was not changed"),
    401: ("unauthorized", "the login token is invalid or expired"),
    403: ("forbidden", "this reviewer may not decide this claim"),
    404: ("not_found", "claim not found"),
    409: ("conflict", "the claim's status does not allow this decision"),
    422: ("invalid_request", "claims-api rejected the decision"),
    503: ("service_unavailable", "claims-api could not record the decision; the claim was not changed"),
}

_reason_sanitizer = Sanitizer()  # label mode: "[PHONE]" etc. in place of the value


class ReviewerDecision(BaseModel):
    """The resume payload. The reviewer's identity comes from the login token, not from here."""

    model_config = ConfigDict(extra="forbid")

    action: HumanAction
    reason: str = Field(min_length=3, max_length=1000)
    reviewer: str | None = Field(default=None, max_length=100, description="Optional; must match the token's subject")

    @field_validator("reason")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 3:
            raise ValueError("reason too short")
        return v


@dataclass(frozen=True, eq=False)
class ReviewerSession:
    """The verified reviewer and their token, for one resume. An object, so LangGraph never
    copies it into checkpoint metadata (it copies string config values)."""

    principal: Principal
    clients: ServiceClients
    token: str = field(repr=False)


def reviewer_session(token: str, clients: ServiceClients) -> ReviewerSession:
    """Verify the reviewer's token (raises guardrails.AuthError). claims-api verifies it again."""
    return ReviewerSession(verify_token(token, secret=clients.settings.jwt_secret), clients, token)


def redact_reason(payload: Any) -> tuple[Any, dict[str, int]]:
    """The payload with PII in `reason` redacted, and the counts per type. Anything else unchanged."""
    if not (isinstance(payload, dict) and isinstance(payload.get("reason"), str)):
        return payload, {}
    r = _reason_sanitizer.sanitize_text(payload["reason"])
    return {**payload, "reason": r.text}, r.summary()


def open_checkpointer(path: str | Path | None = None) -> SqliteSaver:
    """SqliteSaver on $CHECKPOINT_DB (default data/local/checkpoints.db). Close with saver.conn.close()."""
    p = Path(path or os.environ.get("CHECKPOINT_DB") or DEFAULT_CHECKPOINT_DB)
    p.parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False is safe: SqliteSaver serializes access with its own lock.
    return SqliteSaver(sqlite3.connect(str(p), check_same_thread=False))


# ------------------------------------------------------------------ nodes


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def review_request(state: dict[str, Any]) -> dict[str, Any]:
    """What the reviewer is shown while the run is paused: plain JSON, no messages."""
    facts = state.get("claim_facts") or {}
    high = facts.get("high_dollar") if facts else None
    return {
        "claim_id": state.get("claim_id"),
        "recommendation": state.get("recommendation"),
        "actions": list(ACTIONS),
        "high_dollar": high,
        "decider_roles": ["senior_adjuster"] if high else ["adjuster", "senior_adjuster"],
        "last_refusal": state.get("refusal"),
    }


def _attempt(action: str | None, reviewer: str | None, outcome: str, detail: str | None = None) -> dict[str, Any]:
    return {"at": _now(), "reviewer": reviewer, "action": action, "outcome": outcome, "detail": detail}


def _refused(action: str | None, reviewer: str | None, outcome: str, detail: str) -> dict[str, Any]:
    attempt = _attempt(action, reviewer, outcome, detail)
    return {"pending_decision": None, "refusal": attempt, "decision_attempts": [attempt]}


def human_review(state: dict[str, Any]) -> dict[str, Any]:
    answer = interrupt(review_request(state))
    answer, _ = redact_reason(answer)  # again here, in case the graph was resumed directly
    try:
        d = ReviewerDecision.model_validate(answer)
    except ValidationError as exc:
        # Field names only: the error text would echo the input.
        fields = sorted({".".join(str(p) for p in e["loc"]) or "payload" for e in exc.errors()})
        action = answer.get("action") if isinstance(answer, dict) and answer.get("action") in ACTIONS else None
        return _refused(action, None, "invalid_decision", f"invalid or missing: {', '.join(fields)}")
    return {"pending_decision": d.model_dump(), "refusal": None}


def after_human_review(state: dict[str, Any]) -> str:
    return "apply_decision" if state.get("pending_decision") else "human_review"


def _session(config: RunnableConfig | None) -> ReviewerSession | None:
    s = ((config or {}).get("configurable") or {}).get(SESSION_KEY)
    return s if isinstance(s, ReviewerSession) else None


def _already_recorded(session: ReviewerSession, claim_id: str, recommendation_id: str, to_status: str) -> dict | None:
    """The status change this reviewer already made for this recommendation, if any (a repeated resume)."""
    code, claim = session.clients.as_reviewer("GET", f"/claims/{claim_id}", token=session.token)
    if code != 200 or not isinstance(claim, dict):
        return None
    for h in claim.get("status_history") or []:
        if (h.get("recommendation_id"), h.get("to_status"), h.get("decided_by")) == (
                recommendation_id, to_status, session.principal.subject):
            return h
    return None


def apply_decision(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    d = state["pending_decision"]
    action = d["action"]
    session = _session(config)
    if session is None:
        return _refused(action, None, "reviewer_token_required", "resume with the reviewer's own login token")
    p = session.principal
    if d.get("reviewer") and d["reviewer"] != p.subject:
        return _refused(action, p.subject, "reviewer_mismatch", "the decision names a different reviewer than the login token")

    claim_id = state["claim_id"]
    rec = state.get("recommendation") or {}
    rec_id = rec.get("recommendation_id")
    to_status = TO_STATUS[action]
    code, body = session.clients.as_reviewer(
        "PATCH", f"/claims/{claim_id}/status", token=session.token,
        json={"decision": to_status, "reason": d["reason"], "recommendation_id": rec_id},
    )
    if code == 200 and isinstance(body, dict):
        from_status, decided_at, outcome = body.get("from_status"), body.get("decided_at"), "changed"
    elif code == 409 and rec_id and (prior := _already_recorded(session, claim_id, rec_id, to_status)):
        from_status, decided_at, outcome = prior.get("from_status"), prior.get("decided_at"), "already_recorded"
    else:
        outcome, default = _REFUSALS.get(code, ("request_failed", f"claims-api answered {code}"))
        # claims-api's own refusal text (e.g. "a senior adjuster must decide") is for the human; it never reaches the LLM.
        detail = body.get("detail") if isinstance(body, dict) and isinstance(body.get("detail"), str) else default
        return _refused(action, p.subject, outcome, detail)

    agent = rec.get("recommendation")
    agent_action = _AGENT_AS_ACTION.get(agent)
    decision = {
        "claim_id": claim_id,
        "action": action,
        "status": to_status,
        "from_status": from_status,
        "decided_by": p.subject,
        "roles": sorted(p.roles),
        "reason": d["reason"],
        "recommendation_id": rec_id,
        "agent_recommendation": agent,
        "agrees_with_agent": (agent_action == action) if agent_action else None,
        "decided_at": decided_at,
        "outcome": outcome,
    }
    return {"decision": decision, "pending_decision": None, "refusal": None,
            "decision_attempts": [_attempt(action, p.subject, outcome)]}


def after_apply_decision(state: dict[str, Any]) -> str:
    return "done" if state.get("decision") else "human_review"
