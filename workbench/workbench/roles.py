"""Role labels and what each role may do, for the UI. The rules themselves are guardrails.rbac,
the table the orchestrator enforces; the UI only uses it to hide what would be refused."""

from __future__ import annotations

from guardrails.rbac import roles_for

ROLE_LABELS = {
    "adjuster": "Adjuster",
    "senior_adjuster": "Senior adjuster",
    "clinical_reviewer": "Clinical reviewer",
    "auditor": "Auditor",
}

ROLE_ABILITIES = {
    "adjuster": "Review claims, run the AI review and decide (up to $10,000)",
    "senior_adjuster": "Everything an adjuster does, plus high-dollar claims",
    "clinical_reviewer": "Read claims and AI reviews; no decisions, no contact details",
    "auditor": "Read claims and the audit trail; no decisions",
}


def label(role: str) -> str:
    return ROLE_LABELS.get(role, role)


def can(role: str, permission: str) -> bool:
    return role in roles_for(permission)
