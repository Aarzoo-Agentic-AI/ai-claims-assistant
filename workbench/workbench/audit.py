"""The audit page's rules (Step 3.5), without Streamlit: which trail is open, keeping it in the
session (every read of a trail is itself audited), the chain banner, and one readable line per row.

Audit rows hold no PII values by design (tokens, counts and IDs only). They are still shown as data.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from datetime import datetime, timezone
from typing import Any

from .api import Api
from .roles import label

CLAIMS = "audit_claims"      # the claim IDs to choose from
TRAIL = "audit_trail"        # {"claim_id", "data"}: the last trail read
PICK = "audit_claim_pick"    # the claim chosen (a widget key; set by "View audit trail" on the review page)
CLAIMS_LIMIT = 500

State = MutableMapping[str, Any]

EVENT_LABELS = {
    "login": "Sign-in",
    "claims_read": "Claim read",
    "agent_analysis": "AI analysis",
    "human_decision": "Human decision",
    "claim_status_change": "Status change",
    "member_pii_access": "Member contact viewed",
    "detokenize": "Personal data decrypted",
    "policy_search": "Policy search",
    "audit_read": "Audit trail read",
}
READS = ("claims_read",)  # hidden by "Hide claim reads": opening a claim writes several


def event_label(event: str | None) -> str:
    return EVENT_LABELS.get(event or "", event or "?")


def claim_ids(state: State, api: Api, *, refresh: bool = False) -> list[str]:
    """Every claim ID the auditor may pick, newest first. Read once per session (each list is audited)."""
    if refresh or not isinstance(state.get(CLAIMS), list):
        rows = api.list_claims(limit=CLAIMS_LIMIT)
        state[CLAIMS] = sorted({str(r.get("claim_id")) for r in rows if r.get("claim_id")}, reverse=True)
    return state[CLAIMS]


def load(state: State, api: Api, claim_id: str, *, refresh: bool = False) -> dict:
    """The claim's trail. Read again only for another claim or on Refresh: every read writes an audit row."""
    t = state.get(TRAIL)
    if refresh or not isinstance(t, dict) or t.get("claim_id") != claim_id:
        t = {"claim_id": claim_id, "data": api.audit_trail(claim_id)}
        state[TRAIL] = t
    return t["data"]


def short(h: str | None) -> str:
    h = str(h or "")
    return f"{h[:4]}…{h[-4:]}" if len(h) > 12 else h


def chain_banner(chain: dict) -> tuple[bool, str]:
    """(ok, text). The check covers the whole log, every claim, not only this trail."""
    if chain.get("ok"):
        return True, (f"Chain verified: {chain.get('rows')} rows in the whole log (every claim), "
                      f"head #{chain.get('head_seq')} · {short(chain.get('head_hash'))}.")
    return False, (f"Chain broken at row {chain.get('first_bad_seq')}: {chain.get('problem')}. "
                   "Rows from there on may have been changed, removed or inserted. "
                   "Don't rely on this trail; report it.")


def when(ts: str | None) -> str:
    """'2026-12-02 22:14:05' in UTC."""
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return str(ts or "")
    if t.tzinfo is not None:
        t = t.astimezone(timezone.utc)
    return t.strftime("%Y-%m-%d %H:%M:%S")


def _conf(v: Any) -> str:
    return f"{v:.2f}" if isinstance(v, (int, float)) else "?"


def summary(e: dict) -> str:
    """One line per row, from the row's own fields."""
    ev, outcome = e.get("event"), e.get("outcome")
    if ev == "agent_analysis":
        parts = [f"{e.get('recommendation')} · confidence {_conf(e.get('confidence'))}",
                 f"{len(e.get('tools_called') or [])} tools", f"model {e.get('model')}"]
        if e.get("origin") == "system":
            parts.append(f"written by the system ({e.get('run_status')})")
        if e.get("rules_applied"):
            parts.append("rules: " + ", ".join(e["rules_applied"]))
        if e.get("tool_failures"):
            parts.append("failed: " + ", ".join(e["tool_failures"]))
        return " · ".join(parts)
    if ev == "human_decision":
        if outcome in ("changed", "already_recorded"):
            agrees = e.get("agrees_with_agent")
            rel = ("agrees with the AI" if agrees is True else
                   f"overrides the AI ({e.get('agent_recommendation')})" if agrees is False else "the AI had escalated")
            return f"{e.get('decision')} · {e.get('from_status')} → {e.get('status')} · {rel}"
        return f"{e.get('decision') or '?'} refused: {outcome}" + (f" ({e['detail']})" if e.get("detail") else "")
    if ev == "claim_status_change":
        if outcome == "changed":
            return f"{e.get('from_status')} → {e.get('to_status')}"
        return f"to {e.get('decision')} refused: {outcome}"
    if ev == "claims_read":
        return str(e.get("route") or "read")
    if ev == "audit_read":
        return "read this trail"
    if ev == "policy_search":
        return (f"{len(e.get('returned') or [])} passages returned, {len(e.get('blocked') or [])} blocked"
                + (f" · on behalf of {e['on_behalf_of']}" if e.get("on_behalf_of") else ""))
    if ev == "member_pii_access":
        return (f"{outcome} · purpose {e.get('purpose')}"
                + (f" · {len(e['fields'])} fields" if e.get("fields") else ""))
    return str(outcome or "")


def rows(data: dict, *, hide_reads: bool = False, events: list[str] | None = None) -> list[dict]:
    """The claim's rows and its related rows, in chain order (seq), filtered. Each keeps its source row."""
    merged = [*(data.get("entries") or []), *(data.get("related") or [])]
    out = []
    for e in sorted(merged, key=lambda r: r.get("seq") or 0):
        if hide_reads and e.get("event") in READS:
            continue
        if events is not None and event_label(e.get("event")) not in events:
            continue
        out.append(e)
    return out


def table(entries: list[dict]) -> list[dict]:
    link = {"search": "related: policy search", "member": "related: the member's contact"}
    return [
        {
            "#": e.get("seq"),
            "Time (UTC)": when(e.get("ts")),
            "Service": str(e.get("service") or ""),
            "Event": event_label(e.get("event")) + (f" ({link[e['link']]})" if e.get("link") in link else ""),
            "Who": str(e.get("actor") or "—"),
            "Role": ", ".join(label(r) for r in e.get("roles") or []),
            "Outcome": str(e.get("outcome") or ""),
            "Summary": summary(e),
        }
        for e in entries
    ]


def selected(selection_rows: list[int], entries: list[dict]) -> dict | None:
    if len(selection_rows) != 1 or not 0 <= selection_rows[0] < len(entries):
        return None
    return entries[selection_rows[0]]
