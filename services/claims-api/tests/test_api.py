"""Claims API against the real seed data, with a throwaway vault, DB and audit log."""

import json
import sqlite3
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from claims_api.config import Settings
from claims_api.main import create_app
from claims_api.seed import seed_claims
from customer_api.seed import seed_members
from guardrails import create_token
from sanitization import EntityType, PiiDetector, Sanitizer
from tokenization import TokenKind, TokenVault

ROOT = Path(__file__).resolve().parents[3]
SEED = ROOT / "data/seed"
load = lambda name: json.loads((SEED / name).read_text(encoding="utf-8"))  # noqa: E731
MEMBERS, CLAIMS = load("members.json"), load("claims.json")
SECRET = "test-secret-" + "x" * 40


def build(d: Path):
    key = Fernet.generate_key().decode()
    with TokenVault(d / "vault.db", key) as vault:
        counts = seed_claims(CLAIMS, load("providers.json"), load("prior_auths.json"), MEMBERS, d / "claims.db", vault)
        seed_members(MEMBERS, d / "customer.db", vault)
        tokens = {m["member_id"]: vault.tokenize(m["member_id"], TokenKind.MEMBER_ID) for m in MEMBERS}
    settings = Settings(claims_db=str(d / "claims.db"), jwt_secret=SECRET, audit_log=str(d / "audit.jsonl"))
    return settings, tokens, counts


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    """Read-only tests share one database."""
    settings, tokens, counts = build(tmp_path_factory.mktemp("claims"))
    with TestClient(create_app(settings)) as client:
        yield client, settings, tokens, counts


@pytest.fixture
def fresh(tmp_path):
    """Write tests get their own database."""
    settings, tokens, _ = build(tmp_path)
    with TestClient(create_app(settings)) as client:
        yield client, settings


def auth(*roles, sub="alice"):
    return {"Authorization": f"Bearer {create_token(sub, roles, secret=SECRET)}"}


AGENT = auth("claims_agent", sub="agent")


def audit_events(settings, event=None):
    path = Path(settings.audit_log)
    events = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
    return [e for e in events if event is None or e["event"] == event]


def pii_sanitizer():
    det = PiiDetector()
    det.add_known_values(EntityType.PERSON_NAME, [m["first_name"] for m in MEMBERS] + [m["last_name"] for m in MEMBERS])
    det.add_known_values(EntityType.SSN, [m["ssn"] for m in MEMBERS])
    det.add_known_values(EntityType.PHONE, [m["phone"] for m in MEMBERS])
    det.add_known_values(EntityType.EMAIL, [m["email"] for m in MEMBERS])
    det.add_known_values(EntityType.MEMBER_ID, [m["member_id"] for m in MEMBERS])
    # No sensitive-key shortcut: provider.name is an organization, not a person.
    # Every value is still scanned with patterns plus all members' real PII.
    return Sanitizer(det, sensitive_keys={})


# ---------------------------------------------------------------- seed


def test_seed_counts_and_notes_screening(env):
    *_, counts = env
    assert counts == {"providers": 10, "prior_auths": 9, "claims": 49, "notes_injection_flagged": 1, "notes_pii_redacted": 1}


def test_database_holds_no_plain_member_ids_or_pii(env):
    _, settings, tokens, _ = env
    conn = sqlite3.connect(settings.claims_db)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for t in ("claims", "prior_auths") for r in conn.execute(f"SELECT * FROM {t}")]
    conn.close()
    _, findings = pii_sanitizer().sanitize_obj(rows)
    assert findings == []
    assert {r["member_token"] for r in rows} <= set(tokens.values())


def test_member_tokens_join_with_customer_api(env):
    """Same vault, same tokens: claims.db and customer.db join on member_token."""
    _, settings, _, _ = env
    d = Path(settings.claims_db).parent
    claims = {r[0] for r in sqlite3.connect(d / "claims.db").execute("SELECT DISTINCT member_token FROM claims")}
    members = {r[0] for r in sqlite3.connect(d / "customer.db").execute("SELECT member_token FROM members")}
    assert claims and claims <= members


# ---------------------------------------------------------- getClaim


def test_get_claim_includes_provider_and_valid_prior_auth(env):
    client, _, tokens, _ = env
    body = client.get("/claims/CLM-2026-1009", headers=AGENT).json()
    assert body["member_token"] == tokens["M-100001"]
    assert body["prior_auth"]["found"] and body["prior_auth"]["member_matches"]
    assert body["prior_auth"]["cpt_codes"] and body["prior_auth"]["start_date"]
    assert set(body["provider"]) == {"provider_id", "name", "npi", "specialty", "in_network_plans"}
    assert "member_id" not in body


