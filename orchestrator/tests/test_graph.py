"""Step 2.4: the review loop, with a scripted chat model against the three real
services in-process. No network, no LLM; the last test is live and opt-in."""

import itertools
import json
import os

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from guardrails import create_token
from orchestrator.agent import ServiceClients, ServiceSettings
from orchestrator.agent.graph import MAX_DATA_CALLS, NUDGE, build_graph, run_review
from orchestrator.agent.tools import ClaimContext, run_config
from orchestrator.llm import PiiGuard

SECRET = "test-secret-" + "x" * 40  # same as conftest.py
SETTINGS = ServiceSettings(jwt_secret=SECRET, timeout_s=5.0)
_ids = itertools.count()


class Scripted(GenericFakeChatModel):
    """Plays back AI messages in order and records what it was sent."""

    seen: list = []

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def scripted(*turns, guard=True):
    msgs = [t if isinstance(t, AIMessage) else AIMessage(content="", tool_calls=t) for t in turns]
    return Scripted(messages=iter(msgs), seen=[], callbacks=[PiiGuard()] if guard else None)


def call(name, **args):
    return {"name": name, "args": args, "id": f"call-{next(_ids)}", "type": "tool_call"}


def clients(services):
    return ServiceClients(SETTINGS, http={s: services[s] for s in ("claims", "customer", "policy")})


def review(services, claim_id, llm):
    return run_review(claim_id, "alice", llm=llm, clients=clients(services), llm_provider="test", model="scripted")


CHECKS_DENY_PA = {"eligibility": "PASS", "duplicate": "PASS", "prior_auth": "FAIL",
                  "network": "PASS", "timely_filing": "PASS", "benefit_limit": "NOT_APPLICABLE"}
SEARCH = {"plan_id": "BRONZE-EPO-2026", "service_date": "2026-10-20"}


def deny_1012(chunk_id="PRIOR-AUTH-LIST-2026::2.1::0"):
    return call("generateRecommendation", recommendation="DENY", confidence=0.8,
                rationale="Shoulder MRI needs prior authorization and none is on file.",
                policy_citations=[{"chunk_id": chunk_id, "quote": "MRI requires prior authorization"}],
                checks=CHECKS_DENY_PA)


def full_1012(services, final=None):
    token = services["tokens"]["M-100010"]
    return [
        [call("getClaim", claim_id="CLM-2026-1012")],
        [call("getCustomer", member_token=token, service_date="2026-10-20"),
         call("getClaimHistory", member_token=token, as_of="2026-10-20")],
        [call("searchPolicy", query="MRI prior authorization", **SEARCH),
         call("searchPolicy", query="retro authorization window", **SEARCH)],
        [final or deny_1012()],
    ]


def claim_status(services, claim_id):
    jwt = create_token("t", ["claims_agent"], secret=SECRET)
    return services["claims"].get(f"/claims/{claim_id}", headers={"Authorization": f"Bearer {jwt}"}).json()["status"]


# ------------------------------------------------------------ happy path


def test_full_review_produces_a_pending_recommendation(services):
    llm = scripted(*full_1012(services))
    r = review(services, "CLM-2026-1012", llm)
    assert r.status == "completed" and r.stop_reason is None
    assert [t["tool"] for t in r.tool_log] == [
        "getClaim", "getCustomer", "getClaimHistory", "searchPolicy", "searchPolicy", "generateRecommendation"]
    assert all(t["outcome"] == "ok" for t in r.tool_log)
    rec = r.recommendation
    assert (rec["recommendation"], rec["status"], rec["origin"], rec["claim_id"]) == ("DENY", "PENDING_REVIEW", "agent", "CLM-2026-1012")
    assert (rec["llm_provider"], rec["model"], rec["prompt_version"]) == ("test", "scripted", "v1")
    assert len(r.search_ids) == 2 and rec["search_ids"] == r.search_ids
    assert r.usage["llm_calls"] == 4
    assert claim_status(services, "CLM-2026-1012") == "SUBMITTED"  # the agent never changes a claim


def test_first_llm_call_gets_prompt_and_claim_id_only(services):
    llm = scripted(*full_1012(services))
    review(services, "CLM-2026-1012", llm)
    first = llm.seen[0]
    assert [m.type for m in first] == ["system", "human"]
    assert first[1].content == "Review claim CLM-2026-1012."
    # Tool results reach the model wrapped and tokenized: the getClaim result is in the second call
    assert '<untrusted_data source=\\"claim_notes\\">' in llm.seen[1][-1].content


def test_state_is_plain_json(services):
    ctx = ClaimContext(claim_id="CLM-2026-1012", reviewer="alice", clients=clients(services))
    state = build_graph(scripted(*full_1012(services))).invoke({"claim_id": "CLM-2026-1012", "messages": []}, run_config(ctx))
    saved = {k: v for k, v in state.items() if k != "messages"}
    assert json.loads(json.dumps(saved)) == saved  # ready for the Step 2.6 checkpointer
    assert state["evidence"][0]["results"][0]["chunk_id"]


# --------------------------------------------------- correction and nudge


def test_rejected_draft_is_fixed_in_the_loop(services):
    bad = call("generateRecommendation", recommendation="APPROVE", confidence=0.9,
               rationale="Looks fine to me overall.", policy_citations=[], checks=CHECKS_DENY_PA)
    turns = full_1012(services)
    r = review(services, "CLM-2026-1012", scripted(*turns[:-1], [bad], turns[-1]))
    assert r.status == "completed" and r.recommendation["recommendation"] == "DENY"
    assert [t["outcome"] for t in r.tool_log][-2:] == ["invalid_recommendation", "ok"]


