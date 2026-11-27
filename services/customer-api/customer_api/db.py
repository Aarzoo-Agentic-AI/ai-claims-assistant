"""SQLite store for members. Holds no plain PII: every identifier is a vault token.

The member ID is replaced by its MBR- token (the only ID other services and
the agent ever see). Name, DOB, SSN, address, phone and email are stored as
vault tokens too; their encrypted values live only in the token vault.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE members (
    member_token          TEXT PRIMARY KEY,
    plan_id               TEXT NOT NULL,
    group_number          TEXT NOT NULL,
    relationship          TEXT NOT NULL,
    eligibility_start     TEXT NOT NULL,
    eligibility_end       TEXT,
    deductible_in_network REAL NOT NULL,
    deductible_met        REAL NOT NULL,
    oop_max_in_network    REAL NOT NULL,
    oop_met               REAL NOT NULL,
    -- vault tokens only (never plain values)
    first_name_token      TEXT NOT NULL,
    last_name_token       TEXT NOT NULL,
    dob_token             TEXT NOT NULL,
    ssn_token             TEXT NOT NULL,
    address_token         TEXT NOT NULL,
    phone_token           TEXT NOT NULL,
    email_token           TEXT NOT NULL
)
"""

# Columns the agent route may return. PII token columns are deliberately absent.
SUMMARY_COLUMNS = (
    "member_token, plan_id, group_number, relationship, eligibility_start, eligibility_end, "
    "deductible_in_network, deductible_met, oop_max_in_network, oop_met"
)
# The /pii route reads these. The SSN token is deliberately absent: no route returns the SSN.
CONTACT_COLUMNS = (
    "first_name_token, last_name_token, dob_token, address_token, phone_token, email_token"
)


def connect_readonly(path: str | Path) -> sqlite3.Connection:
    """The API opens the database read-only, so a bug in a route can't change member data."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"{path} not found. Run: uv run python scripts/seed_db.py")
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


class MemberStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def summary(self, member_token: str) -> sqlite3.Row | None:
        return self._conn.execute(
            f"SELECT {SUMMARY_COLUMNS} FROM members WHERE member_token = ?", (member_token,)
        ).fetchone()

    def contact_tokens(self, member_token: str) -> sqlite3.Row | None:
        return self._conn.execute(
            f"SELECT {CONTACT_COLUMNS} FROM members WHERE member_token = ?", (member_token,)
        ).fetchone()

    def close(self) -> None:
        self._conn.close()
