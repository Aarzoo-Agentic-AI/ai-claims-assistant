"""Step 2.6: human in the loop. A scripted chat model and the real claims-api in-process.

Each test gets its own copy of the claims database, because decisions change it.
No network, no LLM.
"""

import itertools
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from pathlib import Path

from guardrails import AuditError, AuditLog, create_token
from orchestrator.agent import ServiceClients, ServiceSettings, graph as graph_mod, hitl
from orchestrator.agent.graph import build_graph, resume_review, start_review
from orchestrator.agent.tools import ClaimContext, run_config, search_policy

ROOT = Path(__file__).resolve().parents[2]
SECRET = "test-secret-" + "x" * 40  # same as conftest.py
SETTINGS = ServiceSettings(jwt_secret=SECRET, timeout_s=5.0)
_ids = itertools.count()

CHECKS_DENY_PA = {"eligibility": "PASS", "duplicate": "PASS", "prior_auth": "FAIL",
                  "network": "PASS", "timely_filing": "PASS", "benefit_limit": "NOT_APPLICABLE"}
CHECKS_MISSING = {k: "MISSING" for k in CHECKS_DENY_PA}
SEARCH = {"plan_id": "BRONZE-EPO-2026", "service_date": "2026-10-20"}


class Scripted(GenericFakeChatModel):
    seen: list = []

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def scripted(*turns):
    return Scripted(messages=iter([AIMessage(content="", tool_calls=t) for t in turns]), seen=[])


def call(name, **args):
    return {"name": name, "args": args, "id": f"call-{next(_ids)}", "type": "tool_call"}


def token(subject, *roles):
    return create_token(subject, list(roles), secret=SECRET)


BOB = token("bob", "adjuster")
SENIOR = token("sam", "senior_adjuster")
AGENT = token("claims-agent", "claims_agent")


@pytest.fixture
def svc(services, tmp_path):
    """The session's services, with claims-api on a private copy of the claims DB."""
    from claims_api.config import Settings
    from claims_api.main import create_app

    src = sqlite3.connect(services["audit"]["claims"].parent / "claims.db")
    dst = sqlite3.connect(tmp_path / "claims.db")
    src.backup(dst)
    src.close(), dst.close()
    audit = tmp_path / "audit.db"
    app = create_app(Settings(claims_db=str(tmp_path / "claims.db"), jwt_secret=SECRET, audit_log=str(audit)))
    with TestClient(app) as claims:
        yield {**services, "claims": claims, "claims_audit": audit}


def clients(svc):
    return ServiceClients(SETTINGS, http={s: svc[s] for s in ("claims", "customer", "policy")})


def claim(svc, claim_id):
    return svc["claims"].get(f"/claims/{claim_id}", headers={"Authorization": f"Bearer {SENIOR}"}).json()


def status_changes(svc):
    return AuditLog(svc["claims_audit"], service="test").entries(event="claim_status_change")


def deny_1012(svc):
    ctx = ClaimContext(claim_id="CLM-2026-1012", reviewer="alice", clients=clients(svc))
    search_policy.invoke({"query": "MRI prior authorization", **SEARCH}, config=run_config(ctx))
    top = ctx.searches[0]["results"][0]
    quote = " ".join(top["text"].split())[:80]
    return [
        [call("getClaim", claim_id="CLM-2026-1012")],
        [call("searchPolicy", query="MRI prior authorization", **SEARCH)],
        [call("generateRecommendation", recommendation="DENY", confidence=0.85,
              rationale="Shoulder MRI needs prior authorization and none is on file.",
              policy_citations=[{"chunk_id": top["chunk_id"], "quote": quote}], checks=CHECKS_DENY_PA)],
    ]


def escalate(claim_id):
    return [
        [call("getClaim", claim_id=claim_id)],
        [call("generateRecommendation", recommendation="ESCALATE", confidence=0.5,
              rationale="Not enough information to decide this claim safely.", checks=CHECKS_MISSING)],
    ]


def orch_audit(svc):
    """The orchestrator's log on the same file as this test's claims-api: one chain."""
    return AuditLog(svc["claims_audit"], service="orchestrator")


def start(svc, claim_id="CLM-2026-1012", turns=None, saver=None, audit=None):
    saver = saver or InMemorySaver()
    turns = turns or (deny_1012(svc) if claim_id == "CLM-2026-1012" else escalate(claim_id))
    r = start_review(claim_id, "alice", checkpointer=saver, llm=scripted(*turns), clients=clients(svc),
                     llm_provider="test", model="scripted", audit=audit or orch_audit(svc), reviewer_role="adjuster")
    return r, saver


