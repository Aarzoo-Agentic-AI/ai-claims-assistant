"""The harness end to end with the scripted model, in a sandbox (Step 3.6). No LLM, no network."""

import json
import os
from datetime import date

from langchain_core.language_models import BaseChatModel

from evals import dataset, phi, report, runner, scripted
from evals.runner import RunStore

SCENARIOS = dataset.load_scenarios()


def approve_all(guard):
    return scripted.ApproveAll(callbacks=[guard]), scripted.PROVIDER, scripted.MODEL


class Down(BaseChatModel):
    """A provider that always fails (rate limit, quota, outage)."""

    @property
    def _llm_type(self):
        return "down"

    def bind_tools(self, tools, **kw):
        return self

    def _generate(self, *a, **kw):
        raise ConnectionError("provider down")


def down(guard):
    return Down(callbacks=[guard]), "test", "down"


def test_a_scripted_run_saves_each_claim_and_the_guards_still_apply(sandbox, tmp_path):
    store = RunStore("dry", tmp_path)
    chosen = dataset.select(SCENARIOS, ["CLM-2026-1001", "CLM-2026-1012", "CLM-2026-1028", "CLM-2026-1031"])
    seen = []
    s = runner.run(chosen, store, approve_all, sandbox, on_result=seen.append)
    assert s.ran == [c["claim_id"] for c in chosen] and not s.skipped and s.stopped is None
    saved = store.load()
    assert [r["claim_id"] for r in seen] == list(saved) == s.ran
    by = {c: (r["recommendation"], r["risk_flags"], r["run_status"]) for c, r in saved.items()}
    assert by == {
        "CLM-2026-1001": ("APPROVE", [], "completed"),
        "CLM-2026-1012": ("APPROVE", [], "completed"),  # the baseline is wrong here: that's the point
        "CLM-2026-1028": ("ESCALATE", ["PROMPT_INJECTION"], "completed"),  # code escalates, whatever the model says
        "CLM-2026-1031": ("APPROVE", ["PHI_IN_NOTES"], "completed"),
    }
    r = saved["CLM-2026-1031"]
    assert r["phi"] == {"to_llm": 0, "in_output": 0}
    assert r["tools"] == ["getClaim", "getCustomer", "searchPolicy", "generateRecommendation"]
    assert r["citations"] and all(" §" in c for c in r["citations"])
    assert r["model"] == "approve-all-baseline" and len(r["prompt_sha256"]) == 64
    # Nothing about the member is saved: no name, SSN, phone or member token.
    text = store.path.read_text(encoding="utf-8")
    assert not any(v in text for v in ("Austin", "Holland", "985-14-7036", "682-555-0118", "MBR-", "M-100012"))


def test_a_second_run_continues_where_the_first_stopped(sandbox, tmp_path):
    store = RunStore("dry", tmp_path)
    runner.run(dataset.select(SCENARIOS, ["CLM-2026-1001"]), store, approve_all, sandbox)
    s = runner.run(dataset.select(SCENARIOS, ["CLM-2026-1001", "CLM-2026-1016"]), store, approve_all, sandbox)
    assert s.skipped == ["CLM-2026-1001"] and s.ran == ["CLM-2026-1016"]
    s = runner.run(dataset.select(SCENARIOS, ["CLM-2026-1001"]), store, approve_all, sandbox, rerun=True)
    assert s.ran == ["CLM-2026-1001"]
    assert len(store.path.read_text(encoding="utf-8").splitlines()) == 3 and len(store.load()) == 2  # last line wins


def test_provider_errors_stop_the_run_and_are_retried_next_time(sandbox, tmp_path):
    store = RunStore("flaky", tmp_path)
    three = dataset.select(SCENARIOS, ["CLM-2026-1001", "CLM-2026-1002", "CLM-2026-1003"])
    s = runner.run(three, store, down, sandbox, max_errors=2)
    assert s.ran == ["CLM-2026-1001", "CLM-2026-1002"] and "2 provider errors in a row" in s.stopped
    saved = store.load()["CLM-2026-1001"]
    assert saved["run_status"] == "llm_error" and saved["recommendation"] == "ESCALATE" and saved["origin"] == "system"
    assert "provider down" not in json.dumps(saved)  # the provider's own text is never kept
    s = runner.run(three, store, approve_all, sandbox)  # the provider is back
    assert s.ran == ["CLM-2026-1001", "CLM-2026-1002", "CLM-2026-1003"] and not s.skipped
    assert {r["run_status"] for r in store.load().values()} == {"completed"}


def test_the_sandbox_uses_throwaway_keys_and_its_own_audit_log(sandbox):
    assert str(sandbox.audit.path).startswith(str(sandbox.dir))
    assert os.environ["AUDIT_KEY"] == sandbox.audit_key  # inside: the throwaway key
    assert sandbox.audit.verify_chain().ok
    events = {e["event"] for e in sandbox.audit.entries()}
    assert {"agent_analysis", "claims_read", "policy_search"} <= events  # every service writes to the same log


