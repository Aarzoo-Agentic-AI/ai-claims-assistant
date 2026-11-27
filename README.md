# AI Claims Assistant

An AI agent that helps claims adjusters review healthcare claims. It gathers claim, member and policy evidence and drafts a recommendation with policy citations. A human makes every final decision.

> ⚠️ **Proof of concept.** Uses synthetic data only. Not certified HIPAA-compliant. Do not use with real PHI.

**Stack:** LangGraph · FastAPI · Next.js · ChromaDB · LangSmith · Groq (switchable to OpenAI or Claude)

## Layout

| Folder | Purpose |
|---|---|
| `services/claims-api` | Mock Claims API (:8001) |
| `services/customer-api` | Mock Customer API (:8002) |
| `services/policy-rag` | Policy RAG over ChromaDB (:8003) |
| `orchestrator` | LangGraph agent and gateway API (:8000) |
| `workbench` | Next.js adjuster UI (:3000) |
| `shared/sanitization` | PII/PHI detection and redaction |
| `shared/tokenization` | Token vault for identifiers |
| `shared/guardrails` | Prompt-injection filter, RBAC, audit |
| `data` | Synthetic seed data; generated stores in `data/local` |
| `evals` | Golden dataset and LangSmith evaluators |
| `docs` | Architecture, compliance, model card |

## Quick start

```powershell
uv sync
copy .env.example .env   # then fill in your keys (step 1 below)
uv run pytest            # run tests
```

## Local setup and run

Everything runs locally. Generated files go to `data/local/`, which is gitignored.

### 1. Set the keys in `.env`

```powershell
# TOKEN_VAULT_KEY: encrypts PII in the token vault
uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

# JWT_SECRET: signs dev login tokens (at least 32 characters)
uv run python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Paste each value into `.env`. Never commit `.env` and never share the keys.

> **Changing `TOKEN_VAULT_KEY` later** changes every token, and the old vault can no longer be decrypted. Reset with step 6.

### 2. Build the local data

```powershell
uv run python -m policy_rag.prepare    # policy PDFs -> data/local/policy_chunks.jsonl (guarded ingestion)
uv run python scripts/seed_db.py       # members -> data/local/customer.db + token_vault.db
```

`seed_db.py` is safe to re-run: the same member always gets the same token. `data/seed/*.json` is already committed. Only run `uv run python scripts/generate_seed.py` if you change the generator.

### 3. Start the Customer API (port 8002)

```powershell
uv run uvicorn customer_api.main:app --port 8002 --reload
```

The Claims API (:8001), Policy RAG (:8003) and orchestrator (:8000) are added in later steps (see [PLAN.md](PLAN.md)).

### 4. Get a login token and a member token

**Login token (JWT).** Valid for 60 minutes; add `--ttl 480` for longer.

```powershell
uv run python scripts/dev_token.py agent claims_agent   # what the AI agent uses
uv run python scripts/dev_token.py alice adjuster       # a human adjuster (can call /pii)
```

Roles: `claims_agent`, `adjuster`, `senior_adjuster`, `clinical_reviewer`, `auditor`.

**Member token.** The APIs take a member's `MBR-` token, never the plain member ID. Tokens depend on your `TOKEN_VAULT_KEY`, so they differ per machine.

```powershell
uv run python scripts/member_tokens.py            # all 12 members
uv run python scripts/member_tokens.py M-100008   # one member
```

### 5. Call the API

1. Open Swagger at http://localhost:8002/docs.
2. Click **Authorize** and paste the login token (without the `Bearer` prefix).
3. Try these:

| Request | Token role | Expect |
|---|---|---|
| `GET /members/{member_token}` | `claims_agent` | plan, eligibility, deductible and OOP; no name, SSN or address |
| `GET /members/{M-100008 token}/eligibility?date=2026-07-15` | `claims_agent` | `eligible: false`, `reason: coverage_ended` |
| `GET /members/{member_token}/pii` + header `X-Purpose-Of-Use: payment` | `adjuster` | name, DOB, address, phone, email (never SSN); logged to `data/local/audit/customer_api.jsonl` |
| same `/pii` call | `claims_agent` | `403`: the agent can never see PII (also logged) |
| `GET /members/M-100001` | any | `404`: plain member IDs are not accepted |

With curl:

```powershell
$jwt = uv run python scripts/dev_token.py agent claims_agent
curl.exe -H "Authorization: Bearer $jwt" http://localhost:8002/members/MBR-xxxxxxxxxxxx
```

### 6. Look at or reset the local databases

**To look at a database (read-only):**
- **VS Code:** install the **SQLite Viewer** extension (Florian Klampfer), then click the `.db` file.
- **Desktop:** use [DB Browser for SQLite](https://sqlitebrowser.org) and tick **Read Only** when opening.
- **Terminal:**
  ```powershell
  uv run python -c "import sqlite3; c=sqlite3.connect('file:data/local/customer.db?mode=ro', uri=True); [print(r) for r in c.execute('select member_token, plan_id, first_name_token, ssn_token from members')]"
  ```

**What's in them:**
- `customer.db` has plan and benefit data in plain text, and only tokens (`NAM-…`, `SSN-…`, `ADR-…`) for identity fields.
- `token_vault.db` holds encrypted ciphertext. The only way to read a value is the audited `/pii` route.

**To reset** (stop the API first):

```powershell
Remove-Item data/local/customer.db, data/local/token_vault.db
uv run python scripts/seed_db.py
```

### Troubleshooting

| Message | Fix |
|---|---|
| `TOKEN_VAULT_KEY is not set` | Add it to `.env` (step 1) |
| `JWT_SECRET must be set to at least 32 characters` | Add or lengthen it in `.env` (step 1) |
| `customer.db not found. Run: uv run python scripts/seed_db.py` | Run step 2 |
| `401 invalid token` | Token expired, or minted with a different `JWT_SECRET`; mint a new one |
| `404 member not found` | Use the `MBR-` token from `member_tokens.py`, not `M-1000xx` |
| `could not decrypt value: wrong TOKEN_VAULT_KEY?` | The key changed after seeding; reset (step 6) |
