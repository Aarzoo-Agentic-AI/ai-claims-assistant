"""The claim queue (Step 3.2): turning `GET /claims` rows into table rows, and keeping the
list in this person's session so a click doesn't fetch (and audit) it again.

No Streamlit imports: the rules are tested on their own.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any

from . import session as ws
from .api import Api

STATUS_FILTERS: dict[str, str | None] = {
    "All": None,
    "Submitted": "SUBMITTED",
    "Pended": "PENDED",
    "Approved": "APPROVED",
    "Denied": "DENIED",
    "Paid": "PAID",
}
DEFAULT_FILTER = "Submitted"  # what still needs work
LIMIT = 200
MAX_AGE_S = 60
QUEUE = "queue"  # session key; cleared with everything else on sign-out

COLUMNS = ["Claim ID", "Member", "CPT", "Billed", "Service date", "Received", "Status", "Flags"]


def mask_member(token: object) -> str:
    """`MBR-…3f9a1c`: enough to spot one member across claims, not the whole identifier."""
    t = str(token or "")
    if len(t) <= 10:
        return "…"
    prefix = t[:4] if t[3:4] == "-" else ""
    return f"{prefix}…{t[-6:]}"


def flags(claim: dict[str, Any]) -> str:
    """Flags set by claims-api, never worked out here."""
    out = []
    if claim.get("high_dollar"):
        out.append("Senior review")
    if claim.get("notes_injection_flagged"):
        out.append("Notes flagged")
    return ", ".join(out)


def table_rows(claims: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Oldest received first, then claim ID. Only these columns leave this function."""
    ordered = sorted(claims, key=lambda c: (str(c.get("received_date", "")), str(c.get("claim_id", ""))))
    return [
        {
            "Claim ID": str(c.get("claim_id", "")),
            "Member": mask_member(c.get("member_token")),
            "CPT": str(c.get("cpt_code", "")),
            "Billed": float(c.get("billed_amount") or 0),
            "Service date": str(c.get("service_date", "")),
            "Received": str(c.get("received_date", "")),
            "Status": str(c.get("status", "")).title(),
            "Flags": flags(c),
        }
        for c in ordered
    ]


def load(state: MutableMapping[str, Any], api: Api, status: str | None, *, refresh: bool = False) -> list[dict]:
    """The queue for `status`, from this session if it's fresh; otherwise from the API.

    Reused until the filter changes, Refresh is pressed or it is 60 seconds old. A failed
    call raises ApiError and keeps nothing.
    """
    q = state.get(QUEUE)
    now = ws.clock()
    if refresh or not isinstance(q, dict) or q.get("status") != status or now - q.get("at", 0) >= MAX_AGE_S:
        rows = api.list_claims(status=status, limit=LIMIT)
        q = {"status": status, "rows": rows, "at": now}
        state[QUEUE] = q
    return q["rows"]
