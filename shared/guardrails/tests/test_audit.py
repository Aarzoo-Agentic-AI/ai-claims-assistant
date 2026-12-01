"""Step 2.7: the append-only, hash-chained audit log."""

import hashlib
import json
import sqlite3
import threading

import pytest

from guardrails import AuditError, AuditLog
from guardrails.audit import COLUMNS, GENESIS, row_hash

KEY = "unit-test-audit-key-" + "z" * 40


def log(tmp_path, service="svc", key=KEY):
    return AuditLog(tmp_path / "audit.db", service, key=key)


def raw(tmp_path):
    """Direct access to the file, triggers dropped: what someone with the file could do."""
    c = sqlite3.connect(tmp_path / "audit.db", isolation_level=None)
    c.execute("DROP TRIGGER IF EXISTS audit_events_no_update")
    c.execute("DROP TRIGGER IF EXISTS audit_events_no_delete")
    return c


def fill(a, n=5):
    for i in range(n):
        a.record("claims_read", actor="alice", roles=["adjuster"], claim_id=f"CLM-2026-10{i:02d}", outcome="ok")


# ------------------------------------------------------------ writing and reading


def test_rows_are_chained_and_readable(tmp_path):
    a = log(tmp_path)
    assert a.record("claim_status_change", actor="bob", roles=["senior_adjuster", "adjuster"], claim_id="CLM-2026-1012",
                    decision="DENIED", outcome="changed", recommendation_id="REC-0123456789ab") == 1
    a.record("agent_analysis", actor="alice", claim_id="CLM-2026-1012", tools_called=["getClaim", "searchPolicy"],
             phi_fields_accessed=["claim.icd10_codes"], model="m", prompt_version="v1", langsmith_run_id="r-1")
    rows = a.rows()
    assert [r["seq"] for r in rows] == [1, 2]
    assert rows[0]["prev_hash"] == GENESIS and rows[1]["prev_hash"] == rows[0]["hash"]
    assert rows[0]["role"] == "adjuster,senior_adjuster" and rows[0]["decision"] == "DENIED"
    e = a.entries(claim_id="CLM-2026-1012")
    assert (e[0]["event"], e[0]["actor"], e[0]["roles"], e[0]["outcome"]) == (
        "claim_status_change", "bob", ["adjuster", "senior_adjuster"], "changed")
    assert e[1]["tools_called"] == ["getClaim", "searchPolicy"] and e[1]["langsmith_run_id"] == "r-1"
    assert a.entries(event="agent_analysis")[0]["seq"] == 2 and a.entries(limit=1)[0]["seq"] == 2
    r = a.verify_chain()
    assert r.ok and (r.rows, r.head_seq, r.head_hash) == (2, 2, rows[1]["hash"])


def test_empty_log_verifies(tmp_path):
    r = log(tmp_path).verify_chain()
    assert r.ok and (r.rows, r.head_seq, r.head_hash) == (0, 0, GENESIS)


def test_services_share_one_chain(tmp_path):
    a, b = log(tmp_path, "claims-api"), log(tmp_path, "orchestrator")
    a.record("claims_read", claim_id="CLM-2026-1001")
    b.record("agent_analysis", claim_id="CLM-2026-1001")
    a.record("claim_status_change", claim_id="CLM-2026-1001")
    assert [e["service"] for e in b.entries(claim_id="CLM-2026-1001")] == ["claims-api", "orchestrator", "claims-api"]
    assert a.verify_chain().ok


@pytest.mark.parametrize("key", [None, "", "short"])
def test_a_key_is_required(tmp_path, monkeypatch, key):
    monkeypatch.delenv("AUDIT_KEY", raising=False)
    with pytest.raises(AuditError, match="AUDIT_KEY"):
        AuditLog(tmp_path / "audit.db", "svc", key=key)


def test_key_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("AUDIT_KEY", KEY)
    AuditLog(tmp_path / "audit.db", "svc").record("x")
    assert log(tmp_path).verify_chain().ok  # same key, given directly


