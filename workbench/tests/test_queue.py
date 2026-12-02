"""Queue rules without Streamlit (Step 3.2): masking, flags, order, and reuse within the session."""

import pytest

from workbench import queue
from workbench import session as ws
from workbench.api import ApiError

ROW = {"claim_id": "CLM-2026-1003", "member_token": "MBR-0a1b2c3d4e5f", "service_date": "2026-02-20",
       "received_date": "2026-03-05", "cpt_code": "70551", "billed_amount": 12400.0, "status": "SUBMITTED",
       "high_dollar": True, "notes_injection_flagged": False}


def test_member_token_is_shortened():
    assert queue.mask_member("MBR-0a1b2c3d4e5f") == "MBR-…3d4e5f"
    assert queue.mask_member("X0a1b2c3d4e5f99") == "…4e5f99"  # no prefix: the last 6 only
    assert queue.mask_member("MBR-123") == "…"  # too short to shorten safely: nothing shown
    assert queue.mask_member(None) == "…"


def test_flags_come_from_claims_api_fields():
    assert queue.flags(ROW) == "Senior review"
    assert queue.flags({**ROW, "high_dollar": False, "notes_injection_flagged": True}) == "Notes flagged"
    assert queue.flags({**ROW, "notes_injection_flagged": True}) == "Senior review, Notes flagged"
    assert queue.flags({}) == ""


def test_table_rows_order_and_columns():
    rows = queue.table_rows([
        {**ROW, "claim_id": "CLM-2026-1003", "received_date": "2026-03-05"},
        {**ROW, "claim_id": "CLM-2026-1002", "received_date": "2026-03-01"},
        {**ROW, "claim_id": "CLM-2026-1001", "received_date": "2026-03-01"},
    ])
    assert [r["Claim ID"] for r in rows] == ["CLM-2026-1001", "CLM-2026-1002", "CLM-2026-1003"]
    assert all(list(r) == queue.COLUMNS for r in rows)
    r = rows[0]
    assert (r["Member"], r["Billed"], r["Status"], r["Flags"]) == ("MBR-…3d4e5f", 12400.0, "Submitted", "Senior review")
    assert "MBR-0a1b2c3d4e5f" not in str(rows)


class FakeApi:
    def __init__(self):
        self.calls: list[str | None] = []
        self.fail = False

    def list_claims(self, status=None, limit=None):
        self.calls.append(status)
        assert limit == queue.LIMIT
        if self.fail:
            raise ApiError(0, "The orchestrator API is not reachable")
        return [{**ROW, "status": status or "SUBMITTED"}]


@pytest.fixture
def now(monkeypatch):
    t = {"v": 1_000.0}
    monkeypatch.setattr(ws, "clock", lambda: t["v"])
    return t


def test_the_list_is_reused_until_refresh_filter_change_or_60_seconds(now):
    state: dict = {}
    api = FakeApi()
    queue.load(state, api, "SUBMITTED")
    now["v"] += 59
    queue.load(state, api, "SUBMITTED")
    assert api.calls == ["SUBMITTED"]  # a click within a minute: no new call, no new audit row
    queue.load(state, api, "SUBMITTED", refresh=True)
    queue.load(state, api, None)
    now["v"] += 60
    queue.load(state, api, None)
    assert api.calls == ["SUBMITTED", "SUBMITTED", None, None]


def test_a_failed_call_keeps_nothing_new(now):
    state: dict = {}
    api = FakeApi()
    queue.load(state, api, "SUBMITTED")
    api.fail = True
    with pytest.raises(ApiError):
        queue.load(state, api, "PAID")
    assert state[queue.QUEUE]["status"] == "SUBMITTED"


def test_sign_out_clears_the_queue_and_everything_else():
    state: dict = {ws.AUTH: ws.Session("alice", "adjuster", "tok", 9e9, 0.0), queue.QUEUE: {"rows": [ROW]},
                   "queue_status": "All"}
    ws.sign_out(state, "idle")
    assert state == {ws.LOGOUT: "idle"}