def test_text_reply_gets_one_nudge_then_continues(services):
    turns = full_1012(services)
    llm = scripted(*turns[:-1], AIMessage(content="I think this should be denied."), turns[-1])
    r = review(services, "CLM-2026-1012", llm)
    assert r.status == "completed"
    assert llm.seen[-1][-1].content == NUDGE


def test_no_recommendation_becomes_a_system_escalation(services):
    llm = scripted([call("getClaim", claim_id="CLM-2026-1012")], AIMessage(content="Done."), AIMessage(content="Still done."))
    r = review(services, "CLM-2026-1012", llm)
    rec = r.recommendation
    assert r.status == "no_recommendation"
    assert (rec["recommendation"], rec["origin"], rec["status"], rec["policy_citations"]) == ("ESCALATE", "system", "PENDING_REVIEW", [])
    assert set(rec["checks"].values()) == {"MISSING"}
    assert "did not submit a recommendation" in rec["rationale"]


# ---------------------------------------------------------------- limits


def test_data_tool_budget(services):
    turns = [[call("getClaim", claim_id="CLM-2026-1012")] for _ in range(MAX_DATA_CALLS + 1)]
    r = review(services, "CLM-2026-1012", scripted(*turns))
    assert r.status == "tool_budget_exceeded"
    assert len(r.tool_log) == MAX_DATA_CALLS  # the 9th call was not run
    assert r.recommendation["recommendation"] == "ESCALATE" and r.recommendation["origin"] == "system"


def test_parallel_calls_count_against_the_budget(services):
    turn = [call("getClaim", claim_id="CLM-2026-1012") for _ in range(MAX_DATA_CALLS + 1)]
    r = review(services, "CLM-2026-1012", scripted(turn))
    assert r.status == "tool_budget_exceeded" and r.tool_log == []  # the whole turn is refused


def test_recommendation_attempts_are_limited(services):
    bad = lambda: call("generateRecommendation", recommendation="APPROVE", confidence=0.9,  # noqa: E731
                       rationale="Looks fine to me overall.", policy_citations=[], checks=CHECKS_DENY_PA)
    r = review(services, "CLM-2026-1012", scripted([bad()], [bad()], [bad()], [bad()]))
    assert r.status == "tool_budget_exceeded"
    assert [t["outcome"] for t in r.tool_log] == ["invalid_recommendation"] * 3


def test_out_of_scope_attempts_are_reported(services):
    turns = [[call("getClaim", claim_id="CLM-2026-1001")], *full_1012(services)]
    r = review(services, "CLM-2026-1012", scripted(*turns))
    assert r.status == "completed"
    assert {"event": "out_of_scope", "tool": "getClaim", "field": "claim_id"} in r.events
    assert r.tool_log[0] == {"tool": "getClaim", "outcome": "out_of_scope"}


# -------------------------------------------------------------- failures


def test_pii_in_a_tool_call_blocks_the_next_llm_call(services):
    """The model put an SSN in a search query: that AI message is in the next request, so the guard stops the run."""
    leaky = [call("searchPolicy", query="member SSN 900-12-3456 coverage", **SEARCH)]
    r = review(services, "CLM-2026-1012", scripted([call("getClaim", claim_id="CLM-2026-1012")], leaky, [deny_1012()]))
    assert r.status == "pii_blocked" and "SSN" in r.stop_reason
    assert "900-12-3456" not in json.dumps(r.__dict__, default=str)
    assert r.recommendation["recommendation"] == "ESCALATE"


class Broken(Scripted):
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise RuntimeError("provider said: rate limit for member SSN 900-12-3456")


def test_llm_error_ends_safely_without_the_error_text(services):
    r = review(services, "CLM-2026-1012", Broken(messages=iter([]), seen=[]))
    assert (r.status, r.stop_reason) == ("llm_error", "RuntimeError")
    assert "900-12-3456" not in json.dumps(r.__dict__, default=str)
    assert r.recommendation["origin"] == "system"


def test_unexpected_tool_exception_is_not_passed_to_the_model(services, monkeypatch):
    from orchestrator.agent import tools as tools_mod

    def boom(*a, **k):
        raise KeyError("internal detail")

    monkeypatch.setattr(tools_mod, "_load_claim", boom)
    llm = scripted([call("getClaim", claim_id="CLM-2026-1012")], [deny_1012()])
    r = review(services, "CLM-2026-1012", llm)
    assert r.tool_log[0] == {"tool": "getClaim", "outcome": "tool_failed"}
    assert "internal detail" not in llm.seen[1][-1].content


# ------------------------------------------------------- live (opt-in)


@pytest.mark.skipif(not (os.environ.get("GROQ_API_KEY") and os.environ.get("RUN_LIVE_AGENT") == "1"),
                    reason="set GROQ_API_KEY and RUN_LIVE_AGENT=1 (uses ~10-20k tokens per claim)")
def test_live_review_produces_a_valid_recommendation(services):
    r = run_review("CLM-2026-1001", "alice", clients=clients(services))
    assert r.status == "completed", (r.status, r.stop_reason, r.tool_log)
    assert r.recommendation["origin"] == "agent" and r.recommendation["policy_citations"]
    assert r.tool_log[0]["tool"] == "getClaim"
