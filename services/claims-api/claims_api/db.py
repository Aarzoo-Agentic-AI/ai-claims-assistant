"""SQLite store for claims, providers and prior authorizations.

Holds no plain member IDs (MBR- tokens only) and no plain PII: claim notes are
sanitized at seed time, with any PII replaced by vault tokens.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import date
from pathlib import Path

SCHEMA = """
CREATE TABLE providers (
    provider_id       TEXT PRIMARY KEY,
    name              TEXT NOT NULL,
    npi               TEXT NOT NULL,
    specialty         TEXT NOT NULL,
    in_network_plans  TEXT NOT NULL          -- JSON list of plan IDs
);
CREATE TABLE prior_auths (
    auth_number       TEXT PRIMARY KEY,
    member_token      TEXT NOT NULL,
    cpt_codes         TEXT NOT NULL,         -- JSON list
    units             INTEGER NOT NULL,
    start_date        TEXT NOT NULL,
    end_date          TEXT NOT NULL,
    status            TEXT NOT NULL,
    decision_date     TEXT
);
CREATE TABLE claims (
    claim_id                 TEXT PRIMARY KEY,
    claim_type               TEXT NOT NULL,
    frequency_code           TEXT NOT NULL,
    original_claim_id        TEXT,
    member_token             TEXT NOT NULL,
    billing_provider_id      TEXT NOT NULL REFERENCES providers(provider_id),
    billing_provider_npi     TEXT NOT NULL,
    service_date             TEXT NOT NULL,
    received_date            TEXT NOT NULL,
    place_of_service         TEXT NOT NULL,
    cpt_code                 TEXT NOT NULL,
    modifiers                TEXT NOT NULL,  -- JSON list
    units                    INTEGER NOT NULL,
    icd10_codes              TEXT NOT NULL,  -- JSON list
    billed_amount            REAL NOT NULL,
    prior_auth_number        TEXT,
    notes                    TEXT NOT NULL,  -- sanitized: PII replaced by vault tokens
    notes_injection_flagged  INTEGER NOT NULL,
    notes_injection_rules    TEXT NOT NULL,  -- JSON list of rule names
    notes_pii_redacted       INTEGER NOT NULL,
    status                   TEXT NOT NULL,
    adjudicated_date         TEXT
);
CREATE INDEX claims_member ON claims(member_token, service_date);
CREATE INDEX claims_status ON claims(status);
CREATE TABLE status_history (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id           TEXT NOT NULL REFERENCES claims(claim_id),
    from_status        TEXT NOT NULL,
    to_status          TEXT NOT NULL,
    decided_by         TEXT NOT NULL,
    roles              TEXT NOT NULL,        -- JSON list
    reason             TEXT NOT NULL,        -- sanitized
    recommendation_id  TEXT,
    decided_at         TEXT NOT NULL
);
"""

TABLES = ("status_history", "claims", "prior_auths", "providers")

# The only status changes a human decision may make.
TRANSITIONS: dict[str, frozenset[str]] = {
    "SUBMITTED": frozenset({"APPROVED", "DENIED", "PENDED"}),
    "PENDED": frozenset({"APPROVED", "DENIED"}),
}

_JSON_COLUMNS = {"in_network_plans", "cpt_codes", "modifiers", "icd10_codes", "notes_injection_rules", "roles"}


def _row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    return {k: (json.loads(row[k]) if k in _JSON_COLUMNS else row[k]) for k in row.keys()}


class ClaimStore:
    """Reads go through a read-only connection; only record_decision writes."""

    def __init__(self, path: str | Path) -> None:
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"{path} not found. Run: uv run python scripts/seed_db.py")
        uri = path.resolve().as_uri()
        self._ro = sqlite3.connect(f"{uri}?mode=ro", uri=True, check_same_thread=False)
        self._rw = sqlite3.connect(f"{uri}?mode=rw", uri=True, check_same_thread=False, isolation_level=None)
        for c in (self._ro, self._rw):
            c.row_factory = sqlite3.Row
        self._write_lock = threading.Lock()

    # ------------------------------------------------------------ reads

    def list_claims(self, status: str | None, limit: int) -> list[dict]:
        sql = "SELECT * FROM claims" + (" WHERE status = ?" if status else "") + " ORDER BY received_date, claim_id LIMIT ?"
        args = (status, limit) if status else (limit,)
        return [_row(r) for r in self._ro.execute(sql, args)]

    def claim(self, claim_id: str) -> dict | None:
        return _row(self._ro.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone())

    def provider(self, provider_id: str) -> dict | None:
        return _row(self._ro.execute("SELECT * FROM providers WHERE provider_id = ?", (provider_id,)).fetchone())

    def prior_auth(self, auth_number: str) -> dict | None:
        return _row(self._ro.execute("SELECT * FROM prior_auths WHERE auth_number = ?", (auth_number,)).fetchone())

    def member_history(self, member_token: str, start: date, end: date, exclude: str | None, limit: int) -> list[dict]:
        rows = self._ro.execute(
            "SELECT * FROM claims WHERE member_token = ? AND service_date BETWEEN ? AND ? AND claim_id != ? "
            "ORDER BY service_date DESC, claim_id DESC LIMIT ?",
            (member_token, start.isoformat(), end.isoformat(), exclude or "", limit),
        )
        return [_row(r) for r in rows]

    def status_history(self, claim_id: str) -> list[dict]:
        rows = self._ro.execute("SELECT * FROM status_history WHERE claim_id = ? ORDER BY id", (claim_id,))
        return [_row(r) for r in rows]

    # ----------------------------------------------------------- writes

    def record_decision(self, claim_id: str, from_status: str, to_status: str, *, decided_by: str,
                        roles: list[str], reason: str, recommendation_id: str | None, decided_at: str,
                        adjudicated_date: str | None, before_commit) -> bool:
        """Change the status only if it is still ``from_status`` (no lost updates).

        ``before_commit()`` runs inside the transaction (the audit write); if it
        raises, the change is rolled back. Returns False if the status moved.
        """
        with self._write_lock:
            c = self._rw
            c.execute("BEGIN IMMEDIATE")
            try:
                cur = c.execute(
                    "UPDATE claims SET status = ?, adjudicated_date = ? WHERE claim_id = ? AND status = ?",
                    (to_status, adjudicated_date, claim_id, from_status),
                )
                if cur.rowcount != 1:
                    c.execute("ROLLBACK")
                    return False
                c.execute(
                    "INSERT INTO status_history (claim_id, from_status, to_status, decided_by, roles, reason, "
                    "recommendation_id, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (claim_id, from_status, to_status, decided_by, json.dumps(roles), reason, recommendation_id, decided_at),
                )
                before_commit()
                c.execute("COMMIT")
                return True
            except BaseException:
                c.execute("ROLLBACK")
                raise

    def close(self) -> None:
        self._ro.close()
        self._rw.close()
