"""Audit page rules without Streamlit (Step 3.5): reading the trail once, the chain banner, rows and summaries."""

from workbench import audit as au


class FakeApi:
    def __init__(self):
        self.calls: list[str] = []

    def audit_trail(self, claim_id):
        self.calls.append(f"audit {claim_id}")
        return {"claim_id": claim_id, "entries": [], "related": []}

    def list_claims(self, status=None, limit=None):
        self.calls.append(f"claims {limit}")
        return [{"claim_id": "CLM-2026-1001"}, {"claim_id": "CLM-2026-1012"}, {"claim_id": "CLM-2026-1001"}]


def test_the_trail_and_the_claim_list_are_read_once():
    state: dict = {}
    api = FakeApi()
    assert au.claim_ids(state, api) == au.claim_ids(state, api) == ["CLM-2026-1012", "CLM-2026-1001"]
    au.load(state, api, "CLM-2026-1001"), au.load(state, api, "CLM-2026-1001")
    au.load(state, api, "CLM-2026-1001", refresh=True)
    au.load(state, api, "CLM-2026-1012")
    assert api.calls == ["claims 500", "audit CLM-2026-1001", "audit CLM-2026-1001", "audit CLM-2026-1012"]


def test_chain_banner():
    ok, text = au.chain_banner({"ok": True, "rows": 12, "head_seq": 12, "head_hash": "3f9a" + "0" * 56 + "c21e"})
    assert ok and text == "Chain verified: 12 rows in the whole log (every claim), head #12 · 3f9a…c21e."
    ok, text = au.chain_banner({"ok": False, "first_bad_seq": 5, "problem": "hash mismatch"})
    assert not ok and text.startswith("Chain broken at row 5: hash mismatch.") and "Don't rely on this trail" in text


def test_rows_merge_related_rows_in_chain_order_and_filter():
    data = {"entries": [{"seq": 3, "event": "claims_read"}, {"seq": 1, "event": "human_decision"}],
            "related": [{"seq": 2, "event": "policy_search", "link": "search"}]}
    assert [r["seq"] for r in au.rows(data)] == [1, 2, 3]
    assert [r["seq"] for r in au.rows(data, hide_reads=True)] == [1, 2]
    assert [r["seq"] for r in au.rows(data, events=["Policy search"])] == [2]
    assert [r["seq"] for r in au.rows(data, events=[])] == []
    assert au.table(au.rows(data))[1]["Event"] == "Policy search (related: policy search)"


def test_summaries_say_what_happened_and_what_was_refused():
    s = au.summary
    assert s({"event": "agent_analysis", "recommendation": "ESCALATE", "confidence": 0.0, "origin": "system",
              "run_status": "llm_error", "tools_called": ["getClaim"], "model": "m",
              "rules_applied": ["prompt_injection"], "tool_failures": ["getCustomer:upstream_error"]}) == (
        "ESCALATE · confidence 0.00 · 1 tools · model m · written by the system (llm_error) · "
        "rules: prompt_injection · failed: getCustomer:upstream_error")
    assert s({"event": "human_decision", "decision": "APPROVE", "outcome": "changed", "from_status": "SUBMITTED",
              "status": "APPROVED", "agrees_with_agent": False, "agent_recommendation": "DENY"}) == (
        "APPROVE · SUBMITTED → APPROVED · overrides the AI (DENY)")
    assert s({"event": "human_decision", "decision": "DENY", "outcome": "forbidden",
              "detail": "high-dollar claim: a senior adjuster must decide"}) == (
        "DENY refused: forbidden (high-dollar claim: a senior adjuster must decide)")
    assert s({"event": "claim_status_change", "decision": "DENIED", "outcome": "denied_high_dollar"}) == (
        "to DENIED refused: denied_high_dollar")
    assert s({"event": "member_pii_access", "outcome": "granted", "purpose": "member_contact",
              "fields": ["a", "b"]}) == "granted · purpose member_contact · 2 fields"
    assert s({"event": "login", "outcome": "ok"}) == "ok"
    assert au.event_label("something_new") == "something_new"


def test_time_hash_and_selection_helpers():
    assert au.when("2026-12-02T17:14:05-05:00") == "2026-12-02 22:14:05"
    assert au.when("not a time") == "not a time"
    assert au.short("ab" * 32) == "abab…abab" and au.short("abc") == "abc"
    entries = [{"seq": 1}, {"seq": 2}]
    assert au.selected([1], entries) == {"seq": 2}
    assert au.selected([], entries) is None and au.selected([2], entries) is None
