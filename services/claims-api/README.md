# claims-api

Mock Claims API: claims, claim history and human decisions. FastAPI on port 8001.

**The agent can read claims, but only a human can change a claim's status.**

## Run

```powershell
# .env needs TOKEN_VAULT_KEY and JWT_SECRET (see .env.example)
uv run python scripts/seed_db.py                          # builds claims.db (and customer.db)
uv run uvicorn claims_api.main:app --port 8001 --reload
uv run python scripts/dev_token.py agent claims_agent     # paste into Swagger "Authorize"
```

Swagger: http://localhost:8001/docs

## Endpoints

| Endpoint | Roles | Returns |
|---|---|---|
| `GET /health` | none | `{"status": "ok"}` |
| `GET /claims?status=&limit=` | `claims_agent`, `adjuster`, `senior_adjuster`, `clinical_reviewer`, `auditor` | work queue: ID, member token, dates, CPT, amount, status, `high_dollar`, `notes_injection_flagged` (no notes, no diagnoses) |
| `GET /claims/{id}` | same | the full claim (below). Used by the agent's `getClaim` tool |
| `GET /members/{token}/claims?as_of=&days=365&exclude=` | same | prior claims in the window ending on `as_of` (normally the claim's date of service), newest first, at most 50, with `truncated`. Used by `getClaimHistory` |
| `PATCH /claims/{id}/status` | `adjuster`, `senior_adjuster` only | records a human decision (below) |

### `GET /claims/{id}`

```json
{
  "claim_id": "CLM-2026-1015", "member_token": "MBR-…", "service_date": "2026-11-03",
  "cpt_code": "73721", "modifiers": [], "icd10_codes": ["M23.91"], "billed_amount": 1300.0,
  "high_dollar": false,
  "provider": {"provider_id": "P3", "name": "Riverbend Imaging Center",
               "specialty": "Diagnostic Imaging Facility", "npi": "1940473444",
               "in_network_plans": ["BRONZE-EPO-2026", "GOLD-PPO-2026", "SILVER-PPO-2026"]},
  "prior_auth": {"auth_number": "PA-19999", "found": false, …},
  "notes": "Knee pain after twisting injury, positive McMurray test.",
  "notes_flags": {"injection_flagged": false, "injection_rules": [], "pii_redacted": 0},
  "status": "SUBMITTED", "status_history": []
}
```

- **Provider and prior auth are included**, so the agent needs no extra tools.
  - The agent compares `in_network_plans` with the member's `plan_id` from customer-api.
  - A PA number that isn't on file returns `found: false`.
  - A PA that belongs to another member returns `member_matches: false`, with no details.
- **`notes` is untrusted free text.** PII was replaced by vault tokens at intake, and `notes_flags` gives the injection scan result. The orchestrator must still wrap the notes as untrusted data.

### `PATCH /claims/{id}/status`

```json
{"decision": "APPROVED", "reason": "PA valid, in network, within timely filing.", "recommendation_id": "rec-123"}
```

| Rule | Response |
|---|---|
| The reviewer is the JWT's subject. A body field naming a reviewer is rejected | 422 |
| `claims_agent` (or any non-adjuster role) | 403 |
| Billed amount over `HIGH_DOLLAR_THRESHOLD` ($10,000) without `senior_adjuster` | 403 |
| Only `SUBMITTED` → `APPROVED`/`DENIED`/`PENDED` and `PENDED` → `APPROVED`/`DENIED` | 409 otherwise |
| Someone else changed the status first (optimistic check) | 409 |
| The audit write fails, so the change is rolled back | 503 |

On success, the change is written to `status_history` (reviewer, roles, reason with PII redacted, recommendation ID, time) and the audit log, in the same transaction.

## Controls

| Control | How |
|---|---|
| **No plain IDs or PII at rest** | Member IDs are `MBR-` tokens, the same as customer-api, so the two services join without sharing IDs. PII in the notes is tokenized at intake, using patterns plus every member's known values. |
| **Untrusted notes** | Scanned for prompt injection at intake and flagged. The text is never executed or obeyed; the orchestrator wraps it in `<untrusted_data>`. |
| **Minimum necessary** | Fixed response models (`extra="forbid"`). The work queue has no notes or diagnoses; history has no notes. |
| **Human-only decisions** | Role check plus senior review for high-dollar claims, enforced in the API rather than only flagged in the UI. Only allowed status changes are accepted. |
| **Audit, fail closed** | Reads and every decision attempt (granted or denied) go to the shared, hash-chained audit log (`AUDIT_DB`, default `data/local/audit.db`; see [guardrails](../../shared/guardrails/README.md#audit-log)). If the audit write fails, no data is returned and no status changes. |
| **Least privilege on data** | Reads use a read-only SQLite connection; only the decision route writes. |
| **No enumeration** | Unknown and malformed IDs return 404. |

## Tests

`uv run pytest services/claims-api` covers:
- seed counts and notes screening
- no plain PII or member IDs in the database or in any response, checked against all members' real values
- member tokens joining with customer.db
- prior auth found and not found
- duplicate-check history (CLM-2026-1016 vs paid CLM-2026-0901), plus the window and ordering
- 401 and 404 handling, and audited reads
- every status-update rule, including fail closed

---

## Production

| Area | POC | Production |
|---|---|---|
| **Source** | Seed JSON → SQLite | The claims adjudication system (X12 837 intake, or a FHIR `Claim`/`ExplanationOfBenefit` API), through a service account |
| **Notes and attachments** | Regex and known-values PII detection, regex injection scan | Layered PHI detection (see `shared/sanitization`), an injection classifier, attachment OCR and malware scanning. Keep the original in a restricted store for authorized human review. |
| **Decisions** | Status column + history table | The decision is a work item in the adjudication system, with separation of duties, reason codes (CARC/RARC), and member and provider notices (adverse-determination letters, appeal rights) |
| **Thresholds** | One dollar threshold | Configurable authority limits per role or person, dual approval, and clinical review routing for medical-necessity denials (EOC §9.2) |
| **Audit** | Local JSONL | Central tamper-evident audit (Step 2.7), retained 6 years, with alerts on unusual access |
| **Identity** | Dev JWT | OIDC with IdP-issued tokens. The orchestrator forwards the reviewer's own token (on-behalf-of) for decisions, so the agent's identity never has write access. |

Compliance mapping:
- **HIPAA:** minimum necessary §164.502(b), access control §164.312(a), audit controls §164.312(b), integrity §164.312(c)
- **NIST SP 800-53:** AC-3, AC-5 (separation of duties), AC-6, AU-2, AU-9, SI-10
- **NIST AI RMF:** Manage (human oversight)
- **OWASP LLM:** LLM01 (prompt injection), LLM06 (excessive agency)