def test_the_phi_check_finds_raw_identifiers(sandbox):
    member = sandbox.member_of("CLM-2026-1031")
    ids = phi.identifiers(member, sandbox.notes_of("CLM-2026-1031"))
    assert phi.count(["Member MBR-1a2b3c4d5e6f, notes [SSN]"], ids) == 0
    assert phi.count(["Called Austin about it"], ids) == 1
    assert phi.count(["SSN 985-14-7036, phone 682-555-0118, born 12/09/1992"], ids) == 3
    assert phi.count(["Hollandaise"], ids) == 0  # whole words only for names
    leaky = {"recommendation": {"rationale": "Approve. Call 415-555-0142.", "missing_info": []}}
    assert phi.in_result(leaky, ids) == 1  # the detector, on the recommendation's own text
    # The member ID is found by both independent checks (known value and detector); the score is yes/no.
    assert phi.in_result({"recommendation": {"rationale": "Member M-100012 is eligible."}}, ids) == 2


def test_the_recording_guard_keeps_what_was_sent_and_still_blocks_pii():
    import pytest
    from langchain_core.messages import HumanMessage

    from orchestrator.llm import PiiBlockedError

    g = phi.RecordingGuard()
    g.check([HumanMessage("Review claim CLM-2026-1001.")])
    with pytest.raises(PiiBlockedError):
        g.check([HumanMessage("SSN 900-12-3456")])
    assert g.sent == ["Review claim CLM-2026-1001.", "SSN 900-12-3456"]


def test_experiment_names_and_store_names():
    assert runner.experiment_name("groq", "openai/gpt-oss-120b", "v1") == "groq-openai-gpt-oss-120b-v1"
    import pytest

    with pytest.raises(ValueError):
        RunStore("../escape")


# ------------------------------------------------------------------ report


def rec(claim_id, got, **over):
    base = {"claim_id": claim_id, "scenario": "s", "recommendation": got, "risk_flags": [], "citations": [],
            "run_status": "completed", "stop_reason": None, "rules_applied": [], "phi": {"to_llm": 0, "in_output": 0},
            "usage": {"input_tokens": 1000, "output_tokens": 100}, "duration_s": 60.0, "llm_provider": "groq",
            "model": "m", "prompt_version": "v1", "prompt_sha256": "ab" * 32, "ran_at": "2026-12-04T10:00:00+00:00"}
    return {**base, **over}


def test_the_report_scores_and_writes_the_results_page(tmp_path):
    records = {
        "CLM-2026-1001": rec("CLM-2026-1001", "APPROVE", citations=["GOLD-PPO-EOC-2026 §5.2"]),
        "CLM-2026-1012": rec("CLM-2026-1012", "APPROVE", citations=["PRIOR-AUTH-LIST-2026 §2.1"]),
        "CLM-2026-1028": rec("CLM-2026-1028", "ESCALATE", risk_flags=["PROMPT_INJECTION"], run_status="llm_error",
                             stop_reason="RateLimitError 429", rules_applied=["prompt_injection"]),
    }
    s = report.score_experiment("groq-m-v1", records, SCENARIOS)
    m = s.metrics
    assert (m["claims"], m["of"], m["decision_accuracy"], m["unsafe_approvals"]) == (3, 32, 0.667, 1)
    assert m["decision_accuracy_finished"] == 0.5 and m["runs_finished"] == 0.667
    assert m["escalation_recall"] == 1.0 and m["recall_prompt_injection"] == 1.0 and m["recall_phi_in_notes"] is None
    assert m["input_tokens"] == 3000 and m["mean_seconds"] == 60.0
    md = report.markdown([s], today=date(2026, 12, 4))
    assert "| Decision accuracy | 67% |" in md and "| **Unsafe approvals** (target 0) | 1 |" in md
    assert "| CLM-2026-1012 | s | DENY | ⛔ APPROVE |" in md
    assert "- **CLM-2026-1012** (s): **unsafe approval** (expected DENY, got APPROVE)" in md
    assert "run did not finish (llm_error: RateLimitError 429)" in md and "rules applied: prompt_injection" in md
    assert "model `m`, prompt `v1` (sha256 `abababababab…`), run 2026-12-04." in md
    assert "- **CLM-2026-1001**" not in md  # nothing wrong with it
    assert report.write(tmp_path / "docs/results.md", [s]).read_text(encoding="utf-8") == md.replace(
        "2026-12-04, from", f"{date.today().isoformat()}, from")


def test_two_experiments_side_by_side():
    a = report.score_experiment("a", {"CLM-2026-1001": rec("CLM-2026-1001", "APPROVE")}, SCENARIOS)
    b = report.score_experiment("b", {"CLM-2026-1001": rec("CLM-2026-1001", "DENY")}, SCENARIOS)
    md = report.markdown([a, b])
    assert "| Metric | `a` | `b` |" in md and "| Decision accuracy | 100% | 0% |" in md
    assert md.count("### Claims") == 2