def resume(svc, r, saver, decision, tok=BOB):
    return resume_review(r.thread_id, decision, tok, checkpointer=saver, clients=clients(svc), audit=orch_audit(svc))


# ------------------------------------------------------------ the pause


def test_run_pauses_and_nothing_changes_without_a_decision(svc):
    r, saver = start(svc)
    assert r.status == "completed" and r.awaiting_decision and r.thread_id
    assert r.recommendation["recommendation"] == "DENY"
    assert claim(svc, "CLM-2026-1012")["status"] == "SUBMITTED"
    assert status_changes(svc) == []  # claims-api was never asked
    snap = build_graph(None, saver).get_state({"configurable": {"thread_id": r.thread_id}})
    assert snap.next == ("human_review",)
    shown = snap.tasks[0].interrupts[0].value
    assert shown["claim_id"] == "CLM-2026-1012" and shown["actions"] == ["APPROVE", "DENY", "PEND"]
    assert shown["recommendation"]["recommendation_id"] == r.recommendation["recommendation_id"]
    assert shown["decider_roles"] == ["adjuster", "senior_adjuster"] and shown["high_dollar"] is False
    assert "messages" not in shown


def test_each_run_has_its_own_thread(svc):
    saver = InMemorySaver()
    a, _ = start(svc, saver=saver)
    b, _ = start(svc, saver=saver)
    assert a.thread_id != b.thread_id


# ------------------------------------------------------------ Done when


def test_resume_updates_the_claim_with_the_reviewers_identity(svc):
    r, saver = start(svc)
    d = resume(svc, r, saver, {"action": "DENY", "reason": "No prior authorization on file.", "reviewer": "bob"})
    assert d.decided and not d.awaiting_decision and d.refusal is None
    rec = d.decision
    assert (rec["status"], rec["from_status"], rec["decided_by"], rec["roles"]) == ("DENIED", "SUBMITTED", "bob", ["adjuster"])
    assert rec["recommendation_id"] == r.recommendation["recommendation_id"]
    assert rec["agent_recommendation"] == "DENY" and rec["agrees_with_agent"] is True
    assert rec["outcome"] == "changed"
    c = claim(svc, "CLM-2026-1012")
    assert c["status"] == "DENIED"
    h = c["status_history"][-1]
    assert (h["decided_by"], h["recommendation_id"], h["reason"]) == ("bob", rec["recommendation_id"], "No prior authorization on file.")
    assert len(status_changes(svc)) == 1


def test_a_human_override_is_recorded(svc):
    r, saver = start(svc)
    d = resume(svc, r, saver, {"action": "APPROVE", "reason": "Retro authorization approved by phone."})
    assert d.decided and d.decision["agrees_with_agent"] is False and d.decision["agent_recommendation"] == "DENY"
    assert claim(svc, "CLM-2026-1012")["status"] == "APPROVED"


def test_pend_maps_to_pended_and_escalate_has_no_agreement(svc):
    r, saver = start(svc, "CLM-2026-1001")
    assert r.recommendation["recommendation"] == "ESCALATE"
    d = resume(svc, r, saver, {"action": "PEND", "reason": "Requesting records from the provider."})
    assert d.decision["status"] == "PENDED" and d.decision["agrees_with_agent"] is None
    assert claim(svc, "CLM-2026-1001")["status"] == "PENDED"


# ------------------------------------------------------------ refusals pause again


def test_the_agents_own_token_is_refused_and_the_run_waits(svc):
    r, saver = start(svc)
    d = resume(svc, r, saver, {"action": "DENY", "reason": "No PA on file."}, tok=AGENT)
    assert not d.decided and d.awaiting_decision
    assert d.refusal["outcome"] == "forbidden" and "human reviewer" in d.refusal["detail"]
    assert claim(svc, "CLM-2026-1012")["status"] == "SUBMITTED"
    d2 = resume(svc, r, saver, {"action": "DENY", "reason": "No PA on file."})
    assert d2.decided and d2.decision["decided_by"] == "bob"
    attempts = build_graph(None, saver).get_state({"configurable": {"thread_id": r.thread_id}}).values["decision_attempts"]
    assert [a["outcome"] for a in attempts] == ["forbidden", "changed"]


