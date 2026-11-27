"""Customer API against the real seed members, with a throwaway vault, DB and audit log."""

import json
import sqlite3
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from customer_api.config import Settings
from customer_api.main import create_app
from customer_api.seed import seed_members
from guardrails import create_token
from sanitization import EntityType, PiiDetector, Sanitizer
from tokenization import TokenKind, TokenVault

ROOT = Path(__file__).resolve().parents[3]
MEMBERS = json.loads((ROOT / "data/seed/members.json").read_text(encoding="utf-8"))
SECRET = "test-secret-" + "x" * 40


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    d = tmp_path_factory.mktemp("customer")
    key = Fernet.generate_key().decode()
    settings = Settings(
        customer_db=str(d / "customer.db"),
        vault_db=str(d / "vault.db"),
        vault_key=key,
        jwt_secret=SECRET,
        audit_log=str(d / "audit.jsonl"),
    )
    with TokenVault(settings.vault_db, key) as vault:
        seed_members(MEMBERS, settings.customer_db, vault)
        tokens = {m["member_id"]: vault.tokenize(m["member_id"], TokenKind.MEMBER_ID) for m in MEMBERS}
    with TestClient(create_app(settings)) as client:
        yield client, settings, tokens


def auth(*roles, sub="alice"):
    return {"Authorization": f"Bearer {create_token(sub, roles, secret=SECRET)}"}


def audit_events(settings):
    path = Path(settings.audit_log)
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def pii_sanitizer():
    """Pattern detection plus every seed member's real values (names, SSN, DOB, ...)."""
    det = PiiDetector()
    det.add_known_values(EntityType.PERSON_NAME, [m["first_name"] for m in MEMBERS] + [m["last_name"] for m in MEMBERS])
    det.add_known_values(EntityType.SSN, [m["ssn"] for m in MEMBERS])
    det.add_known_values(EntityType.DOB, [m["dob"] for m in MEMBERS])
    det.add_known_values(EntityType.STREET_ADDRESS, [m["address"]["street"] for m in MEMBERS])
    det.add_known_values(EntityType.PHONE, [m["phone"] for m in MEMBERS])
    det.add_known_values(EntityType.EMAIL, [m["email"] for m in MEMBERS])
    det.add_known_values(EntityType.MEMBER_ID, [m["member_id"] for m in MEMBERS])
    return Sanitizer(det)


# ------------------------------------------------------------- storage


def test_database_holds_no_plain_pii(env):
    _, settings, _ = env
    conn = sqlite3.connect(settings.customer_db)
    rows = [dict(zip([c[0] for c in cur.description], r)) for cur in [conn.execute("SELECT * FROM members")] for r in cur]
    conn.close()
    assert len(rows) == len(MEMBERS) == 12
    _, findings = pii_sanitizer().sanitize_obj(rows)
    assert findings == []
    assert all(TokenVault.is_token(r["ssn_token"]) and TokenVault.is_token(r["member_token"]) for r in rows)


def test_seeding_is_idempotent(env, tmp_path):
    _, settings, tokens = env
    with TokenVault(settings.vault_db, settings.vault_key) as vault:
        seed_members(MEMBERS, tmp_path / "again.db", vault)
    conn = sqlite3.connect(tmp_path / "again.db")
    again = {r[0] for r in conn.execute("SELECT member_token FROM members")}
    conn.close()
    assert again == set(tokens.values())


# ------------------------------------------------------- agent routes


def test_agent_gets_plan_and_benefits_without_pii(env):
    client, _, tokens = env
    r = client.get(f"/members/{tokens['M-100001']}", headers=auth("claims_agent", sub="agent"))
    assert r.status_code == 200
    body = r.json()
    assert body["plan_id"] == "GOLD-PPO-2026"
    assert body["deductible_remaining"] == 100 and body["oop_remaining"] == 4425
    assert set(body) == {
        "member_token", "plan_id", "group_number", "relationship", "eligibility_start", "eligibility_end",
        "deductible_in_network", "deductible_met", "deductible_remaining",
        "oop_max_in_network", "oop_met", "oop_remaining",
    }


def test_no_agent_route_returns_pii_for_any_member(env):
    client, _, tokens = env
    h = auth("claims_agent", sub="agent")
    bodies = []
    for t in tokens.values():
        bodies.append(client.get(f"/members/{t}", headers=h).json())
        bodies.append(client.get(f"/members/{t}/eligibility", params={"date": "2026-10-01"}, headers=h).json())
    _, findings = pii_sanitizer().sanitize_obj(bodies)
    assert findings == []


