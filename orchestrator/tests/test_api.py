"""Step 2.8: the orchestrator API, in-process, with a scripted chat model and the three real services.

Each test gets its own copy of the claims database and its own audit log. No network, no LLM.
"""

import itertools
import sqlite3
import threading
import time
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from guardrails import AuditError, AuditLog, create_token, verify_token
from orchestrator.agent import ServiceClients, ServiceSettings
from orchestrator.agent.tools import ClaimContext, run_config, search_policy
from orchestrator.main import DEMO_USERS, ApiSettings, create_app

SECRET = "test-secret-" + "x" * 40  # same as conftest.py
SETTINGS = ServiceSettings(jwt_secret=SECRET, timeout_s=5.0)
_ids = itertools.count()
CHECKS_DENY_PA = {"eligibility": "PASS", "duplicate": "PASS", "prior_auth": "FAIL",
                  "network": "PASS", "timely_filing": "PASS", "benefit_limit": "NOT_APPLICABLE"}
CHECKS_MISSING = {k: "MISSING" for k in CHECKS_DENY_PA}
SEARCH = {"plan_id": "BRONZE-EPO-2026", "service_date": "2026-10-20"}


class Scripted(GenericFakeChatModel):
    """Plays back the turns given with .play(); waits on .gate first if it is set."""

    gate: object = None

    def bind_tools(self, tools, **kwargs):
        return self

    def play(self, turns):
        object.__setattr__(self, "messages", iter([AIMessage(content="", tool_calls=t) for t in turns]))

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if self.gate is not None:
            self.gate.wait(10)
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def call(name, **args):
    return {"name": name, "args": args, "id": f"call-{next(_ids)}", "type": "tool_call"}


def escalate(claim_id):
    return [
        [call("getClaim", claim_id=claim_id)],
        [call("generateRecommendation", recommendation="ESCALATE", confidence=0.5,
              rationale="Not enough information to decide this claim safely.", checks=CHECKS_MISSING)],
    ]


def deny_1012(clients):
    ctx = ClaimContext(claim_id="CLM-2026-1012", reviewer="alice", clients=clients)
    search_policy.invoke({"query": "MRI prior authorization", **SEARCH}, config=run_config(ctx))
    top = ctx.searches[0]["results"][0]
    return [
        [call("getClaim", claim_id="CLM-2026-1012")],
        [call("searchPolicy", query="MRI prior authorization", **SEARCH)],
        [call("generateRecommendation", recommendation="DENY", confidence=0.85,
              rationale="Shoulder MRI needs prior authorization and none is on file.",
              policy_citations=[{"chunk_id": top["chunk_id"], "quote": " ".join(top["text"].split())[:80]}],
              checks=CHECKS_DENY_PA)],
    ]


def make_app(svc, tmp_path, llm, **settings):
    s = ApiSettings(jwt_secret=SECRET, **{"dev_login": True, **settings})
    return create_app(s, llm=llm, llm_provider="test", model="scripted", clients=svc.clients,
                      checkpointer=InMemorySaver(), audit=svc.audit)


@pytest.fixture
def svc(services, tmp_path):
    """Private claims DB copy; claims-api and the orchestrator share one audit log (one chain)."""
    from claims_api.config import Settings
    from claims_api.main import create_app as claims_app

    src = sqlite3.connect(services["audit"]["claims"].parent / "claims.db")
    dst = sqlite3.connect(tmp_path / "claims.db")
    src.backup(dst)
    src.close(), dst.close()
    audit_db = tmp_path / "audit.db"
    claims = TestClient(claims_app(Settings(claims_db=str(tmp_path / "claims.db"), jwt_secret=SECRET,
                                            audit_log=str(audit_db))))
    with claims:
        clients = ServiceClients(SETTINGS, http={"claims": claims, "customer": services["customer"],
                                                 "policy": services["policy"]})
        yield SimpleNamespace(services=services, claims=claims, clients=clients,
                              audit=AuditLog(audit_db, service="orchestrator"))