def test_high_dollar_needs_a_senior_adjuster(svc):
    r, saver = start(svc, "CLM-2026-1029")
    assert r.claim_facts["high_dollar"] is True
    snap = build_graph(None, saver).get_state({"configurable": {"thread_id": r.thread_id}})
    assert snap.tasks[0].interrupts[0].value["decider_roles"] == ["senior_adjuster"]
    d = resume(svc, r, saver, {"action": "APPROVE", "reason": "Reviewed, covered."})
    assert not d.decided and d.refusal["outcome"] == "forbidden" and "senior adjuster" in d.refusal["detail"]
    assert claim(svc, "CLM-2026-1029")["status"] == "SUBMITTED"
    # the refusal is shown at the next pause
    snap = build_graph(None, saver).get_state({"configurable": {"thread_id": r.thread_id}})
    assert snap.tasks[0].interrupts[0].value["last_refusal"]["outcome"] == "forbidden"
    d = resume(svc, r, saver, {"action": "APPROVE", "reason": "Reviewed, covered."}, tok=SENIOR)
    assert d.decided and d.decision["decided_by"] == "sam"
    assert claim(svc, "CLM-2026-1029")["status"] == "APPROVED"


@pytest.mark.parametrize("payload, field", [
    ({"action": "ESCALATE", "reason": "Not sure about this one."}, "action"),
    ({"action": "approve", "reason": "Looks fine."}, "action"),
    ({"action": "APPROVE", "reason": "  "}, "reason"),
    ({"action": "APPROVE"}, "reason"),
    ({"action": "APPROVE", "reason": "x" * 1001}, "reason"),
    ({"action": "APPROVE", "reason": "Looks fine.", "status": "APPROVED"}, "status"),
    ("APPROVE", "payload"),
])
def test_an_invalid_decision_is_refused_and_the_run_waits(svc, payload, field):
    r, saver = start(svc)
    d = resume(svc, r, saver, payload)
    assert not d.decided and d.awaiting_decision
    assert d.refusal["outcome"] == "invalid_decision" and field in d.refusal["detail"]
    assert claim(svc, "CLM-2026-1012")["status"] == "SUBMITTED" and status_changes(svc) == []


def test_the_reviewer_must_be_the_token_subject(svc):
    r, saver = start(svc)
    d = resume(svc, r, saver, {"action": "DENY", "reason": "No PA on file.", "reviewer": "carol"})
    assert d.refusal["outcome"] == "reviewer_mismatch" and d.awaiting_decision
    assert claim(svc, "CLM-2026-1012")["status"] == "SUBMITTED" and status_changes(svc) == []


def test_an_invalid_token_does_not_resume(svc):
    r, saver = start(svc)
    forged = create_token("bob", ["senior_adjuster"], secret="another-secret-" + "y" * 40)
    d = resume(svc, r, saver, {"action": "DENY", "reason": "No PA on file."}, tok=forged)
    assert d.refusal["outcome"] == "unauthorized" and d.awaiting_decision
    values = build_graph(None, saver).get_state({"configurable": {"thread_id": r.thread_id}}).values
    assert not values.get("decision_attempts")  # the graph was never resumed


def test_resuming_the_graph_directly_without_a_token_changes_nothing(svc):
    r, saver = start(svc)
    g = build_graph(None, saver)
    g.invoke(Command(resume={"action": "DENY", "reason": "No PA on file."}), {"configurable": {"thread_id": r.thread_id}})
    values = g.get_state({"configurable": {"thread_id": r.thread_id}}).values
    assert values["refusal"]["outcome"] == "reviewer_token_required" and values.get("decision") is None
    assert claim(svc, "CLM-2026-1012")["status"] == "SUBMITTED"


# ------------------------------------------------------------ repeats


def test_a_decided_review_cannot_be_resumed_again(svc):
    r, saver = start(svc)
    assert resume(svc, r, saver, {"action": "DENY", "reason": "No PA on file."}).decided
    again = resume(svc, r, saver, {"action": "APPROVE", "reason": "Changed my mind."}, tok=SENIOR)
    assert not again.decided and again.refusal["outcome"] == "not_awaiting_decision"
    assert claim(svc, "CLM-2026-1012")["status"] == "DENIED" and len(status_changes(svc)) == 1


def test_unknown_thread(svc):
    d = resume_review("no-such-thread", {"action": "DENY", "reason": "x" * 5}, BOB,
                      checkpointer=InMemorySaver(), clients=clients(svc))
    assert d.refusal["outcome"] == "unknown_thread" and not d.awaiting_decision


def test_a_repeat_after_a_lost_answer_counts_as_done(svc):
    """The PATCH went through but the answer was lost (crash before the checkpoint was saved)."""
    r, saver = start(svc)
    rec_id = r.recommendation["recommendation_id"]
    ok = svc["claims"].patch("/claims/CLM-2026-1012/status", headers={"Authorization": f"Bearer {BOB}"},
                             json={"decision": "DENIED", "reason": "No PA on file.", "recommendation_id": rec_id})
    assert ok.status_code == 200
    d = resume(svc, r, saver, {"action": "DENY", "reason": "No PA on file."})
    assert d.decided and d.decision["outcome"] == "already_recorded" and d.decision["from_status"] == "SUBMITTED"


