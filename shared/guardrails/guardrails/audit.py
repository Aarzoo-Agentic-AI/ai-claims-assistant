"""Append-only, hash-chained audit log in SQLite (Step 2.7). Records never contain PII values.

    audit = AuditLog("data/local/audit.db", service="claims-api")    # key from $AUDIT_KEY
    audit.record("claim_status_change", actor="bob", roles=["adjuster"], claim_id="CLM-2026-1012",
                 decision="DENIED", outcome="changed")
    audit.entries(claim_id="CLM-2026-1012")      # the timeline, oldest first
    audit.verify_chain()                         # ChainReport(ok=True, rows=..., head_seq=..., head_hash=...)

- One table, `audit_events`, shared by every service and the orchestrator
  ($AUDIT_DB), so one chain and one timeline per claim.
- Columns for what an auditor filters on (user, role, action, claim, tools,
  PHI fields, model, prompt version, LangSmith run, decision); everything else
  the caller passes goes to `details` (JSON).
- Hash chain: each row's `hash` is HMAC-SHA256($AUDIT_KEY) over the row's
  fields and the previous row's hash (the first row's `prev_hash` is 64 zeros).
  Changing, deleting, inserting or reordering a row breaks the chain from that
  row on. With a keyed hash, rewriting the whole chain also needs the key,
  which is never stored in the database.
- Appending reads the previous hash and inserts in one `BEGIN IMMEDIATE`
  transaction, so writers in different processes can't fork the chain.
- Triggers refuse UPDATE and DELETE. Someone with the file can drop them;
  that is what the chain detects.
- Rows cut off the end can't be detected from the chain alone: keep
  `verify_chain().head_seq/head_hash` somewhere else and compare
  (production: publish it to write-once storage).
- Fail closed: any failure to write raises AuditError, and the caller must not
  return PII or change data.

POC: a local SQLite file. Production: a WORM store or a managed ledger, the key
in a KMS, and the chain head anchored outside the database.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import threading
from contextlib import closing
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

MIN_KEY_LENGTH = 32
GENESIS = "0" * 64
DEFAULT_AUDIT_DB = "data/local/audit.db"

# Hashed in this order; `hash` itself is not.
COLUMNS = (
    "seq", "ts", "service", "user", "role", "action", "claim_id",
    "tools_called", "phi_fields_accessed", "model", "prompt_version", "langsmith_run_id",
    "decision", "details", "prev_hash",
)
_LIST_COLUMNS = ("tools_called", "phi_fields_accessed")
_TEXT_COLUMNS = ("claim_id", "model", "prompt_version", "langsmith_run_id", "decision")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_events (
    seq INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    service TEXT NOT NULL,
    user TEXT,
    role TEXT,
    action TEXT NOT NULL,
    claim_id TEXT,
    tools_called TEXT,
    phi_fields_accessed TEXT,
    model TEXT,
    prompt_version TEXT,
    langsmith_run_id TEXT,
    decision TEXT,
    details TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_events_claim ON audit_events (claim_id, seq);
CREATE TRIGGER IF NOT EXISTS audit_events_no_update BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_events_no_delete BEFORE DELETE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
"""


class AuditError(Exception):
    pass


def audit_key(key: str | None = None) -> bytes:
    key = key or os.environ.get("AUDIT_KEY", "")
    if len(key) < MIN_KEY_LENGTH:
        raise AuditError(
            f"AUDIT_KEY must be set to at least {MIN_KEY_LENGTH} characters. "
            'Generate one with: uv run python -c "import secrets; print(secrets.token_urlsafe(48))"'
        )
    return key.encode("utf-8")


