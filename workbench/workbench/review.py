"""The claim review page's rules (Steps 3.3–3.4), without Streamlit: which claim is open, the
review kept in the session, polling, how a recommendation is labelled, and the human decision.

Everything here is kept in this person's session and cleared on sign-out.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from datetime import datetime, timezone
from typing import Any

from . import queue
from . import session as ws
from .api import Api, ApiError
from .roles import can

SELECTED = "selected_claim"  # the claim opened from the queue (never in the URL)
CLAIM = "claim"              # {"claim_id", "data"}
REVIEW = "review"            # {"claim_id", "data"}: the claim's latest review, or data None
NOTICE = "review_notice"     # {"claim_id", "text"}: shown once after the page reloads its data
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


# ------------------------------------------------------------------ the human decision (Step 3.4)

# The reviewer's three actions (POST /agent/{thread_id}/resume). "Override" is not an action:
# it is choosing something other than what the AI recommended.
ACTIONS = {"APPROVE": "Approve claim", "DENY": "Deny claim", "PEND": "Pend: request information"}
DECIDED_STATUS = {"APPROVED": "Approved", "DENIED": "Denied", "PENDED": "Pended"}
# The AI's recommendation in the reviewer's terms (as the orchestrator records agreement). ESCALATE has none.
AI_AS_ACTION = {"APPROVE": "APPROVE", "DENY": "DENY", "PEND_FOR_INFO": "PEND"}
REASON_MIN, REASON_MAX = 3, 1000  # the API's limits
REASON_HINTS = {
    None: "Choose an action first.",
    "APPROVE": "Why the claim can be paid, e.g. which checks you confirmed.",
    "DENY": "The policy section the claim fails, e.g. no prior authorization on file (PRIOR-AUTH-LIST-2026 §2.1).",
    "PEND": "Which documents or information are needed, and from whom.",
}


def may_decide(role: str, data: dict | None) -> tuple[bool, str | None]:
    """(show the form, why it is disabled). Convenience only: claims-api makes the real decision."""
    if not can(role, "agent:decide") or not data or data.get("status") != "awaiting_decision":
        return False, None
    roles = ((data.get("review") or {}).get("decider_roles")) or []
    if roles and role not in roles:
        return True, "A senior adjuster must decide this claim (high dollar)."
    return True, None


def agreement(rec: dict | None, action: str | None) -> str:
    """How the chosen action relates to the AI's recommendation, said before you submit."""
    ai = (rec or {}).get("recommendation")
    if ai not in AI_AS_ACTION:
        return "The AI escalated: this is your judgment."
    ai_label = DECISION_LABELS.get(ai, ai)
    if action is None:
        return f"The AI recommends: {ai_label}."
    if AI_AS_ACTION[ai] == action:
        return f"Agrees with the AI ({ai_label})."
    return f"Overrides the AI recommendation ({ai_label})."


def form_problems(action: str | None, reason: str | None, confirmed: bool) -> list[str]:
    """Why the decision can't be sent yet. Nothing is sent while there are any."""
    out = []
    if action not in ACTIONS:
        out.append("Choose an action.")
    text = (reason or "").strip()
    if len(text) < REASON_MIN:
        out.append(f"Give a reason (at least {REASON_MIN} characters).")
    elif len(text) > REASON_MAX:
        out.append(f"Shorten the reason to {REASON_MAX} characters.")
    if not confirmed:
        out.append("Confirm that you reviewed the claim and the evidence.")
    return out


def forget(state: State) -> None:
    """Read the claim, its review and the queue again: the claim's status has (or may have) changed."""
    for key in (CLAIM, REVIEW, queue.QUEUE):
        state.pop(key, None)


def decide(state: State, api: Api, thread_id: str, action: str, reason: str) -> dict:
    """Send the decision. On success, or a 409 (someone else decided, or the claim changed),
    the page's data is read again. Any other refusal leaves everything as it was."""
    try:
        out = api.decide(thread_id, action, reason.strip())
    except ApiError as e:
        if e.status == 409:
            forget(state)
        raise
    forget(state)
    return out


def refusal_message(e: ApiError) -> str:
    """What a refused decision means for the reviewer. The claim never changes on a refusal."""
    if e.status == 403:
        return f"Refused: {e}. The claim was not changed and still waits for a decision."
    if e.status == 409:
        return f"Not recorded: {e}. Someone may have decided it already; the page now shows the latest state."
    if e.status == 422:
        return f"The decision was not accepted: {e}."
    if e.status in (0, 503):
        return f"Nothing was decided: {e}. Try again later."
    return f"The decision failed: {e}. The claim was not changed."


def when(iso: str | None) -> str:
    """'2026-12-02 22:14 UTC' from an ISO time, or the text as given if it isn't one."""
    if not iso:
        return ""
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return str(iso)
    if t.tzinfo is not None:
        t = t.astimezone(timezone.utc)
    return t.strftime("%Y-%m-%d %H:%M UTC")


def decided_summary(decision: dict) -> str:
    """'Denied by alice on 2026-12-02 22:14 UTC. Overrides the AI recommendation (Approve).'"""
    status = DECIDED_STATUS.get(decision.get("status"), str(decision.get("status", "")).title())
    at = when(decision.get("decided_at"))
    ai = decision.get("agent_recommendation")
    ai_label = DECISION_LABELS.get(ai, ai)
    agrees = decision.get("agrees_with_agent")
    if agrees is True:
        rel = f"Agrees with the AI ({ai_label})."
    elif agrees is False:
        rel = f"Overrides the AI recommendation ({ai_label})."
    else:
        rel = "The AI had escalated: this was the reviewer's judgment."
    return f"{status} by {decision.get('decided_by')}{' on ' + at if at else ''}. {rel}"