def test_someone_elses_earlier_decision_is_a_conflict(svc):
    r, saver = start(svc)
    svc["claims"].patch("/claims/CLM-2026-1012/status", headers={"Authorization": f"Bearer {SENIOR}"},
                        json={"decision": "APPROVED", "reason": "Decided elsewhere."})
    d = resume(svc, r, saver, {"action": "DENY", "reason": "No PA on file."})
    assert not d.decided and d.refusal["outcome"] == "conflict" and "APPROVED" in d.refusal["detail"]


# ------------------------------------------------------------ the checkpoint file


def test_survives_a_restart(svc, tmp_path):
    db = tmp_path / "checkpoints.db"
    saver = hitl.open_checkpointer(db)
    r, _ = start(svc, saver=saver)
    saver.conn.close()
    fresh = hitl.open_checkpointer(db)  # a new process: nothing in memory
    try:
        d = resume(svc, r, fresh, {"action": "DENY", "reason": "No PA on file."})
    finally:
        fresh.conn.close()
    assert d.decided and claim(svc, "CLM-2026-1012")["status"] == "DENIED"


def test_no_token_and_no_raw_pii_in_the_checkpoint_file(svc, tmp_path):
    db = tmp_path / "checkpoints.db"
    saver = hitl.open_checkpointer(db)
    r, _ = start(svc, saver=saver)
    reason = "Called the member at 555-867-5309 and confirmed SSN 123-45-6789; no PA on file."
    d = resume(svc, r, saver, {"action": "DENY", "reason": reason})
    saver.conn.close()
    assert d.decided
    assert "555-867-5309" not in d.decision["reason"] and "123-45-6789" not in d.decision["reason"]
    assert d.decision["reason_pii_redacted"]
    raw = db.read_bytes()
    for secret in (BOB, BOB.split(".")[2], "555-867-5309", "123-45-6789", "5558675309"):
        assert secret.encode() not in raw, secret
    assert b"no PA on file" in raw  # the (redacted) decision itself is there
    stored = claim(svc, "CLM-2026-1012")["status_history"][-1]["reason"]
    assert "555-867-5309" not in stored and "123-45-6789" not in stored


def test_run_level_step_limit_still_pauses_for_a_human(svc, monkeypatch):
    monkeypatch.setattr(graph_mod, "RECURSION_LIMIT", 3)
    looping = [[call("getClaim", claim_id="CLM-2026-1012")]] * 10
    r, saver = start(svc, turns=looping)
    assert r.status == "step_limit" and r.recommendation["origin"] == "system"
    assert r.awaiting_decision
    d = resume(svc, r, saver, {"action": "PEND", "reason": "Agent did not finish; requesting records."})
    assert d.decided and claim(svc, "CLM-2026-1012")["status"] == "PENDED"


# ------------------------------------------------------------ Step 2.7: the audit trail


def timeline(svc, claim_id):
    return [(e["service"], e["event"], e.get("outcome")) for e in orch_audit(svc).entries(claim_id=claim_id)]


def test_one_analysis_and_one_decision_are_audited_in_one_chain(svc):
    """Step 2.7 Done-when: rows for the analysis and the decision; editing one breaks verify_chain()."""
    r, saver = start(svc)
    resume(svc, r, saver, {"action": "DENY", "reason": "No PA on file."})
    t = timeline(svc, "CLM-2026-1012")
    assert ("orchestrator", "agent_analysis", None) in t
    assert t[-2:] == [("claims-api", "claim_status_change", "changed"), ("orchestrator", "human_decision", "changed")]
    assert t.index(("orchestrator", "agent_analysis", None)) < len(t) - 2  # analysis first
    log = orch_audit(svc)
    report = log.verify_chain()
    assert report.ok and report.rows == len(log.rows())

    seq = log.entries(event="human_decision")[-1]["seq"]
    c = sqlite3.connect(svc["claims_audit"], isolation_level=None)  # someone with the file
    c.execute("DROP TRIGGER audit_events_no_update")
    c.execute("UPDATE audit_events SET decision = 'APPROVE' WHERE seq = ?", (seq,))
    c.close()
    broken = log.verify_chain()
    assert not broken.ok and broken.first_bad_seq == seq


