"""Load claims, providers and prior authorizations into claims.db.

- member_id becomes the member's MBR- token (the same token customer-api uses).
- Claim notes are untrusted free text. PII in them is replaced by vault tokens
  (pattern detection plus every member's known values), and they are scanned
  for prompt injection. The scan result is stored as a flag; the text is kept
  so the orchestrator can wrap it as untrusted data and escalate.
- The answer key (scenarios.json) is never loaded.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Iterable

from guardrails import scan_injection
from sanitization import EntityType, PiiDetector, RedactionMode, Sanitizer
from tokenization import TokenKind, TokenVault

from .db import SCHEMA, TABLES


def notes_sanitizer(members: Iterable[dict], vault: TokenVault) -> Sanitizer:
    """Token-mode sanitizer that also knows every member's own PII values."""
    det = PiiDetector()
    members = list(members)
    dobs = [m["dob"] for m in members] + [date.fromisoformat(m["dob"]).strftime("%m/%d/%Y") for m in members]
    det.add_known_values(EntityType.PERSON_NAME, [m["first_name"] for m in members] + [m["last_name"] for m in members])
    det.add_known_values(EntityType.SSN, [m["ssn"] for m in members])
    det.add_known_values(EntityType.DOB, dobs)
    det.add_known_values(EntityType.PHONE, [m["phone"] for m in members])
    det.add_known_values(EntityType.EMAIL, [m["email"] for m in members])
    det.add_known_values(EntityType.STREET_ADDRESS, [m["address"]["street"] for m in members])
    det.add_known_values(EntityType.MEMBER_ID, [m["member_id"] for m in members])
    return Sanitizer(
        det,
        mode=RedactionMode.TOKEN,
        tokenizer=lambda value, et: vault.tokenize(value, TokenKind.from_entity(et)),
    )


def seed_claims(
    claims: Iterable[dict],
    providers: Iterable[dict],
    prior_auths: Iterable[dict],
    members: Iterable[dict],
    db_path: str | Path,
    vault: TokenVault,
) -> dict[str, int]:
    """(Re)build claims.db. Idempotent. Returns counts only (safe to print)."""
    members = list(members)
    sanitizer = notes_sanitizer(members, vault)
    mbr = lambda member_id: vault.tokenize(member_id, TokenKind.MEMBER_ID)  # noqa: E731

    provider_rows = [
        (p["provider_id"], p["name"], p["npi"], p["specialty"], json.dumps(sorted(p["in_network_plans"])))
        for p in providers
    ]
    pa_rows = [
        (a["auth_number"], mbr(a["member_id"]), json.dumps(a["cpt_codes"]), a["units"],
         a["start_date"], a["end_date"], a["status"], a.get("decision_date"))
        for a in prior_auths
    ]
    claim_rows, flagged, redacted = [], 0, 0
    for c in claims:
        notes = c.get("notes") or ""
        clean = sanitizer.sanitize_text(notes)
        inj = scan_injection(notes)
        flagged += inj.flagged
        redacted += bool(clean.findings)
        claim_rows.append((
            c["claim_id"], c["claim_type"], c["frequency_code"], c.get("original_claim_id"), mbr(c["member_id"]),
            c["billing_provider_id"], c["billing_provider_npi"], c["service_date"], c["received_date"],
            c["place_of_service"], c["cpt_code"], json.dumps(c["modifiers"]), c["units"],
            json.dumps(c["icd10_codes"]), c["billed_amount"], c.get("prior_auth_number"),
            clean.text, int(inj.flagged), json.dumps(inj.rules), len(clean.findings),
            c["status"], c.get("adjudicated_date"),
        ))

    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            for t in TABLES:
                conn.execute(f"DROP TABLE IF EXISTS {t}")
            for stmt in SCHEMA.split(";"):
                if stmt.strip():
                    conn.execute(stmt)
            conn.executemany("INSERT INTO providers VALUES (?, ?, ?, ?, ?)", provider_rows)
            conn.executemany("INSERT INTO prior_auths VALUES (?, ?, ?, ?, ?, ?, ?, ?)", pa_rows)
            conn.executemany(f"INSERT INTO claims VALUES ({', '.join('?' * 22)})", claim_rows)
    finally:
        conn.close()
    return {
        "providers": len(provider_rows),
        "prior_auths": len(pa_rows),
        "claims": len(claim_rows),
        "notes_injection_flagged": flagged,
        "notes_pii_redacted": redacted,
    }
