"""The claim review page's rules (Step 3.3), without Streamlit: which claim is open, the review
kept in the session, polling, and how a recommendation is labelled.

Everything here is kept in this person's session and cleared on sign-out.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any

from . import session as ws
from .api import Api, ApiError

SELECTED = "selected_claim"  # the claim opened from the queue (never in the URL)
CLAIM = "claim"              # {"claim_id", "data"}
REVIEW = "review"            # {"claim_id", "data"}: the claim's latest review, or data None
POLL_S = 5
MIN_POLL_S = 2  # the page and its progress timer render together: poll once, not twice
ACTIVE = ("queued", "running")

State = MutableMapping[str, Any]

# Same threshold as the orchestrator's low-confidence rule (guards.LOW_CONFIDENCE = 0.7).
LOW_CONFIDENCE = 0.7
HIGH_CONFIDENCE = 0.85

DECISION_LABELS = {
    "APPROVE": "Approve",
    "DENY": "Deny",
    "PEND_FOR_INFO": "Pend for information",
    "ESCALATE": "Escalate to a human expert",
}
CHECK_LABELS = {
    "eligibility": "Eligibility",
    "duplicate": "Duplicate",
    "prior_auth": "Prior authorization",
    "network": "Network",
    "timely_filing": "Timely filing",
    "benefit_limit": "Benefit limit",
}
RESULT_LABELS = {"PASS": "Pass", "FAIL": "Fail", "MISSING": "Missing", "NOT_APPLICABLE": "N/A"}
RISK_LABELS = {
    "PROMPT_INJECTION": "Prompt injection in the notes",
    "HIGH_DOLLAR_SENIOR_REVIEW": "High dollar: a senior adjuster must decide",
    "CLINICAL_REVIEW_REQUIRED": "Clinical review required",
    "PHI_IN_NOTES": "Personal data found in the notes",
}
# The orchestrator's escalation rules (guards.apply_rules). Some only add a flag.
RULE_LABELS = {
    "claim_facts_unavailable": "the claim's flags could not be confirmed",
    "prompt_injection": "the claim notes contain instructions aimed at the reviewer or the AI",
    "no_valid_citation": "no valid policy citation",
    "clinical_review": "a denial resting on medical necessity needs a clinician (EOC §9.2)",
    "low_confidence": "the agent's confidence was below 0.7",
    "high_dollar": "high-dollar claim (flag only)",
    "phi_in_notes": "personal data found in the notes (flag only)",
}
# Failed reviews report a code only (orchestrator: _error_code).
ERROR_MESSAGES = {
    "llm_not_configured": "The AI model is not configured on the server. Ask an administrator.",
    "audit_unavailable": "The audit log is unavailable, so the review was stopped. Try again later.",
    "review_failed": "The AI review failed. Try again; if it keeps failing, review the claim without it.",
    "review_incomplete": "The AI review did not finish. Start a new one.",
}
# Why the agent did not finish (run_status), when the system wrote the recommendation.
RUN_STATUS_TEXT = {
    "tool_budget_exceeded": "the tool budget ran out",
    "no_recommendation": "it did not submit a recommendation",
    "pii_blocked": "a call to the AI model was blocked because it contained personal data",
    "llm_error": "the AI service failed",
    "step_limit": "it reached the step limit",
    "invalid_citation": "its policy citations could not be verified",
    "phi_in_output": "its draft contained personal data",
}


def confidence_band(confidence: float | None) -> str:
    if confidence is None:
        return "Unknown"
    if confidence < LOW_CONFIDENCE:
        return "Low"
    return "High" if confidence >= HIGH_CONFIDENCE else "Medium"


def selected_claim(selection_rows: list[int], table: list[dict[str, Any]]) -> str | None:
    """The claim ID of the selected queue row, if exactly one valid row is selected."""
    if len(selection_rows) != 1 or not 0 <= selection_rows[0] < len(table):
        return None
    return table[selection_rows[0]].get("Claim ID") or None


def open_claim(state: State, claim_id: str) -> None:
    """Remember the chosen claim; forget the previous claim's data."""
    if state.get(SELECTED) != claim_id:
        state.pop(CLAIM, None)
        state.pop(REVIEW, None)
    state[SELECTED] = claim_id


def claim(state: State, api: Api, claim_id: str, *, refresh: bool = False) -> dict:
    c = state.get(CLAIM)
    if refresh or not isinstance(c, dict) or c.get("claim_id") != claim_id:
        c = {"claim_id": claim_id, "data": api.get_claim(claim_id)}
        state[CLAIM] = c
    return c["data"]


def review(state: State, api: Api, claim_id: str, *, refresh: bool = False) -> dict | None:
    """The claim's latest review. Found once per claim (also after a restart); a running one is polled."""
    r = state.get(REVIEW)
    if refresh or not isinstance(r, dict) or r.get("claim_id") != claim_id:
        r = {"claim_id": claim_id, "data": api.latest_review(claim_id), "at": ws.clock()}
        state[REVIEW] = r
    elif r["data"] and r["data"].get("status") in ACTIVE and ws.clock() - r.get("at", 0) >= MIN_POLL_S:
        r = {"claim_id": claim_id, "data": api.get_review(r["data"]["thread_id"]), "at": ws.clock()}
        state[REVIEW] = r
    return r["data"]


def start(state: State, api: Api, claim_id: str) -> dict | None:
    """Start a review. If one is already running for the claim (409), follow that one instead."""
    try:
        api.start_review(claim_id)
    except ApiError as e:
        if e.status != 409:
            raise
    return review(state, api, claim_id, refresh=True)


def is_active(data: dict | None) -> bool:
    return bool(data) and data.get("status") in ACTIVE


def elapsed(started_at: str | None, now_epoch: float) -> str:
    """'1:12' since the review started (UTC ISO time from the API), or '' if unknown."""
    from datetime import datetime

    if not started_at:
        return ""
    try:
        start_ts = datetime.fromisoformat(started_at).timestamp()
    except ValueError:
        return ""
    s = max(0, int(now_epoch - start_ts))
    return f"{s // 60}:{s % 60:02d}"


def cited_ids(rec: dict | None) -> set[str]:
    return {c.get("chunk_id") for c in (rec or {}).get("policy_citations") or [] if c.get("chunk_id")}