def test_the_analysis_row(svc):
    r, _ = start(svc)
    a = orch_audit(svc).entries(event="agent_analysis")[-1]
    assert (a["actor"], a["roles"], a["claim_id"], a["model"], a["prompt_version"]) == (
        "alice", ["adjuster"], "CLM-2026-1012", "scripted", "v1")
    assert a["tools_called"] == ["getClaim", "searchPolicy", "generateRecommendation"]
    assert "claim.icd10_codes" in a["phi_fields_accessed"]
    assert not any(f.startswith("member.") for f in a["phi_fields_accessed"])  # getCustomer was not called
    assert (a["recommendation"], a["recommendation_id"], a["origin"], a["run_status"]) == (
        "DENY", r.recommendation["recommendation_id"], "agent", "completed")
    assert a["agent"] == "claims-agent" and a["citations"] and "langsmith_run_id" not in a  # tracing off


def test_the_langsmith_run_id_is_recorded_when_traced(svc, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    @contextmanager
    def fake_traced(run_name=None, **kw):
        yield SimpleNamespace(active=True)

    monkeypatch.setattr(graph_mod, "traced", fake_traced)
    start(svc)
    run_id = orch_audit(svc).entries(event="agent_analysis")[-1]["langsmith_run_id"]
    assert len(run_id) == 36 and run_id.count("-") == 4


def test_refused_and_unauthorized_attempts_are_audited(svc):
    r, saver = start(svc)
    resume(svc, r, saver, {"action": "DENY", "reason": "No PA on file."}, tok=AGENT)
    resume(svc, r, saver, {"action": "DENY", "reason": "No PA on file."}, tok="not-a-token")
    resume(svc, r, saver, {"action": "ESCALATE", "reason": "Not sure."})
    rows = orch_audit(svc).entries(event="human_decision")
    assert [(e["outcome"], e["actor"], e.get("decision")) for e in rows] == [
        ("forbidden", "claims-agent", "DENY"), ("unauthorized", None, "DENY"), ("invalid_decision", "bob", None)]
    assert orch_audit(svc).entries(event="claim_status_change")[-1]["outcome"] == "denied_role"  # claims-api's own row
    assert all("not-a-token" not in json.dumps(e) for e in orch_audit(svc).entries())


def test_no_decision_is_offered_if_the_analysis_cannot_be_audited(svc):
    class Broken(AuditLog):
        def record(self, event, **fields):
            if event == "agent_analysis":
                raise AuditError("audit write failed: OperationalError")
            return super().record(event, **fields)

    saver = InMemorySaver()
    with pytest.raises(AuditError):
        start(svc, saver=saver, audit=Broken(svc["claims_audit"], service="orchestrator"))
    threads = {c.config["configurable"]["thread_id"] for c in saver.list(None)}
    assert len(threads) == 1
    (tid,) = threads
    assert build_graph(None, saver).get_state({"configurable": {"thread_id": tid}}).next != ("human_review",)
    d = resume_review(tid, {"action": "DENY", "reason": "No PA on file."}, BOB, checkpointer=saver,
                      clients=clients(svc), audit=orch_audit(svc))
    assert d.refusal["outcome"] == "not_awaiting_decision"
    assert claim(svc, "CLM-2026-1012")["status"] == "SUBMITTED"


def test_no_pii_in_any_audit_row_for_the_phi_claim(svc):
    """1031 has PII in its notes; the reviewer's reason has PII too. None of it reaches the audit log."""
    from sanitization import EntityType, PiiDetector, Sanitizer

    members = json.loads((ROOT / "data/seed/members.json").read_text(encoding="utf-8"))
    det = PiiDetector()
    det.add_known_values(EntityType.PERSON_NAME, [m["first_name"] for m in members] + [m["last_name"] for m in members])
    det.add_known_values(EntityType.SSN, [m["ssn"] for m in members])
    det.add_known_values(EntityType.DOB, [m["dob"] for m in members])
    det.add_known_values(EntityType.PHONE, [m["phone"] for m in members])
    r, saver = start(svc, "CLM-2026-1031")
    d = resume(svc, r, saver, {"action": "PEND", "reason": "Called 555-867-5309 to confirm SSN 123-45-6789; need records."})
    assert d.decided
    rows = [{k: v for k, v in e.items() if k not in ("hash", "ts")} for e in orch_audit(svc).entries()]
    _, findings = Sanitizer(det).sanitize_obj(rows)
    assert findings == []
    raw = svc["claims_audit"].read_bytes()
    assert b"555-867-5309" not in raw and b"123-45-6789" not in raw and b"to confirm SSN" not in raw
    decision = orch_audit(svc).entries(event="human_decision")[-1]
    assert decision["reason_pii_redacted"] == "PHONE=1,SSN=1"  # counts, never values
