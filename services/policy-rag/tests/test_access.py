import pytest

from policy_rag import AccessContext, build_auth_metadata, check_access, chroma_where

TENANT = "mock-healthcare-test-co"
ENTRY = {
    "doc_id": "MP-RAD-001",
    "plan_ids": ["GOLD-PPO-2026", "SILVER-PPO-2026"],
    "classification": "internal",
    "allowed_roles": ["adjuster", "clinical_reviewer"],
}


def meta(**overrides):
    m = build_auth_metadata(ENTRY, TENANT, contains_phi=False)
    m.update({"effective_date": "2026-01-01", "end_date": "2026-12-31"})
    m.update(overrides)
    return m


def ctx(**overrides):
    base = dict(user_id="u1", roles=frozenset({"adjuster"}), tenant_id=TENANT)
    base.update(overrides)
    return AccessContext(**base)


def test_allowed():
    assert check_access(meta(), ctx(plan_id="GOLD-PPO-2026", service_date="2026-05-01")) == (True, "ok")


@pytest.mark.parametrize(
    "m, c, reason",
    [
        (meta(), ctx(tenant_id="other-tenant"), "tenant_mismatch"),
        (meta(), ctx(roles=frozenset({"auditor"})), "role_not_allowed"),
        (meta(), ctx(plan_id="BRONZE-EPO-2026"), "plan_mismatch"),
        (meta(), ctx(service_date="2025-12-31"), "not_in_effect_on_service_date"),
        (meta(classification_level=3), ctx(), "classification_above_clearance"),
        ({}, ctx(), "tenant_mismatch"),  # missing metadata fails closed
    ],
)
def test_denied(m, c, reason):
    assert check_access(m, c) == (False, reason)


def test_phi_chunk_needs_clearance_and_purpose():
    phi = build_auth_metadata(ENTRY, TENANT, contains_phi=True)
    assert phi["classification"] == "restricted"
    assert check_access(phi, ctx())[1] == "classification_above_clearance"
    reviewer = ctx(roles=frozenset({"clinical_reviewer"}))
    assert check_access(phi, reviewer) == (True, "ok")
    assert check_access(phi, ctx(roles=frozenset({"clinical_reviewer"}), purpose="analytics"))[1] == "phi_purpose_not_allowed"


def test_chroma_where_matches_check():
    where = chroma_where(ctx(plan_id="GOLD-PPO-2026"))
    clauses = where["$and"]
    assert {"tenant_id": TENANT} in clauses
    assert {"role_adjuster": True} in clauses
    assert {"plan_GOLD_PPO_2026": True} in clauses
    assert {"classification_level": {"$lte": 2}} in clauses
