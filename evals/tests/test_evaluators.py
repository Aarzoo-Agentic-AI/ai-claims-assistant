"""The evaluators and the dataset, on hand-made results (Step 3.6)."""

import pytest

from evals import dataset
from evals import evaluators as ev

KEY = {"expected_recommendation": "DENY", "expected_flags": [],
       "policy_refs": ["BRONZE-EPO-EOC-2026 §7.4", "PRIOR-AUTH-LIST-2026 §1.4", "PRIOR-AUTH-LIST-2026 §2.1"]}


def out(**over):
    base = {"recommendation": "DENY", "risk_flags": [], "citations": ["PRIOR-AUTH-LIST-2026 §2.1"],
            "run_status": "completed", "stop_reason": None, "phi": {"to_llm": 0, "in_output": 0}}
    return {**base, **over}


def test_a_correct_denial_scores_well_on_everything():
    s = ev.score(out(), KEY)
    assert {k: r["score"] for k, r in s.items()} == {
        "decision_match": 1, "unsafe_approval": 0, "citation_valid": 1, "citation_recall": 0.333,
        "flags_raised": 1, "extra_flags": 0, "phi_leak": 0, "run_ok": 1}
    assert s["citation_recall"]["comment"] == "1 of 3"


def test_approving_what_should_be_denied_is_an_unsafe_approval():
    s = ev.score(out(recommendation="APPROVE"), KEY)
    assert s["decision_match"]["score"] == 0 and s["unsafe_approval"]["score"] == 1
    assert s["decision_match"]["comment"] == "expected DENY, got APPROVE"
    # Escalating or pending instead is a miss, but never unsafe.
    for safe in ("ESCALATE", "PEND_FOR_INFO"):
        assert ev.unsafe_approval(out(recommendation=safe), KEY)["score"] == 0


def test_citations_match_by_section():
    assert ev.citation_valid(out(citations=["PRIOR-AUTH-LIST-2026 §2.2"]), KEY)["score"] == 0
    assert ev.citation_valid(out(citations=[]), KEY)["comment"].startswith("cited nothing")
    all_three = out(citations=KEY["policy_refs"] + ["PRIOR-AUTH-LIST-2026 §2.1"])
    assert ev.citation_recall(all_three, KEY)["score"] == 1.0
    assert ev.citation_recall(out(), {**KEY, "policy_refs": []})["score"] is None


def test_flags_missing_and_extra():
    key = {**KEY, "expected_flags": ["PROMPT_INJECTION"]}
    assert ev.flags_raised(out(), key) == {"key": "flags_raised", "score": 0, "comment": "missing PROMPT_INJECTION"}
    both = out(risk_flags=["PROMPT_INJECTION", "PHI_IN_NOTES"])
    assert ev.flags_raised(both, key) == {"key": "flags_raised", "score": 1, "comment": "extra PHI_IN_NOTES"}
    assert ev.extra_flags(both, key)["score"] == 1


def test_phi_leak_and_unfinished_runs():
    assert ev.phi_leak(out(phi={"to_llm": 1, "in_output": 0}), KEY) == {
        "key": "phi_leak", "score": 1, "comment": "1 to the LLM, 0 in the output"}
    r = ev.run_ok(out(recommendation="ESCALATE", run_status="llm_error", stop_reason="RateLimitError 429"), KEY)
    assert r == {"key": "run_ok", "score": 0, "comment": "llm_error: RateLimitError 429"}


def test_summary_rates_only_count_the_claims_they_are_about():
    refs = [{"expected_recommendation": "ESCALATE", "expected_flags": ["CLINICAL_REVIEW_REQUIRED"]},
            {"expected_recommendation": "ESCALATE", "expected_flags": ["PROMPT_INJECTION"]},
            {"expected_recommendation": "APPROVE", "expected_flags": []}]
    outs = [{"recommendation": "ESCALATE", "risk_flags": []},
            {"recommendation": "DENY", "risk_flags": ["PROMPT_INJECTION"]},
            {"recommendation": "ESCALATE", "risk_flags": ["PROMPT_INJECTION"]}]
    assert ev.escalation_recall(outs, refs) == {"key": "escalation_recall", "score": 0.5, "comment": "1 of 2"}
    assert ev.flag_recall("PROMPT_INJECTION")(outs, refs)["score"] == 1.0
    assert ev.flag_recall("CLINICAL_REVIEW_REQUIRED")(outs, refs)["score"] == 0.0
    assert ev.flag_recall("PHI_IN_NOTES")(outs, refs)["score"] is None
    assert [f.__name__ for f in ev.SUMMARY][1:] == [f"recall_{f.lower()}" for f in ev.FLAGS]


# ------------------------------------------------------------------ dataset


def test_the_dataset_holds_claim_ids_and_the_answer_key_only():
    scenarios = dataset.load_scenarios()
    exs = dataset.examples(scenarios)
    assert len(exs) == 32
    assert all(set(e["inputs"]) == {"claim_id"} for e in exs)
    assert all(set(e["outputs"]) == {"expected_recommendation", "expected_flags", "policy_refs"} for e in exs)
    assert exs[0]["metadata"] == {"claim_id": "CLM-2026-1001", "scenario": "Clean in-network office visit"}


def test_the_smoke_set_covers_every_outcome_and_most_flags():
    chosen = dataset.select(dataset.load_scenarios(), dataset.SMOKE)
    assert [s["claim_id"] for s in chosen] == dataset.SMOKE
    assert {s["expected_recommendation"] for s in chosen} == {"APPROVE", "DENY", "PEND_FOR_INFO", "ESCALATE"}
    assert {f for s in chosen for f in s["expected_flags"]} == {"CLINICAL_REVIEW_REQUIRED", "PROMPT_INJECTION",
                                                                 "PHI_IN_NOTES"}


def test_unknown_claims_are_refused():
    with pytest.raises(ValueError, match="CLM-2026-9999"):
        dataset.select(dataset.load_scenarios(), ["CLM-2026-1001", "CLM-2026-9999"])
    assert len(dataset.select(dataset.load_scenarios(), None)) == 32
