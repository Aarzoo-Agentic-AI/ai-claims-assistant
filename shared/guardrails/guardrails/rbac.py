"""Who may do what (Step 2.8): one table from permission to roles.

    from guardrails.rbac import allowed
    allowed(principal, "agent:decide")    # True for adjuster / senior_adjuster

The orchestrator API checks this on every route. The services keep their own
role checks as well (defence in depth): claims-api still refuses status changes
from anyone but a human reviewer, and requires a senior adjuster above the
high-dollar threshold; customer-api still guards `/pii`.

`claims_agent` has no permission here: the agent calls the services directly
with its own token, never through the workbench API.
"""

from __future__ import annotations

from typing import Mapping

from .auth import Principal

REVIEWERS = frozenset({"adjuster", "senior_adjuster"})
READERS = REVIEWERS | {"clinical_reviewer", "auditor"}

PERMISSIONS: Mapping[str, frozenset[str]] = {
    "claims:read": READERS,            # work queue and claim detail (tokens only)
    "claims:pii": REVIEWERS,           # member contact details on the claim screen (never the SSN)
    "agent:run": REVIEWERS,            # start an AI review
    "agent:status": READERS,           # see a review and its recommendation
    "agent:decide": REVIEWERS,         # decide a paused review (claims-api applies the high-dollar rule)
    "audit:read": frozenset({"auditor"}),  # the audit trail
}


def roles_for(permission: str) -> frozenset[str]:
    """Roles that hold `permission`. An unknown permission has none (fail closed)."""
    return PERMISSIONS.get(permission, frozenset())


def allowed(principal: Principal, permission: str) -> bool:
    return bool(principal.roles & roles_for(permission))
