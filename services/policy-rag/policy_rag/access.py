"""Authorization ("auth") metadata on chunks, and the access check used at
retrieval time.

Every chunk carries who may read it. Retrieval applies the check twice:
as a vector-store pre-filter (``chroma_where``) and again on the results
(``check_access``), so a missing or wrong filter cannot leak a chunk.
"""

from __future__ import annotations

from dataclasses import dataclass, field

CLASSIFICATION_LEVELS = {"public": 0, "internal": 1, "confidential": 2, "restricted": 3}

# Highest classification each role may read.
ROLE_CLEARANCE = {
    # The AI agent's own service identity: policy text only, never confidential,
    # restricted or PHI-bearing chunks, whoever it is working for.
    "claims_agent": "internal",
    "adjuster": "confidential",
    "senior_adjuster": "confidential",
    "clinical_reviewer": "restricted",
    "auditor": "restricted",
}

# Purposes of use that permit reading chunks flagged as containing PHI.
PHI_PURPOSES = {"payment", "clinical_review", "audit"}


@dataclass(frozen=True)
class AccessContext:
    """Who is asking, and why. Built from the user's JWT, never from LLM output."""

    user_id: str
    roles: frozenset[str]
    tenant_id: str
    purpose: str = "payment"
    plan_id: str | None = None        # member's plan: only that plan's chunks
    service_date: str | None = None   # ISO date: only policies in effect then
    attributes: dict = field(default_factory=dict)

    def clearance(self) -> int:
        levels = [CLASSIFICATION_LEVELS[ROLE_CLEARANCE[r]] for r in self.roles if r in ROLE_CLEARANCE]
        return max(levels, default=-1)


def _slug(value: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in value)


def build_auth_metadata(entry: dict, tenant_id: str, *, contains_phi: bool) -> dict:
    """Auth metadata for a chunk, from the manifest entry and the guard result.

    A chunk where the guard found PHI is raised to 'restricted', so only roles
    cleared for PHI (and a PHI purpose) can retrieve it.
    """
    classification = "restricted" if contains_phi else entry.get("classification", "internal")
    if classification not in CLASSIFICATION_LEVELS:
        raise ValueError(f"unknown classification {classification!r} for {entry.get('doc_id')}")
    roles = sorted(entry.get("allowed_roles") or [])
    plans = sorted(entry.get("plan_ids") or [])
    meta = {
        "tenant_id": tenant_id,
        "classification": classification,
        "classification_level": CLASSIFICATION_LEVELS[classification],
        "allowed_roles": ",".join(roles),
        "plan_ids": ",".join(plans),
        "contains_phi": contains_phi,
    }
    # Boolean flags so a vector store without list support can filter on them.
    meta.update({f"role_{_slug(r)}": True for r in roles})
    meta.update({f"plan_{_slug(p)}": True for p in plans})
    return meta


def check_access(meta: dict, ctx: AccessContext) -> tuple[bool, str]:
    """Return (allowed, reason). Fail closed on missing metadata."""
    if not meta.get("tenant_id") or meta.get("tenant_id") != ctx.tenant_id:
        return False, "tenant_mismatch"
    allowed_roles = set(filter(None, str(meta.get("allowed_roles", "")).split(",")))
    if not allowed_roles & set(ctx.roles):
        return False, "role_not_allowed"
    level = meta.get("classification_level")
    if level is None or ctx.clearance() < int(level):
        return False, "classification_above_clearance"
    if meta.get("contains_phi") and ctx.purpose not in PHI_PURPOSES:
        return False, "phi_purpose_not_allowed"
    if ctx.plan_id:
        plans = set(filter(None, str(meta.get("plan_ids", "")).split(",")))
        if ctx.plan_id not in plans:
            return False, "plan_mismatch"
    if ctx.service_date:
        start, end = meta.get("effective_date") or "", meta.get("end_date") or ""
        if (start and ctx.service_date < start) or (end and ctx.service_date > end):
            return False, "not_in_effect_on_service_date"
    return True, "ok"


def chroma_where(ctx: AccessContext) -> dict:
    """Vector-store pre-filter equivalent to the role/tenant/plan/classification checks."""
    clauses: list[dict] = [
        {"tenant_id": ctx.tenant_id},
        {"classification_level": {"$lte": ctx.clearance()}},
    ]
    role_flags = [{f"role_{_slug(r)}": True} for r in sorted(ctx.roles)]
    if len(role_flags) == 1:
        clauses.append(role_flags[0])
    elif role_flags:
        clauses.append({"$or": role_flags})
    else:
        clauses.append({"tenant_id": "__no_roles__"})  # no roles: match nothing
    if ctx.plan_id:
        clauses.append({f"plan_{_slug(ctx.plan_id)}": True})
    if ctx.purpose not in PHI_PURPOSES:
        clauses.append({"contains_phi": False})
    return {"$and": clauses}