@pytest.mark.parametrize(
    "on, eligible, reason",
    [("2026-06-30", True, "active"), ("2026-07-01", False, "coverage_ended"), ("2025-12-31", False, "before_coverage_start")],
)
def test_eligibility_on_date_of_service(env, on, eligible, reason):
    client, _, tokens = env
    r = client.get(f"/members/{tokens['M-100008']}/eligibility", params={"date": on}, headers=auth("claims_agent"))
    assert r.status_code == 200
    assert (r.json()["eligible"], r.json()["reason"]) == (eligible, reason)


@pytest.mark.parametrize("token", ["MBR-000000000000", "M-100001", "MBR-XYZ", "' OR 1=1 --"])
def test_unknown_or_malformed_token_is_404(env, token):
    client, _, _ = env
    r = client.get(f"/members/{token}", headers=auth("claims_agent"))
    assert r.status_code == 404 and r.json() == {"detail": "member not found"}


# --------------------------------------------------------------- auth


def test_missing_or_bad_token_is_401(env):
    client, _, tokens = env
    url = f"/members/{tokens['M-100001']}"
    assert client.get(url).status_code == 401
    assert client.get(url, headers={"Authorization": "Bearer not-a-jwt"}).status_code == 401
    other = create_token("mallory", ["adjuster"], secret="another-secret-" + "y" * 40)
    assert client.get(url, headers={"Authorization": f"Bearer {other}"}).status_code == 401


def test_health_needs_no_auth(env):
    client, _, _ = env
    assert client.get("/health").json() == {"status": "ok"}


# ---------------------------------------------------------- PII route


def test_pii_route_for_adjuster_with_purpose_is_audited(env):
    client, settings, tokens = env
    before = len(audit_events(settings))
    r = client.get(
        f"/members/{tokens['M-100001']}/pii",
        headers={**auth("adjuster", sub="alice"), "X-Purpose-Of-Use": "payment"},
    )
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    m = MEMBERS[0]
    body = r.json()
    assert (body["first_name"], body["last_name"], body["dob"]) == (m["first_name"], m["last_name"], m["dob"])
    assert body["address"] == m["address"]
    assert "ssn" not in json.dumps(body).lower() and m["ssn"] not in json.dumps(body)

    new = audit_events(settings)[before:]
    access = [e for e in new if e["event"] == "member_pii_access"]
    assert len(access) == 1 and access[0]["outcome"] == "granted"
    assert access[0]["actor"] == "alice" and access[0]["purpose"] == "payment"
    assert sum(e["event"] == "detokenize" for e in new) == 6
    # The audit log itself holds no PII values.
    _, findings = pii_sanitizer().sanitize_obj(new)
    assert findings == []


@pytest.mark.parametrize("roles", [("claims_agent",), ("auditor",), ("clinical_reviewer",)])
def test_pii_route_refuses_other_roles_and_audits_it(env, roles):
    client, settings, tokens = env
    before = len(audit_events(settings))
    r = client.get(
        f"/members/{tokens['M-100001']}/pii", headers={**auth(*roles), "X-Purpose-Of-Use": "payment"}
    )
    assert r.status_code == 403
    new = audit_events(settings)[before:]
    assert [e["outcome"] for e in new] == ["denied_role"]


def test_pii_route_requires_allowed_purpose(env):
    client, _, tokens = env
    url = f"/members/{tokens['M-100001']}/pii"
    assert client.get(url, headers=auth("adjuster")).status_code == 422  # header missing
    r = client.get(url, headers={**auth("adjuster"), "X-Purpose-Of-Use": "marketing"})
    assert r.status_code == 403


def test_pii_route_fails_closed_when_audit_is_unavailable(env, tmp_path, monkeypatch):
    client, settings, tokens = env
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")  # a file where the audit directory should be
    monkeypatch.setattr(client.app.state.audit, "path", blocker / "audit.jsonl")
    r = client.get(
        f"/members/{tokens['M-100001']}/pii", headers={**auth("adjuster"), "X-Purpose-Of-Use": "payment"}
    )
    assert r.status_code == 503
    assert MEMBERS[0]["last_name"] not in r.text
