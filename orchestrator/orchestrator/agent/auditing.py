"""The orchestrator's audit rows (Step 2.7), in the shared hash-chained log ($AUDIT_DB).

- agent_analysis: one row per review, written by the `report` node before the
  run pauses for a human. If it can't be written the run stops there (fail
  closed): the review is never offered for a decision without its audit row.
- human_decision: one row per decision attempt, refused ones included, written
  by resume_review. The status change itself is audited by claims-api in the
  same transaction as the change (fail closed); this row ties it to the
  review (thread, recommendation, agreement with the agent).

Rows hold names, IDs and codes for outcomes, never values: the tools called,
the PHI *field names* the agent was shown, never the data itself, and never
the reviewer's free-text reason.
"""

from __future__ import annotations

import os
from typing import Any

from guardrails import AuditLog
from guardrails.audit import DEFAULT_AUDIT_DB

SERVICE = "orchestrator"

# PHI fields each tool returns to the LLM (names only; values are tokenized or codes).
PHI_FIELDS_BY_TOOL: dict[str, tuple[str, ...]] = {
    "getClaim": ("claim.member_token", "claim.service_date", "claim.received_date", "claim.cpt_code",
                 "claim.modifiers", "claim.icd10_codes", "claim.billed_amount", "claim.notes", "claim.prior_auth"),
    "getCustomer": ("member.member_token", "member.plan_id", "member.eligibility_start", "member.eligibility_end",
                    "member.deductible", "member.out_of_pocket"),
    "getClaimHistory": ("history.service_date", "history.cpt_code", "history.icd10_codes", "history.billed_amount",
                        "history.prior_auth_number"),
    "searchPolicy": (),  # policy text, no PHI
    "generateRecommendation": (),
}


def open_audit(path: str | None = None) -> AuditLog:
    """The orchestrator's AuditLog on $AUDIT_DB (default data/local/audit.db). Needs $AUDIT_KEY."""
    return AuditLog(path or os.environ.get("AUDIT_DB") or DEFAULT_AUDIT_DB, service=SERVICE)


def phi_fields(tool_log: list[dict[str, str]]) -> list[str]:
    seen: dict[str, None] = {}
    for t in tool_log:
        if t.get("outcome") == "ok":
            for f in PHI_FIELDS_BY_TOOL.get(t.get("tool", ""), ()):
                seen[f] = None
    return list(seen)


def record_analysis(audit: AuditLog, ctx: Any, *, status: str, stop_reason: str | None,
                    recommendation: dict[str, Any], tool_log: list[dict[str, str]]) -> int:
    return audit.record(
        "agent_analysis",
        actor=ctx.reviewer,  # the reviewer the agent worked for
        role=ctx.reviewer_role,
        claim_id=ctx.claim_id,
        tools_called=[t["tool"] for t in tool_log],
        phi_fields_accessed=phi_fields(tool_log),
        model=ctx.model,
        prompt_version=ctx.prompt.version,
        langsmith_run_id=ctx.langsmith_run_id,
        agent=ctx.clients.settings.agent_subject,
        llm_provider=ctx.llm_provider,
        prompt_sha256=ctx.prompt.sha256,
        run_status=status,
        stop_reason=stop_reason,
        tool_failures=[f"{t['tool']}:{t['outcome']}" for t in tool_log if t.get("outcome") != "ok"],
        recommendation_id=recommendation.get("recommendation_id"),
        recommendation=recommendation.get("recommendation"),
        confidence=recommendation.get("confidence"),
        origin=recommendation.get("origin"),
        risk_flags=recommendation.get("risk_flags"),
        rules_applied=recommendation.get("rules_applied"),
        citations=[c.get("citation") for c in recommendation.get("policy_citations") or []],
        search_ids=recommendation.get("search_ids"),
        events=sorted({e.get("event", "?") for e in ctx.events}),
    )


def record_decision(audit: AuditLog, *, thread_id: str, claim_id: str | None, outcome: str,
                    actor: str | None = None, roles: list[str] | None = None, action: str | None = None,
                    detail: str | None = None, state: dict[str, Any] | None = None,
                    reason_pii_redacted: dict[str, int] | None = None) -> int:
    state = state or {}
    rec = state.get("recommendation") or {}
    decided = state.get("decision") or {}
    return audit.record(
        "human_decision",
        actor=actor,
        roles=roles or [],
        claim_id=claim_id,
        decision=action,
        thread_id=thread_id,
        outcome=outcome,
        detail=detail,
        recommendation_id=rec.get("recommendation_id"),
        agent_recommendation=rec.get("recommendation"),
        status=decided.get("status"),
        from_status=decided.get("from_status"),
        agrees_with_agent=decided.get("agrees_with_agent"),
        # counts per type as text ("PHONE=1"): a dict keyed PHONE/SSN reads as PII to scanners
        reason_pii_redacted=",".join(f"{k}={v}" for k, v in sorted(reason_pii_redacted.items())) if reason_pii_redacted else None,
    )