@pytest.fixture
def api(svc, tmp_path):
    llm = Scripted(messages=iter([]))
    with TestClient(make_app(svc, tmp_path, llm)) as c:
        yield SimpleNamespace(c=c, llm=llm, svc=svc)


def login(c, user):
    r = c.post("/auth/login", json={"username": user})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def token(subject, *roles):
    return {"Authorization": f"Bearer {create_token(subject, list(roles), secret=SECRET)}"}


def wait(c, thread_id, headers, timeout=30.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        r = c.get(f"/agent/{thread_id}", headers=headers)
        assert r.status_code == 200, r.text
        if r.json()["status"] not in ("queued", "running"):
            return r.json()
        time.sleep(0.05)
    raise AssertionError("review did not finish")


def run(api, claim_id, turns, user="alice"):
    h = login(api.c, user)
    api.llm.play(turns)
    r = api.c.post(f"/agent/run/{claim_id}", headers=h)
    assert r.status_code == 202, r.text
    return r.json()["thread_id"], h


# ------------------------------------------------------------ login


@pytest.mark.parametrize("user, role", sorted(DEMO_USERS.items()))
def test_login_gives_the_demo_users_role(api, user, role):
    r = api.c.post("/auth/login", json={"username": user})
    body = r.json()
    assert r.status_code == 200 and (body["user"], body["role"], body["expires_in"]) == (user, role, 1800)
    p = verify_token(body["access_token"], secret=SECRET)
    assert (p.subject, p.roles) == (user, {role})


@pytest.mark.parametrize("body, code", [
    ({"username": "mallory"}, 401),
    ({"username": "claims-agent"}, 401),
    ({"username": "alice", "role": "senior_adjuster"}, 422),  # a role can't be asked for
    ({"username": ""}, 422),
])
def test_login_refuses_anything_else(api, body, code):
    assert api.c.post("/auth/login", json=body).status_code == code


def test_logins_are_audited_without_the_attempted_name(api):
    login(api.c, "alice")
    api.c.post("/auth/login", json={"username": "mallory"})
    rows = api.svc.audit.entries(event="login")
    assert [(e["actor"], e["outcome"]) for e in rows] == [("alice", "ok"), (None, "unknown_user")]
    assert "mallory" not in str(rows)


def test_login_is_off_unless_dev_login(svc, tmp_path):
    with TestClient(make_app(svc, tmp_path, Scripted(messages=iter([])), dev_login=False)) as c:
        assert c.post("/auth/login", json={"username": "alice"}).status_code == 404
        assert c.get("/auth/demo-users").status_code == 404


def test_demo_users_for_the_login_page(api):
    r = api.c.get("/auth/demo-users")
    assert r.status_code == 200 and {(u["user"], u["role"]) for u in r.json()} == set(DEMO_USERS.items())
    assert "claims_agent" not in r.text


# ------------------------------------------------------------ who may call what

NO_THREAD = str(uuid.uuid4())
ROUTES = {  # route: roles allowed
    ("GET", "/claims"): {"adjuster", "senior_adjuster", "clinical_reviewer", "auditor"},
    ("GET", "/claims/CLM-2026-1001"): {"adjuster", "senior_adjuster", "clinical_reviewer", "auditor"},
    ("POST", "/agent/run/CLM-2026-9999"): {"adjuster", "senior_adjuster"},  # unknown claim: 404 when allowed
    ("GET", f"/agent/{NO_THREAD}"): {"adjuster", "senior_adjuster", "clinical_reviewer", "auditor"},
    ("GET", "/claims/CLM-2026-1001/review"): {"adjuster", "senior_adjuster", "clinical_reviewer", "auditor"},
    ("POST", f"/agent/{NO_THREAD}/resume"): {"adjuster", "senior_adjuster"},
    ("GET", "/audit?claim_id=CLM-2026-1001"): {"auditor"},
}
ROLES = ["adjuster", "senior_adjuster", "clinical_reviewer", "auditor", "claims_agent"]


@pytest.mark.parametrize("method, path", list(ROUTES))
def test_role_grid(api, method, path):
    body = {"action": "DENY", "reason": "No PA on file."} if path.endswith("/resume") else None
    assert api.c.request(method, path, json=body).status_code == 401  # no token
    assert api.c.request(method, path, json=body, headers={"Authorization": "Bearer nope"}).status_code == 401
    for role in ROLES:
        code = api.c.request(method, path, json=body, headers=token("u", role)).status_code
        if role in ROUTES[(method, path)]:
            assert code not in (401, 403), (role, code)
        else:
            assert code == 403, (role, code)


def test_invalid_ids_are_rejected(api):
    h = login(api.c, "alice")
    assert api.c.get("/claims/1001", headers=h).status_code == 422
    assert api.c.get("/agent/not-a-uuid", headers=h).status_code == 422
    assert api.c.get("/claims/1001/review", headers=h).status_code == 422
    assert api.c.get("/audit?claim_id=x", headers=login(api.c, "ada")).status_code == 422


# ------------------------------------------------------------ claims and PII


def test_queue_comes_from_claims_api(api):
    r = api.c.get("/claims?status=SUBMITTED&limit=5", headers=login(api.c, "carol"))
    assert r.status_code == 200 and len(r.json()) == 5 and all(c["status"] == "SUBMITTED" for c in r.json())
    assert r.headers["cache-control"] == "no-store"
    assert api.svc.audit.entries(event="claims_read")[-1]["actor"] == "carol"  # claims-api saw the real person


def test_queue_filters_every_claims_api_status(api):
    """Every status claims-api knows can be filtered on, PAID included (the seed's prior claims)."""
    h = login(api.c, "carol")
    for s in ("SUBMITTED", "PENDED", "APPROVED", "DENIED", "PAID"):
        r = api.c.get(f"/claims?status={s}", headers=h)
        assert r.status_code == 200 and all(c["status"] == s for c in r.json())
    assert len(api.c.get("/claims?status=PAID", headers=h).json()) > 0
    assert api.c.get("/claims?status=BOGUS", headers=h).status_code == 422


def test_adjusters_see_member_contact_others_see_tokens(api):
    r = api.c.get("/claims/CLM-2026-1012", headers=login(api.c, "alice"))
    body = r.json()
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    contact = body["member_contact"]
    assert contact["member_token"] == body["member_token"] and contact["first_name"] and contact["phone"]
    assert "ssn" not in str(body).lower()
    pii_reads = AuditLog(api.svc.services["audit"]["customer"], service="t").entries(event="member_pii_access")
    assert pii_reads[-1]["actor"] == "alice" and pii_reads[-1]["purpose"] == "payment"
    for user in ("carol", "ada"):
        other = api.c.get("/claims/CLM-2026-1012", headers=login(api.c, user)).json()
        assert other["member_contact"] is None and other["member_token"] == body["member_token"]


def test_unknown_claim_is_404(api):
    assert api.c.get("/claims/CLM-2026-9999", headers=login(api.c, "alice")).status_code == 404


# ------------------------------------------------------------ the whole flow (Done when)


def test_login_run_resume_audit(api):
    tid, alice = run(api, "CLM-2026-1012", deny_1012(api.svc.clients))
    review = wait(api.c, tid, alice)
    assert review["status"] == "awaiting_decision" and review["run_status"] == "completed"
    assert review["recommendation"]["recommendation"] == "DENY" and review["started_by"] == "alice"
    assert review["review"]["actions"] == ["APPROVE", "DENY", "PEND"]
    assert api.c.get("/claims/CLM-2026-1012", headers=alice).json()["status"] == "SUBMITTED"  # not yet

    r = api.c.post(f"/agent/{tid}/resume", headers=alice, json={"action": "DENY", "reason": "No prior auth on file."})
    assert r.status_code == 200, r.text
    d = r.json()["decision"]
    assert (d["status"], d["decided_by"], d["agrees_with_agent"]) == ("DENIED", "alice", True)
    assert api.c.get("/claims/CLM-2026-1012", headers=alice).json()["status"] == "DENIED"
    assert wait(api.c, tid, alice)["status"] == "decided"

    trail = api.c.get("/audit?claim_id=CLM-2026-1012", headers=login(api.c, "ada"))
    assert trail.status_code == 200
    body = trail.json()
    events = [(e["service"], e["event"]) for e in body["entries"]]
    for expected in [("orchestrator", "agent_analysis"), ("claims-api", "claim_status_change"),
                     ("orchestrator", "human_decision"), ("orchestrator", "audit_read")]:
        assert expected in events
    analysis = next(e for e in body["entries"] if e["event"] == "agent_analysis")
    assert (analysis["actor"], analysis["roles"]) == ("alice", ["adjuster"])
    assert body["chain"]["ok"] and body["chain"]["rows"] >= len(body["entries"])


def test_the_audit_trail_includes_the_claims_searches_and_member_contact_views(api):
    """Step 3.5: rows without the claim ID that still belong to its trail, and nothing of anyone else's."""
    tid, alice = run(api, "CLM-2026-1012", deny_1012(api.svc.clients))
    wait(api.c, tid, alice)
    member = api.c.get("/claims/CLM-2026-1012", headers=alice).json()["member_token"]
    other = api.c.get("/claims/CLM-2026-1001", headers=alice).json()["member_token"]
    assert member != other
    audit = api.svc.audit
    analysis = next(e for e in audit.entries(claim_id="CLM-2026-1012") if e["event"] == "agent_analysis")
    mine = analysis["search_ids"][0]
    # As policy-rag and customer-api write them to the shared chain (their test instances log elsewhere):
    audit.record("policy_search", actor="orchestrator-agent", search_id=mine, on_behalf_of="alice")
    audit.record("policy_search", actor="orchestrator-agent", search_id=str(uuid.uuid4()), on_behalf_of="bob")
    audit.record("member_pii_access", actor="alice", roles=["adjuster"], member_token=member, outcome="granted")
    audit.record("member_pii_access", actor="bob", roles=["adjuster"], member_token=other, outcome="granted")

    body = api.c.get("/audit?claim_id=CLM-2026-1012", headers=login(api.c, "ada")).json()
    related = [(e["link"], e["event"], e.get("search_id") or e.get("member_token")) for e in body["related"]]
    assert related == [("search", "policy_search", mine), ("member", "member_pii_access", member)]
    assert body["related_complete"] is True
    assert all(e.get("claim_id") is None for e in body["related"])
    reads = [e for e in body["entries"] if e["event"] == "claims_read" and e["actor"] == "ada"]
    assert reads  # looking up the member is a claim read by the auditor, and audited

    nothing = api.c.get("/audit?claim_id=CLM-2026-1999", headers=login(api.c, "ada")).json()
    assert (nothing["entries"][0]["event"], nothing["related"], nothing["related_complete"]) == ("audit_read", [], True)
    assert api.c.get("/audit?claim_id=CLM-2026-1012", headers=alice).status_code == 403


def test_a_paused_review_shows_its_evidence(api):
    """Step 3.3: the reviewer sees what the agent saw: each retrieved passage once, and each tool call."""
    tid, alice = run(api, "CLM-2026-1012", deny_1012(api.svc.clients))
    review = wait(api.c, tid, alice)
    cited = review["recommendation"]["policy_citations"][0]
    ev = {e["chunk_id"]: e for e in review["evidence"]}
    assert cited["chunk_id"] in ev and len(ev) == len(review["evidence"])  # no duplicates
    passage = ev[cited["chunk_id"]]
    assert set(passage) == {"chunk_id", "citation", "doc_id", "section", "text"}
    assert " ".join(cited["quote"].split()) in " ".join(passage["text"].split())
    assert [t["tool"] for t in review["tool_log"]] == ["getClaim", "searchPolicy", "generateRecommendation"]
    assert all(t["outcome"] == "ok" for t in review["tool_log"])
    carol = api.c.get(f"/agent/{tid}", headers=login(api.c, "carol")).json()
    assert carol["evidence"] == review["evidence"]  # readers see it too; no PII in policy text


def test_the_claims_latest_review(api):
    alice = login(api.c, "alice")
    r = api.c.get("/claims/CLM-2026-1001/review", headers=alice)
    assert (r.status_code, r.json()["detail"]) == (404, "no review for this claim")

    tid1, _ = run(api, "CLM-2026-1001", escalate("CLM-2026-1001"))
    wait(api.c, tid1, alice)
    latest = api.c.get("/claims/CLM-2026-1001/review", headers=alice).json()
    assert (latest["thread_id"], latest["status"]) == (tid1, "awaiting_decision")
    assert latest["recommendation"]["recommendation"] == "ESCALATE" and latest["started_by"] == "alice"
    api.c.post(f"/agent/{tid1}/resume", headers=alice, json={"action": "PEND", "reason": "Need records."})
    assert api.c.get("/claims/CLM-2026-1001/review", headers=alice).json()["status"] == "decided"

    tid2, _ = run(api, "CLM-2026-1001", escalate("CLM-2026-1001"))  # a second review of the same claim
    wait(api.c, tid2, alice)
    assert api.c.get("/claims/CLM-2026-1001/review", headers=alice).json()["thread_id"] == tid2
    other = api.c.get("/claims/CLM-2026-1012/review", headers=alice)
    assert other.status_code == 404  # never another claim's review


def test_the_latest_review_is_found_after_a_restart(svc, tmp_path):
    """Jobs live in memory; the checkpoints are saved. A fresh app finds the waiting review from them."""
    saver = InMemorySaver()
    llm = Scripted(messages=iter([]))
    s = ApiSettings(jwt_secret=SECRET, dev_login=True)
    first = create_app(s, llm=llm, llm_provider="test", model="scripted", clients=svc.clients,
                       checkpointer=saver, audit=svc.audit)
    with TestClient(first) as c:
        h = login(c, "alice")
        llm.play(escalate("CLM-2026-1001"))
        tid = c.post("/agent/run/CLM-2026-1001", headers=h).json()["thread_id"]
        wait(c, tid, h)
        llm.play(escalate("CLM-2026-1012"))
        other = c.post("/agent/run/CLM-2026-1012", headers=h).json()["thread_id"]
        wait(c, other, h)
    again = create_app(s, llm=llm, llm_provider="test", model="scripted", clients=svc.clients,
                       checkpointer=saver, audit=svc.audit)
    with TestClient(again) as c:
        r = c.get("/claims/CLM-2026-1001/review", headers=login(c, "sam"))
        assert r.status_code == 200
        body = r.json()
        assert (body["thread_id"], body["status"], body["claim_id"]) == (tid, "awaiting_decision", "CLM-2026-1001")
        assert body["started_by"] is None  # who started it was this process's memory only
        assert c.get("/claims/CLM-2026-1012/review", headers=login(c, "sam")).json()["thread_id"] == other


def test_a_decided_review_cannot_be_decided_again(api):
    tid, alice = run(api, "CLM-2026-1001", escalate("CLM-2026-1001"))
    wait(api.c, tid, alice)
    assert api.c.post(f"/agent/{tid}/resume", headers=alice, json={"action": "PEND", "reason": "Need records."}).status_code == 200
    r = api.c.post(f"/agent/{tid}/resume", headers=login(api.c, "sam"), json={"action": "APPROVE", "reason": "Fine."})
    assert r.status_code == 409 and r.json()["detail"]["outcome"] == "not_awaiting_decision"


# ------------------------------------------------------------ refusals


def test_high_dollar_needs_a_senior_adjuster_and_the_review_waits(api):
    tid, alice = run(api, "CLM-2026-1029", escalate("CLM-2026-1029"))
    assert wait(api.c, tid, alice)["review"]["decider_roles"] == ["senior_adjuster"]
    r = api.c.post(f"/agent/{tid}/resume", headers=alice, json={"action": "APPROVE", "reason": "Reviewed, covered."})
    assert r.status_code == 403
    assert r.json()["detail"] == {"outcome": "forbidden", "detail": "high-dollar claim: a senior adjuster must decide",
                                  "awaiting_decision": True}
    review = api.c.get(f"/agent/{tid}", headers=alice).json()
    assert review["status"] == "awaiting_decision" and review["last_refusal"]["outcome"] == "forbidden"
    r = api.c.post(f"/agent/{tid}/resume", headers=login(api.c, "sam"), json={"action": "APPROVE", "reason": "Reviewed, covered."})
    assert r.status_code == 200 and r.json()["decision"]["decided_by"] == "sam"


@pytest.mark.parametrize("body", [
    {"action": "ESCALATE", "reason": "Not sure."},
    {"action": "APPROVE", "reason": ""},
    {"action": "APPROVE", "reason": "Fine.", "reviewer": "sam"},  # identity comes from the token
])
def test_invalid_decisions_are_422(api, body):
    assert api.c.post(f"/agent/{NO_THREAD}/resume", headers=login(api.c, "alice"), json=body).status_code == 422


def test_one_review_per_claim_at_a_time(api):
    gate = threading.Event()
    object.__setattr__(api.llm, "gate", gate)
    try:
        tid, alice = run(api, "CLM-2026-1001", escalate("CLM-2026-1001"))
        again = api.c.post("/agent/run/CLM-2026-1001", headers=alice)
        assert again.status_code == 409
        early = api.c.post(f"/agent/{tid}/resume", headers=alice, json={"action": "PEND", "reason": "Need records."})
        assert early.status_code == 409 and early.json()["detail"] == "the review is still running"
        assert api.c.get(f"/agent/{tid}", headers=alice).json()["status"] in ("queued", "running")
    finally:
        gate.set()
    assert wait(api.c, tid, alice)["status"] == "awaiting_decision"


def test_too_many_reviews_waiting(svc, tmp_path):
    gate = threading.Event()
    llm = Scripted(messages=iter([]), gate=gate)
    with TestClient(make_app(svc, tmp_path, llm, max_pending_reviews=1)) as c:
        h = login(c, "alice")
        llm.play(escalate("CLM-2026-1001"))
        try:
            first = c.post("/agent/run/CLM-2026-1001", headers=h)
            assert first.status_code == 202
            assert c.post("/agent/run/CLM-2026-1016", headers=h).status_code == 429
        finally:
            gate.set()
        assert wait(c, first.json()["thread_id"], h)["status"] == "awaiting_decision"  # finish before shutdown


def test_a_review_that_cannot_be_audited_fails_safely(api):
    class Broken(AuditLog):
        def record(self, event, **fields):
            if event == "agent_analysis":
                raise AuditError("audit write failed: OperationalError")
            return super().record(event, **fields)

    api.c.app.state.audit = Broken(api.svc.audit.path, service="orchestrator")
    tid, alice = run(api, "CLM-2026-1001", escalate("CLM-2026-1001"))
    review = wait(api.c, tid, alice)
    assert (review["status"], review["error"]) == ("failed", "audit_unavailable")
    r = api.c.post(f"/agent/{tid}/resume", headers=alice, json={"action": "PEND", "reason": "Need records."})
    assert r.status_code == 409  # never offered for a decision


def test_unknown_review_is_404(api):
    assert api.c.get(f"/agent/{NO_THREAD}", headers=login(api.c, "alice")).status_code == 404


# ------------------------------------------------------------ CORS and headers


def test_no_browser_origin_is_allowed(api):
    """The workbench calls the API from its server (Streamlit), so CORS allows nothing."""
    pre = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization,content-type"}
    for origin in ("http://localhost:3000", "http://localhost:8501", "https://evil.example"):
        r = api.c.options("/agent/run/CLM-2026-1001", headers={"Origin": origin, **pre})
        assert "access-control-allow-origin" not in r.headers
        got = api.c.get("/health", headers={"Origin": origin})
        assert "access-control-allow-origin" not in got.headers


def test_errors_do_not_leak_internals(api, monkeypatch):
    def boom(*a, **k):
        return 500, {"detail": "Traceback ... sqlite3.OperationalError at /srv/claims.db"}

    monkeypatch.setattr(api.svc.clients, "as_user", boom)
    r = api.c.get("/claims", headers=login(api.c, "alice"))
    assert r.status_code == 502 and r.json() == {"detail": "claims-api returned an error"}
