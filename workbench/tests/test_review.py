"""Review page rules without Streamlit (Steps 3.3–3.4): selection, session reuse, polling, labels,
the human decision."""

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


# ------------------------------------------------------------ the decision (Step 3.4)


def waiting(decider_roles):
    return {"status": "awaiting_decision", "review": {"decider_roles": decider_roles}}


def test_who_may_decide_follows_the_roles_and_the_paused_review():
    both = waiting(["adjuster", "senior_adjuster"])
    assert rv.may_decide("adjuster", both) == (True, None)
    assert rv.may_decide("senior_adjuster", waiting(["senior_adjuster"])) == (True, None)
    shown, why = rv.may_decide("adjuster", waiting(["senior_adjuster"]))
    assert shown and "senior adjuster must decide" in why  # shown, disabled
    for role in ("clinical_reviewer", "auditor"):
        assert rv.may_decide(role, both) == (False, None)
    assert rv.may_decide("adjuster", {"status": "decided"}) == (False, None)
    assert rv.may_decide("adjuster", None) == (False, None)
    assert rv.may_decide("adjuster", {"status": "awaiting_decision"}) == (True, None)  # roles unknown: the API decides


def test_agree_override_or_your_own_judgment():
    deny = {"recommendation": "DENY"}
    assert rv.agreement(deny, None) == "The AI recommends: Deny."
    assert rv.agreement(deny, "DENY") == "Agrees with the AI (Deny)."
    assert rv.agreement(deny, "APPROVE") == "Overrides the AI recommendation (Deny)."
    assert rv.agreement({"recommendation": "PEND_FOR_INFO"}, "PEND") == "Agrees with the AI (Pend for information)."
    assert rv.agreement({"recommendation": "ESCALATE"}, "APPROVE") == "The AI escalated: this is your judgment."


def test_form_problems():
    assert rv.form_problems("DENY", "No PA on file.", True) == []
    assert rv.form_problems(None, "  ab ", False) == ["Choose an action.", "Give a reason (at least 3 characters).",
                                                      "Confirm that you reviewed the claim and the evidence."]
    assert rv.form_problems("OVERRIDE", "x" * 1001, True) == ["Choose an action.",
                                                              "Shorten the reason to 1000 characters."]


class DecideApi:
    def __init__(self, status=200):
        self.status, self.sent = status, []

    def decide(self, thread_id, action, reason):
        self.sent.append((thread_id, action, reason))
        if self.status != 200:
            raise ApiError(self.status, {"outcome": "x", "detail": "refused"})
        return {"decision": {"status": "DENIED"}}


def full_state():
    return {rv.SELECTED: "CLM-2026-1001", rv.CLAIM: {}, rv.REVIEW: {}, "queue": {}, "decision_reason": "kept"}


def test_a_decision_reads_the_claim_review_and_queue_again():
    state, api = full_state(), DecideApi()
    rv.decide(state, api, "T1", "DENY", "  No PA on file.  ")
    assert api.sent == [("T1", "DENY", "No PA on file.")]
    assert state == {rv.SELECTED: "CLM-2026-1001", "decision_reason": "kept"}

    state = full_state()
    with pytest.raises(ApiError):
        rv.decide(state, DecideApi(409), "T1", "DENY", "No PA on file.")
    assert rv.CLAIM not in state and rv.REVIEW not in state  # someone else decided: show it

    for status in (403, 422, 503):
        state = full_state()
        with pytest.raises(ApiError):
            rv.decide(state, DecideApi(status), "T1", "DENY", "No PA on file.")
        assert state == full_state()  # refused: the claim didn't change, nothing to read again


def test_refusal_messages_say_the_claim_was_not_changed():
    msg = rv.refusal_message(ApiError(403, {"detail": "high-dollar claim: a senior adjuster must decide"}))
    assert msg == ("Refused: high-dollar claim: a senior adjuster must decide. "
                   "The claim was not changed and still waits for a decision.")
    assert "Someone may have decided it already" in rv.refusal_message(ApiError(409, "x"))
    assert rv.refusal_message(ApiError(503, "audit unavailable")).startswith("Nothing was decided")
    assert rv.refusal_message(ApiError(0, "not reachable")).startswith("Nothing was decided")
    assert rv.refusal_message(ApiError(422, "invalid")).startswith("The decision was not accepted")


def test_decided_summary():
    d = {"status": "DENIED", "decided_by": "alice", "decided_at": "2026-12-02T22:14:05+00:00",
         "agent_recommendation": "APPROVE", "agrees_with_agent": False}
    assert rv.decided_summary(d) == ("Denied by alice on 2026-12-02 22:14 UTC. "
                                     "Overrides the AI recommendation (Approve).")
    d = {**d, "status": "PENDED", "agent_recommendation": "PEND_FOR_INFO", "agrees_with_agent": True,
         "decided_at": "2026-12-02T17:14:05-05:00"}
    assert rv.decided_summary(d) == "Pended by alice on 2026-12-02 22:14 UTC. Agrees with the AI (Pend for information)."
    d = {**d, "agent_recommendation": "ESCALATE", "agrees_with_agent": None, "decided_at": None}
    assert rv.decided_summary(d) == "Pended by alice. The AI had escalated: this was the reviewer's judgment."