def test_write_failure_raises(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    with pytest.raises(AuditError):
        AuditLog(blocker / "audit.db", "svc", key=KEY).record("x")


def test_vault_hook_records_the_event(tmp_path):
    a = log(tmp_path)
    a.vault_hook({"token": "MBR-abc", "actor": "alice", "purpose": "payment"})
    e = a.entries()[0]
    assert (e["event"], e["actor"], e["token"], e["purpose"]) == ("detokenize", "alice", "MBR-abc", "payment")


# ------------------------------------------------------------ append-only


def test_update_and_delete_are_refused_by_the_database(tmp_path):
    a = log(tmp_path)
    fill(a, 2)
    c = sqlite3.connect(tmp_path / "audit.db")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        c.execute("UPDATE audit_events SET user = 'mallory' WHERE seq = 1")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        c.execute("DELETE FROM audit_events WHERE seq = 2")
    c.close()
    assert a.verify_chain().ok


# ------------------------------------------------------------ tampering


def test_an_edited_row_breaks_the_chain_at_that_row(tmp_path):
    a = log(tmp_path)
    fill(a)
    raw(tmp_path).execute("UPDATE audit_events SET details = ? WHERE seq = 3", (json.dumps({"outcome": "denied"}),))
    r = a.verify_chain()
    assert not r.ok and r.first_bad_seq == 3 and r.problem == "contents changed"


@pytest.mark.parametrize("column, value", [("user", "mallory"), ("decision", "APPROVED"), ("claim_id", "CLM-2026-1099"),
                                           ("ts", "2020-01-01T00:00:00+00:00"), ("service", "other")])
def test_every_column_is_covered(tmp_path, column, value):
    a = log(tmp_path)
    fill(a, 3)
    raw(tmp_path).execute(f"UPDATE audit_events SET {column} = ? WHERE seq = 2", (value,))
    assert a.verify_chain().first_bad_seq == 2


def test_a_deleted_row_is_detected(tmp_path):
    a = log(tmp_path)
    fill(a)
    raw(tmp_path).execute("DELETE FROM audit_events WHERE seq = 2")
    r = a.verify_chain()
    assert not r.ok and r.first_bad_seq == 3 and "row 2 is missing" in r.problem


def test_a_deleted_row_renumbered_is_detected(tmp_path):
    a = log(tmp_path)
    fill(a)
    c = raw(tmp_path)
    c.execute("DELETE FROM audit_events WHERE seq = 2")
    for s in (3, 4, 5):
        c.execute("UPDATE audit_events SET seq = ? WHERE seq = ?", (s - 1, s))
    r = a.verify_chain()
    assert not r.ok and r.first_bad_seq == 2


def test_swapped_rows_are_detected(tmp_path):
    a = log(tmp_path)
    fill(a)
    c = raw(tmp_path)
    c.execute("UPDATE audit_events SET seq = 99 WHERE seq = 2")
    c.execute("UPDATE audit_events SET seq = 2 WHERE seq = 3")
    c.execute("UPDATE audit_events SET seq = 3 WHERE seq = 99")
    assert a.verify_chain().first_bad_seq == 2


def test_a_forged_row_without_the_key_is_detected(tmp_path):
    a = log(tmp_path)
    fill(a, 3)
    c = raw(tmp_path)
    last = c.execute("SELECT hash FROM audit_events WHERE seq = 3").fetchone()[0]
    row = {"seq": 4, "ts": "2026-11-30T00:00:00+00:00", "service": "claims-api", "user": "mallory", "role": "adjuster",
           "action": "claim_status_change", "claim_id": "CLM-2026-1012", "tools_called": None,
           "phi_fields_accessed": None, "model": None, "prompt_version": None, "langsmith_run_id": None,
           "decision": "APPROVED", "details": "{}", "prev_hash": last}
    plain = hashlib.sha256(json.dumps({k: row[k] for k in COLUMNS}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    cols = (*COLUMNS, "hash")
    c.execute(f"INSERT INTO audit_events ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
              [row[k] for k in COLUMNS] + [plain])
    r = a.verify_chain()
    assert not r.ok and r.first_bad_seq == 4


def test_a_chain_rewritten_with_another_key_is_detected(tmp_path):
    a = log(tmp_path)
    fill(a, 3)
    c = raw(tmp_path)
    c.row_factory = sqlite3.Row
    prev = GENESIS
    for r in c.execute("SELECT * FROM audit_events ORDER BY seq").fetchall():
        row = {**dict(r), "user": "mallory", "prev_hash": prev}
        row["hash"] = row_hash(b"attacker-key-without-the-real-one-xxxxxxxx", row)
        c.execute("UPDATE audit_events SET user = ?, prev_hash = ?, hash = ? WHERE seq = ?",
                  (row["user"], row["prev_hash"], row["hash"], row["seq"]))
        prev = row["hash"]
    assert a.verify_chain().first_bad_seq == 1


def test_a_cut_off_end_is_caught_by_comparing_the_head(tmp_path):
    a = log(tmp_path)
    fill(a, 5)
    kept = a.verify_chain()  # recorded outside the database
    raw(tmp_path).execute("DELETE FROM audit_events WHERE seq >= 4")
    now = a.verify_chain()
    assert now.ok  # the chain alone can't tell
    assert (now.head_seq, now.head_hash) != (kept.head_seq, kept.head_hash)


# ------------------------------------------------------------ concurrency


def test_concurrent_writers_keep_one_chain(tmp_path):
    logs = [log(tmp_path, f"svc{i}") for i in range(3)]
    errors = []

    def write(a, n):
        try:
            for i in range(n):
                a.record("claims_read", actor=a.service, claim_id=f"CLM-2026-1{i:03d}")
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(logs[i % 3], 20)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    r = logs[0].verify_chain()
    assert r.ok and r.rows == 120 and r.head_seq == 120
