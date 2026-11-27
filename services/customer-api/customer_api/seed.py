"""Load data/seed/members.json into customer.db, tokenizing every identifier."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Iterable

from tokenization import TokenKind, TokenVault

from .db import SCHEMA


def seed_members(members: Iterable[dict], db_path: str | Path, vault: TokenVault) -> int:
    """(Re)build the members table. Idempotent: tokens are deterministic. Returns the row count."""
    rows = []
    for m in members:
        address = json.dumps(m["address"], sort_keys=True)
        rows.append(
            (
                vault.tokenize(m["member_id"], TokenKind.MEMBER_ID),
                m["plan_id"],
                m["group_number"],
                m["relationship"],
                m["eligibility_start"],
                m.get("eligibility_end"),
                m["deductible_in_network"],
                m["deductible_met"],
                m["oop_max_in_network"],
                m["oop_met"],
                vault.tokenize(m["first_name"], TokenKind.NAME),
                vault.tokenize(m["last_name"], TokenKind.NAME),
                vault.tokenize(m["dob"], TokenKind.DOB),
                vault.tokenize(m["ssn"], TokenKind.SSN),
                vault.tokenize(address, TokenKind.ADDRESS),
                vault.tokenize(m["phone"], TokenKind.PHONE),
                vault.tokenize(m["email"], TokenKind.EMAIL),
            )
        )

    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("DROP TABLE IF EXISTS members")
            conn.execute(SCHEMA)
            conn.executemany(f"INSERT INTO members VALUES ({', '.join('?' * 17)})", rows)
    finally:
        conn.close()
    return len(rows)