def _canonical(row: dict[str, Any]) -> bytes:
    return json.dumps({c: row.get(c) for c in COLUMNS}, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def row_hash(key: bytes, row: dict[str, Any]) -> str:
    return hmac.new(key, _canonical(row), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class ChainReport:
    ok: bool
    rows: int
    head_seq: int  # the last row (0 if empty): keep it outside the database to detect a cut-off end
    head_hash: str
    first_bad_seq: int | None = None
    problem: str | None = None


class AuditLog:
    """The audit log. One instance per service; all may share one file."""

    def __init__(self, path: str | Path, service: str, *, key: str | None = None) -> None:
        self.path = Path(path)
        self.service = service
        self._key = audit_key(key)  # fail at startup, not on the first request
        self._lock = threading.Lock()

    # ------------------------------------------------------------ storage

    def _connect(self) -> sqlite3.Connection:
        """A new connection per call: simple, safe across threads and processes."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA synchronous=FULL")
        c.executescript(_SCHEMA)
        return c

    # ------------------------------------------------------------ writing

    def record(self, event: str, **fields: Any) -> int:
        """Append one row and return its seq. Raises AuditError if it can't be written."""
        roles = fields.pop("roles", None)
        role = fields.pop("role", None)
        if roles is not None:
            role = ",".join(sorted(str(r) for r in roles)) if isinstance(roles, (list, tuple, set, frozenset)) else str(roles)
        row: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "service": self.service,
            "user": _opt_str(fields.pop("actor", None) or fields.pop("user", None)),
            "role": _opt_str(role),
            "action": event,
        }
        for c in _LIST_COLUMNS:
            v = fields.pop(c, None)
            row[c] = json.dumps([str(x) for x in v]) if v is not None else None
        for c in _TEXT_COLUMNS:
            row[c] = _opt_str(fields.pop(c, None))
        row["details"] = json.dumps(fields, sort_keys=True, default=str, ensure_ascii=False)
        try:
            with self._lock, closing(self._connect()) as c:
                c.execute("BEGIN IMMEDIATE")
                try:
                    last = c.execute("SELECT seq, hash FROM audit_events ORDER BY seq DESC LIMIT 1").fetchone()
                    row["seq"] = (last["seq"] if last else 0) + 1
                    row["prev_hash"] = last["hash"] if last else GENESIS
                    row["hash"] = row_hash(self._key, row)
                    cols = (*COLUMNS, "hash")
                    c.execute(f"INSERT INTO audit_events ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                              [row[k] for k in cols])
                    c.execute("COMMIT")
                except BaseException:
                    c.execute("ROLLBACK")
                    raise
        except (OSError, sqlite3.Error) as exc:
            raise AuditError(f"audit write failed: {type(exc).__name__}") from exc
        return row["seq"]

    def vault_hook(self, event: Any) -> None:
        """TokenVault on_detokenize hook: one record per decrypted value (token, never value)."""
        self.record("detokenize", **(asdict(event) if is_dataclass(event) else dict(event)))

    # ------------------------------------------------------------ reading

    def _rows(self, where: str = "", params: tuple = ()) -> Iterator[sqlite3.Row]:
        if not self.path.exists():
            return iter(())
        try:
            with closing(self._connect()) as c:
                return iter(c.execute(f"SELECT * FROM audit_events {where} ORDER BY seq", params).fetchall())
        except sqlite3.Error as exc:
            raise AuditError(f"audit read failed: {type(exc).__name__}") from exc

    def rows(self, *, claim_id: str | None = None) -> list[dict[str, Any]]:
        """Stored rows as they are (columns only, lists and details still JSON text)."""
        where, params = ("WHERE claim_id = ?", (claim_id,)) if claim_id else ("", ())
        return [dict(r) for r in self._rows(where, params)]

    def entries(self, *, claim_id: str | None = None, event: str | None = None,
                service: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        """Readable rows, oldest first: `event`, `actor`, `roles` (list), the set columns and the details."""
        out = []
        for r in self.rows(claim_id=claim_id):
            if (event and r["action"] != event) or (service and r["service"] != service):
                continue
            e: dict[str, Any] = {"seq": r["seq"], "ts": r["ts"], "service": r["service"], "event": r["action"],
                                 "actor": r["user"], "roles": r["role"].split(",") if r["role"] else []}
            for c in _LIST_COLUMNS:
                if r[c] is not None:
                    e[c] = json.loads(r[c])
            for c in _TEXT_COLUMNS:
                if r[c] is not None:
                    e[c] = r[c]
            e.update(json.loads(r["details"]))
            e["hash"] = r["hash"]
            out.append(e)
        return out[-limit:] if limit else out

    def verify_chain(self) -> ChainReport:
        """Recompute every hash in order. The first row that doesn't match is reported."""
        prev, expected_seq, n = GENESIS, 1, 0
        for r in self._rows():
            row = dict(r)
            n += 1
            if row["seq"] != expected_seq:
                return ChainReport(False, n, row["seq"], row["hash"], row["seq"], f"row {expected_seq} is missing")
            if row["prev_hash"] != prev:
                return ChainReport(False, n, row["seq"], row["hash"], row["seq"], "does not follow the previous row")
            if not hmac.compare_digest(row_hash(self._key, row), row["hash"]):
                return ChainReport(False, n, row["seq"], row["hash"], row["seq"], "contents changed")
            prev, expected_seq = row["hash"], expected_seq + 1
        return ChainReport(True, n, expected_seq - 1, prev)


def _opt_str(v: Any) -> str | None:
    return None if v is None else str(v)
