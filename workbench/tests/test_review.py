"""Review page rules without Streamlit (Step 3.3): selection, session reuse, polling, labels."""

import pytest

from workbench import review as rv
from workbench import session as ws
from workbench.api import ApiError

TABLE = [{"Claim ID": "CLM-2026-1001"}, {"Claim ID": "CLM-2026-1002"}]


def test_selected_claim_needs_exactly_one_valid_row():
    assert rv.selected_claim([1], TABLE) == "CLM-2026-1002"
    assert rv.selected_claim([], TABLE) is None
    assert rv.selected_claim([0, 1], TABLE) is None
    assert rv.selected_claim([5], TABLE) is None
    assert rv.selected_claim([-1], TABLE) is None


def test_opening_another_claim_forgets_the_previous_one():
    state = {rv.SELECTED: "CLM-2026-1001", rv.CLAIM: {"claim_id": "CLM-2026-1001"}, rv.REVIEW: {"claim_id": "x"}}
    rv.open_claim(state, "CLM-2026-1001")
    assert rv.CLAIM in state  # same claim: kept
    rv.open_claim(state, "CLM-2026-1002")
    assert state == {rv.SELECTED: "CLM-2026-1002"}


def test_confidence_bands_match_the_low_confidence_rule():
    assert [rv.confidence_band(c) for c in (0.69, 0.7, 0.84, 0.85, None)] == ["Low", "Medium", "Medium", "High",
                                                                             "Unknown"]


class FakeApi:
    def __init__(self):
        self.calls: list[str] = []
        self.latest = None
        self.statuses = ["running", "awaiting_decision"]
        self.start_status = 202

    def get_claim(self, claim_id):
        self.calls.append(f"claim {claim_id}")
        return {"claim_id": claim_id}

    def latest_review(self, claim_id):
        self.calls.append(f"latest {claim_id}")
        return self.latest

    def get_review(self, thread_id):
        self.calls.append(f"poll {thread_id}")
        return {"thread_id": thread_id, "status": self.statuses.pop(0)}

    def start_review(self, claim_id):
        self.calls.append(f"start {claim_id}")
        if self.start_status != 202:
            raise ApiError(self.start_status, "refused")
        self.latest = {"thread_id": "T1", "status": "queued"}
        return {"thread_id": "T1"}


@pytest.fixture(autouse=True)
def now(monkeypatch):
    t = {"v": 1000.0}
    monkeypatch.setattr(ws, "clock", lambda: t["v"])
    return t


def test_claim_and_review_are_fetched_once_and_a_running_review_is_polled(now):
    state: dict = {}
    api = FakeApi()
    rv.claim(state, api, "CLM-2026-1001"), rv.claim(state, api, "CLM-2026-1001")
    assert rv.review(state, api, "CLM-2026-1001") is None
    assert rv.review(state, api, "CLM-2026-1001") is None
    assert api.calls == ["claim CLM-2026-1001", "latest CLM-2026-1001"]  # reruns don't refetch

    assert rv.start(state, api, "CLM-2026-1001")["status"] == "queued"
    assert rv.review(state, api, "CLM-2026-1001")["status"] == "queued"  # just fetched: no second call
    now["v"] += 5
    assert rv.review(state, api, "CLM-2026-1001")["status"] == "running"  # active: polled
    now["v"] += 5
    assert rv.review(state, api, "CLM-2026-1001")["status"] == "awaiting_decision"
    now["v"] += 5
    assert rv.review(state, api, "CLM-2026-1001")["status"] == "awaiting_decision"  # finished: not polled
    assert api.calls[2:] == ["start CLM-2026-1001", "latest CLM-2026-1001", "poll T1", "poll T1"]


def test_starting_while_one_runs_follows_the_running_review():
    state: dict = {}
    api = FakeApi()
    api.start_status = 409
    api.latest = {"thread_id": "T0", "status": "running"}
    assert rv.start(state, api, "CLM-2026-1001")["thread_id"] == "T0"
    api.start_status = 429
    with pytest.raises(ApiError):
        rv.start(state, api, "CLM-2026-1001")


def test_elapsed_and_cited_ids():
    assert rv.elapsed("2026-12-01T10:00:00+00:00", 1796119272.0) == "1:12"
    assert rv.elapsed(None, 0) == rv.elapsed("not a time", 0) == ""
    rec = {"policy_citations": [{"chunk_id": "A::1::0"}, {"chunk_id": "B::2::0"}]}
    assert rv.cited_ids(rec) == {"A::1::0", "B::2::0"} and rv.cited_ids(None) == set()