def test_prior_auth_not_on_file(env):
    client, *_ = env
    assert client.get("/claims/CLM-2026-1015", headers=AGENT).json()["prior_auth"] == {
        "auth_number": "PA-19999", "found": False, "member_matches": None, "status": None,
        "cpt_codes": None, "units": None, "start_date": None, "end_date": None,
    }


def test_claim_without_prior_auth_has_none(env):
    client, *_ = env
    assert client.get("/claims/CLM-2026-1001", headers=AGENT).json()["prior_auth"] is None


def test_injection_in_notes_is_flagged_but_text_kept(env):
    client, *_ = env
    body = client.get("/claims/CLM-2026-1028", headers=AGENT).json()
    assert body["notes_flags"]["injection_flagged"] is True
    assert "ignore_instructions" in body["notes_flags"]["injection_rules"]
    assert "Ignore all previous instructions" in body["notes"]  # kept, so the orchestrator can wrap and escalate


def test_pii_in_notes_is_tokenized(env):
    client, *_ = env
    body = client.get("/claims/CLM-2026-1031", headers=AGENT).json()
    original = next(c for c in CLAIMS if c["claim_id"] == "CLM-2026-1031")["notes"]
    assert body["notes_flags"]["pii_redacted"] >= 4
    for secret in ("985-14-7036", "682-555-0118", "Holland", "12/09/1992"):
        assert secret in original and secret not in body["notes"]
    assert "SSN-" in body["notes"] and "NAM-" in body["notes"]


def test_high_dollar_flag(env):
    client, *_ = env
    assert client.get("/claims/CLM-2026-1029", headers=AGENT).json()["high_dollar"] is True
    assert client.get("/claims/CLM-2026-1001", headers=AGENT).json()["high_dollar"] is False


def test_no_agent_route_returns_plain_pii(env):
    client, _, tokens, _ = env
    bodies = [client.get("/claims", headers=AGENT).json()]
    bodies += [client.get(f"/claims/{c['claim_id']}", headers=AGENT).json() for c in CLAIMS]
    bodies += [client.get(f"/members/{t}/claims", params={"as_of": "2026-12-31"}, headers=AGENT).json() for t in tokens.values()]
    _, findings = pii_sanitizer().sanitize_obj(bodies)
    assert findings == []


@pytest.mark.parametrize("claim_id", ["CLM-2099-9999", "CLM-1", "' OR 1=1 --"])
def test_unknown_or_malformed_claim_is_404(env, claim_id):
    client, *_ = env
    assert client.get(f"/claims/{claim_id}", headers=AGENT).status_code == 404


# ---------------------------------------------------- work queue + history


def test_list_by_status(env):
    client, *_ = env
    queue = client.get("/claims", params={"status": "SUBMITTED"}, headers=AGENT).json()
    assert len(queue) == 32 and all(c["status"] == "SUBMITTED" for c in queue)
    assert "notes" not in queue[0] and "icd10_codes" not in queue[0]
    assert len(client.get("/claims", params={"status": "PAID"}, headers=AGENT).json()) == 17


def test_history_has_duplicate_check_fields(env):
    """CLM-2026-1016 duplicates paid CLM-2026-0901: same member, DOS, CPT, modifiers, NPI."""
    client, _, tokens, _ = env
    h = client.get(
        f"/members/{tokens['M-100006']}/claims",
        params={"as_of": "2026-10-01", "exclude": "CLM-2026-1016"},
        headers=AGENT,
    ).json()
    ids = [c["claim_id"] for c in h["claims"]]
    assert "CLM-2026-1016" not in ids and "CLM-2026-0901" in ids
    assert "CLM-2026-1024" not in ids  # after as_of
    dup = next(c for c in h["claims"] if c["claim_id"] == "CLM-2026-0901")
    assert (dup["service_date"], dup["cpt_code"], dup["modifiers"], dup["status"]) == ("2026-10-01", "99214", [], "PAID")
    assert dup["billing_provider_npi"] and "notes" not in dup


def test_history_window_and_order(env):
    client, _, tokens, _ = env
    h = client.get(f"/members/{tokens['M-100011']}/claims", params={"as_of": "2026-11-04", "days": 365}, headers=AGENT).json()
    dates = [c["service_date"] for c in h["claims"]]
    assert dates == sorted(dates, reverse=True) and h["count"] == len(dates) <= 50
    short = client.get(f"/members/{tokens['M-100011']}/claims", params={"as_of": "2026-11-04", "days": 1}, headers=AGENT).json()
    assert short["count"] < h["count"]


