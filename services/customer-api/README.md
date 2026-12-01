# customer-api

Mock Customer API: members and eligibility. FastAPI on port 8002.

**The agent gets plan and benefit data only, never identity.** Names, DOB, SSN, address, phone and email are never returned on the agent's routes.

## Run

```powershell
# .env needs TOKEN_VAULT_KEY and JWT_SECRET (see .env.example)
uv run python scripts/seed_db.py                            # data/local/customer.db + token vault
uv run uvicorn customer_api.main:app --port 8002 --reload
uv run python scripts/dev_token.py alice adjuster           # paste into Swagger "Authorize"
```

Swagger: http://localhost:8002/docs

## Endpoints

| Endpoint | Roles | Returns |
|---|---|---|
| `GET /health` | none | `{"status": "ok"}` |
| `GET /members/{member_token}` | `claims_agent`, `adjuster`, `senior_adjuster`, `clinical_reviewer`, `auditor` | plan ID, group, relationship, eligibility window, deductible and out-of-pocket (limit, met, remaining) |
| `GET /members/{member_token}/eligibility?date=YYYY-MM-DD` | same | `eligible`, plus `reason`: `active`, `before_coverage_start` or `coverage_ended` |
| `GET /members/{member_token}/pii` | `adjuster`, `senior_adjuster` only | name, DOB, address, phone, email (**never the SSN**). Requires the header `X-Purpose-Of-Use: payment` or `member_contact`. Audited, with `Cache-Control: no-store` |

```json
GET /members/MBR-2af4606737e4
{"member_token": "MBR-2af4606737e4", "plan_id": "SILVER-PPO-2026", "group_number": "GRP-TEST-0001",
 "relationship": "self", "eligibility_start": "2026-01-01", "eligibility_end": "2026-06-30",
 "deductible_in_network": 3000.0, "deductible_met": 1350.0, "deductible_remaining": 1650.0,
 "oop_max_in_network": 8000.0, "oop_met": 1400.0, "oop_remaining": 6600.0}
```

## Controls

| Control | How |
|---|---|
| **No plain PII at rest** | `customer.db` holds vault tokens only. The member ID is replaced by its `MBR-` token, and every PII field is a token. The values are Fernet-encrypted in the token vault. |
| **Minimum necessary** | Each route has a fixed response model (`extra="forbid"`) and selects only the columns it needs. The agent's routes don't read the PII token columns at all. No route reads the SSN token. |
| **Authentication** | Bearer JWT (HS256, `JWT_SECRET`), with signature, issuer and expiry checked. Unknown roles in a token are dropped. The service won't start without a 32+ character secret. |
| **Authorization** | Role check per route. The agent (`claims_agent`) can never call `/pii`. |
| **Purpose of use** | `/pii` requires an allowed `X-Purpose-Of-Use`. |
| **Audit, fail closed** | Every `/pii` request (granted or denied) is written to the shared, hash-chained audit log (`AUDIT_DB`, default `data/local/audit.db`), plus one `detokenize` record per decrypted field. If the record can't be written, no PII is returned (503). Records hold tokens, never values. |
| **No enumeration** | Unknown and malformed tokens both return `404 member not found`. |
| **Read-only data access** | The API opens SQLite with `mode=ro`. |
| **Logs** | Access logs show only the member token. |

Member tokens are deterministic, so `scripts/seed_db.py` gives the Claims API (Step 1.5) the same `MBR-` token for each member, and the two services join without sharing member IDs.

## Tests

`uv run pytest services/customer-api` covers:
- no plain PII in the database
- no PII in any agent-route response, for every member
- eligibility before, on and after the coverage dates
- 401, 403 and 404 handling, and SQL-injection-style tokens
- `/pii` role and purpose rules
- audit records, including that they hold no PII
- fail-closed behavior when the audit log can't be written

The PII tests run the sanitizer with every seed member's real values loaded as known values.

---

## Production

| Area | POC | Production |
|---|---|---|
| **Source of truth** | Seed JSON → SQLite | The member/eligibility system of record (or a FHIR `Patient`/`Coverage` API), read through a service account |
| **Identity** | HS256 dev JWT | OIDC from the identity provider, RS256/ES256 checked against the JWKS. Service-to-service via mTLS or workload identity. Short-lived tokens. |
| **Authorization** | Role list per route | Central policy (OPA/Cedar) with ABAC: tenant, assigned work queue, and whether this adjuster owns a claim for this member |
| **PII access** | Purpose header | Purpose bound to an open claim the user is assigned to. Break-the-glass flow with justification. Alerts on unusual access volume. |
| **Audit** | Local JSONL | Central, append-only, tamper-evident audit store (WORM / hash-chained, Step 2.7), retained 6 years (HIPAA §164.316) and reviewed regularly (§164.308(a)(1)(ii)(D)) |
| **Vault** | Local SQLite + Fernet | Separate vault service with KMS/HSM keys (see `shared/tokenization`) |
| **Eligibility** | Single coverage window | Multiple coverage spans, coordination of benefits, retro-terminations, real-time 270/271 eligibility checks |
| **Transport** | HTTP on localhost | TLS 1.2+ everywhere, private network only, no public ingress |

Compliance mapping:
- **HIPAA:** minimum necessary §164.502(b), access control §164.312(a), audit controls §164.312(b), person or entity authentication §164.312(d)
- **NIST SP 800-53:** AC-3, AC-6, AU-2, AU-9, IA-2, SC-28
