"""Step 2.8: the permission table."""

import pytest

from guardrails import ROLES, Principal
from guardrails.rbac import PERMISSIONS, allowed, roles_for

EXPECTED = {
    "claims:read": {"adjuster", "senior_adjuster", "clinical_reviewer", "auditor"},
    "claims:pii": {"adjuster", "senior_adjuster"},
    "agent:run": {"adjuster", "senior_adjuster"},
    "agent:status": {"adjuster", "senior_adjuster", "clinical_reviewer", "auditor"},
    "agent:decide": {"adjuster", "senior_adjuster"},
    "audit:read": {"auditor"},
}


def test_the_table_is_exactly_as_reviewed():
    assert {k: set(v) for k, v in PERMISSIONS.items()} == EXPECTED


def test_only_known_roles():
    assert set().union(*PERMISSIONS.values()) <= ROLES


def test_the_agent_has_no_workbench_permission():
    agent = Principal("claims-agent", frozenset({"claims_agent"}))
    assert not any(allowed(agent, p) for p in PERMISSIONS)


@pytest.mark.parametrize("perm", ["", "claims:write", "admin", "audit:*"])
def test_unknown_permission_is_denied(perm):
    assert roles_for(perm) == frozenset()
    assert not allowed(Principal("x", frozenset(ROLES)), perm)


def test_any_held_role_is_enough():
    both = Principal("x", frozenset({"auditor", "adjuster"}))
    assert allowed(both, "audit:read") and allowed(both, "agent:decide")