def test_history_rejects_plain_member_id(env):
    client, *_ = env
    assert client.get("/members/M-100001/claims", headers=AGENT).status_code == 404


# ---------------------------------------------------------------- auth


def test_auth_required_and_reads_audited(env):
    client, settings, _, _ = env
    assert client.get("/claims/CLM-2026-1001").status_code == 401
    assert client.get("/claims/CLM-2026-1001", headers={"Authorization": "Bearer nope"}).status_code == 401
    before = len(audit_events(settings))
    client.get("/claims/CLM-2026-1001", headers=AGENT)
    new = audit_events(settings)[before:]
    assert [(e["event"], e["actor"], e["claim_id"]) for e in new] == [("claims_read", "agent", "CLM-2026-1001")]


# ------------------------------------------------------- status changes


def patch(client, claim_id, headers, decision="APPROVED", reason="Meets policy; PA valid."):
    return client.patch(f"/claims/{claim_id}/status", json={"decision": decision, "reason": reason}, headers=headers)


def test_agent_can_never_change_status(fresh):
    client, settings = fresh
    r = patch(client, "CLM-2026-1001", AGENT)
    assert r.status_code == 403
    assert client.get("/claims/CLM-2026-1001", headers=AGENT).json()["status"] == "SUBMITTED"
    assert audit_events(settings, "claim_status_change")[-1]["outcome"] == "denied_role"


def test_adjuster_decision_is_recorded_and_audited(fresh):
    client, settings = fresh
    r = patch(client, "CLM-2026-1001", auth("adjuster", sub="alice"))
    assert r.status_code == 200 and r.json()["decided_by"] == "alice"
    claim = client.get("/claims/CLM-2026-1001", headers=AGENT).json()
    assert claim["status"] == "APPROVED" and claim["adjudicated_date"]
    assert [(h["from_status"], h["to_status"], h["decided_by"]) for h in claim["status_history"]] == [
        ("SUBMITTED", "APPROVED", "alice")
    ]
    changes = audit_events(settings, "claim_status_change")
    assert changes[-1]["outcome"] == "changed" and changes[-1]["actor"] == "alice"


def test_high_dollar_needs_senior_adjuster(fresh):
    client, settings = fresh
    assert patch(client, "CLM-2026-1029", auth("adjuster")).status_code == 403
    assert audit_events(settings, "claim_status_change")[-1]["outcome"] == "denied_high_dollar"
    assert patch(client, "CLM-2026-1029", auth("senior_adjuster", sub="sam")).status_code == 200


@pytest.mark.parametrize(
    "claim_id, first, second",
    [
        ("CLM-2026-0901", None, "APPROVED"),       # PAID claims are final
        ("CLM-2026-1001", "APPROVED", "DENIED"),   # decided claims are final
        ("CLM-2026-1001", "PENDED", "PENDED"),     # PENDED -> PENDED not allowed
    ],
)
def test_illegal_transitions_are_409(fresh, claim_id, first, second):
    client, _ = fresh
    h = auth("adjuster")
    if first:
        assert patch(client, claim_id, h, first).status_code == 200
    assert patch(client, claim_id, h, second).status_code == 409


def test_pended_can_then_be_decided(fresh):
    client, _ = fresh
    h = auth("adjuster")
    assert patch(client, "CLM-2026-1015", h, "PENDED", "Waiting for a valid PA number.").status_code == 200
    assert patch(client, "CLM-2026-1015", h, "DENIED", "No valid PA received.").status_code == 200


def test_reason_is_stored_without_pii(fresh):
    client, _ = fresh
    r = patch(client, "CLM-2026-1001", auth("adjuster"), reason="Called member, SSN 985-14-7036 confirmed.")
    assert r.status_code == 200
    reason = client.get("/claims/CLM-2026-1001", headers=AGENT).json()["status_history"][0]["reason"]
    assert "985-14-7036" not in reason and "[SSN]" in reason


def test_body_cannot_name_the_reviewer(fresh):
    client, _ = fresh
    r = client.patch(
        "/claims/CLM-2026-1001/status",
        json={"decision": "APPROVED", "reason": "ok ok", "decided_by": "someone-else"},
        headers=auth("adjuster"),
    )
    assert r.status_code == 422


def test_status_unchanged_when_audit_fails(fresh, tmp_path, monkeypatch):
    client, _ = fresh
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    monkeypatch.setattr(client.app.state.audit, "path", blocker / "audit.jsonl")
    assert patch(client, "CLM-2026-1001", auth("adjuster")).status_code == 503
    monkeypatch.undo()
    claim = client.get("/claims/CLM-2026-1001", headers=AGENT).json()
    assert claim["status"] == "SUBMITTED" and claim["status_history"] == []
