# AI Claims Assistant

An AI agent that helps claims adjusters review healthcare claims. It gathers claim, member and policy evidence and drafts a recommendation with policy citations. A human makes every final decision.

> ⚠️ **Proof of concept.** Uses synthetic data only. Not certified HIPAA-compliant. Do not use with real PHI.

**Stack:** LangGraph · FastAPI · Streamlit · ChromaDB · LangSmith · Groq (switchable to OpenAI or Claude)

## Layout

| Folder | Purpose |
|---|---|
| `services/claims-api` | Mock Claims API (:8001) |
| `services/customer-api` | Mock Customer API (:8002) |
| `services/policy-rag` | Policy RAG over ChromaDB (:8003) |
| `orchestrator` | LangGraph agent and gateway API (:8000) |
| `workbench` | Streamlit adjuster UI (:8501) |
| `shared/sanitization` | PII/PHI detection and redaction |
| `shared/tokenization` | Token vault for identifiers |
| `shared/guardrails` | Prompt-injection filter, RBAC, audit |
| `data` | Synthetic seed data; generated stores in `data/local` |
| `evals` | Evals: the answer key as a dataset, evaluators, a sandboxed runner, LangSmith upload (results in `docs/results.md`) |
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

# AUDIT_KEY: signs the audit log's hash chain (at least 32 characters)
uv run python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Paste each value into `.env`. Never commit `.env` and never share the keys.

> **Changing `TOKEN_VAULT_KEY` later** changes every token, and the old vault can no longer be decrypted. Reset with step 6.
>
> **Changing `AUDIT_KEY` later** makes every existing audit row fail verification. Keep the key with the log, or start a new log (step 6).

### 2. Build the local data

```powershell
uv run python -m policy_rag.prepare    # policy PDFs -> data/local/policy_chunks.jsonl (guarded ingestion)
uv run python -m policy_rag.index      # guarded chunks -> data/local/chroma (local embeddings)
uv run python scripts/seed_db.py       # members -> customer.db; claims, providers, PAs -> claims.db; vault -> token_vault.db
```

Expected output:

```
customer.db: 12 members -> data\local\customer.db
claims.db:   10 providers, 9 prior_auths, 49 claims, 1 notes_injection_flagged, 1 notes_pii_redacted -> data\local\claims.db
```

`policy_rag.index` prints `indexed 136 chunks (136 added, …)` the first time and `(0 added, 0 replaced, 136 unchanged, …)` after that. The first run downloads the embedding model once (about 80 MB, to `~/.cache/chroma`); after that everything runs offline.

`seed_db.py` is safe to re-run: the same member always gets the same token. `data/seed/*.json` is already committed. Only run `uv run python scripts/generate_seed.py` if you change the generator.

### 3. Start the APIs (one terminal each)

```powershell
uv run uvicorn claims_api.main:app   --port 8001 --reload   # Claims API
uv run uvicorn customer_api.main:app --port 8002 --reload   # Customer API
uv run uvicorn policy_rag.main:app   --port 8003 --reload   # Policy RAG search (needs the index from step 2)
```

Then the orchestrator API (Step 2.8), in a fourth terminal:

```powershell
uv run uvicorn orchestrator.main:app --port 8000 --reload   # Orchestrator API, Swagger at http://localhost:8000/docs
```

It needs `JWT_SECRET`, `AUDIT_KEY` and `DEV_LOGIN=true` in `.env`. In Swagger: `POST /auth/login` with `{"username": "alice"}` (or `bob`; `sam` senior adjuster, `carol` clinical reviewer, `ada` auditor), copy `access_token`, click **Authorize**, then `POST /agent/run/CLM-2026-1012`, poll `GET /agent/{thread_id}` until `awaiting_decision`, decide with `POST /agent/{thread_id}/resume`, and log in as `ada` for `GET /audit?claim_id=CLM-2026-1012`. Or use the workbench (step 3e).

### 3e. Start the workbench (Day 3)

With the orchestrator running (`DEV_LOGIN=true`), in a fifth terminal:

```powershell
uv run streamlit run workbench/app.py   # http://localhost:8501
```

Sign in as a demo user. The workbench calls the orchestrator from its server, so your browser never holds the token. Refreshing the page signs you out; so do 30 minutes after sign-in and 15 minutes without activity. See [workbench/README.md](workbench/README.md).

### 3f. Run the evals (Day 3)

No servers needed: the evals start the three services in-process on a fresh copy of the seed data, with throwaway keys, so `data/local` is never touched. It needs the policy index (step 2).

```powershell
uv run python evals/run_evals.py run --scripted   # dry run: no LLM, no tokens (an approve-all baseline)
uv run python evals/run_evals.py run              # 6-claim smoke set on the LLM in .env (~150k Groq tokens)
uv run python evals/run_evals.py run --all        # all 32; on Groq's free tier, run it again on later days to continue
uv run python evals/run_evals.py report           # score the saved runs -> docs/results.md (no LLM)
uv run python evals/run_evals.py upload --experiment groq-openai-gpt-oss-120b-v1   # LangSmith (no LLM)
```

`upload` needs `LANGSMITH_EVAL_API_KEY`, a LangSmith key that can create datasets. Keep `LANGSMITH_API_KEY` write-only for tracing. See [evals/README.md](evals/README.md).

### 3b. Check the LLM (Day 2)

Set `GROQ_API_KEY` in `.env` (free at console.groq.com) and `LLM_MODEL=openai/gpt-oss-120b`. Optionally set `LANGSMITH_API_KEY`, using a write-only tracing key.

```powershell
uv run python scripts/llm_smoke.py
```

It prints Groq's reply, and shows that a message containing a fake SSN is **blocked before sending**. With LangSmith configured, the run appears in the `ai-claims-assistant` project with PII redacted. See [orchestrator/README.md](orchestrator/README.md).

### 3c. Check the agent tools (Day 2)

With the three services running (step 3):

```powershell
uv run python scripts/tools_smoke.py CLM-2026-1012 --query "MRI prior authorization"
```

It calls `getClaim`, `getCustomer`, `getClaimHistory` and `searchPolicy` the way the agent will (no LLM) and prints what each returns: no prior auth on file, Bronze plan, eligible, no history, and `PRIOR-AUTH-LIST-2026 §2.1` first. Try `CLM-2026-1028` to see injected notes flagged and wrapped as untrusted data.

### 3d. Run the agent (Day 2)

With the three services running and `GROQ_API_KEY` set:

```powershell
uv run python scripts/run_agent.py            # CLM-2026-1001, 1012, 1016
```

For each claim it prints the tools called, the recommendation (decision, confidence, checks, citations, flags, and any escalation rule that changed the agent's answer) and token use, with the answer key's expected result for comparison. Try `CLM-2026-1028 CLM-2026-1031` for the injection and PHI-in-notes cases. Every recommendation is `PENDING_REVIEW`; no claim is changed. With LangSmith configured, each review is one trace named `review CLM-…`, PII redacted. On Groq's free tier a review takes 1.5 to 3.5 minutes.

**Decide as a human (Step 2.6).** Add `--pause` to save the run for a reviewer; it prints a `thread_id`. Then:

```powershell
uv run python scripts/decide.py <thread_id>                                        # what is waiting
uv run python scripts/decide.py <thread_id> DENY "No PA on file." --as bob --role adjuster
```

This is the only way a claim changes: claims-api checks the reviewer's own token (never the agent's), requires `senior_adjuster` for high-dollar claims such as CLM-2026-1029, and audits every attempt. A refused decision leaves the review waiting. Paused runs are kept in `data/local/checkpoints.db`. `uv run python scripts/verify_audit.py --claim <claim_id>` then shows the analysis, the status change and the decision in the audit log.

### 4. Get a login token and a member token

**Login token (JWT).** Valid for 60 minutes; add `--ttl 480` for longer.

```powershell
uv run python scripts/dev_token.py agent claims_agent   # what the AI agent uses
uv run python scripts/dev_token.py alice adjuster       # a human adjuster (can call /pii and decide claims)
uv run python scripts/dev_token.py sam senior_adjuster  # needed to decide claims over $10,000
```

Roles: `claims_agent`, `adjuster`, `senior_adjuster`, `clinical_reviewer`, `auditor`.

**Member token.** The APIs take a member's `MBR-` token, never the plain member ID. Tokens depend on your `TOKEN_VAULT_KEY`, so they differ per machine.

```powershell
uv run python scripts/member_tokens.py            # all 12 members
uv run python scripts/member_tokens.py M-100008   # one member
```

### 5. Call the APIs

1. Open Swagger: Claims API at http://localhost:8001/docs, Customer API at http://localhost:8002/docs, Policy RAG at http://localhost:8003/docs.
2. Click **Authorize** and paste the login token (without the `Bearer` prefix).
3. Try these:

**Claims API (:8001)**. Claim IDs are plain (`CLM-2026-1001` to `CLM-2026-1032` in the review queue); only member IDs are tokenized.

| Request | Token role | Expect |
|---|---|---|
| `GET /claims?status=SUBMITTED` | `claims_agent` | 32 claims in the review queue, no notes or diagnoses |
| `GET /claims/CLM-2026-1015` | `claims_agent` | `prior_auth.found: false` (PA-19999 not on file) |
| `GET /claims/CLM-2026-1028` | `claims_agent` | `notes_flags.injection_flagged: true` |
| `GET /claims/CLM-2026-1031` | `claims_agent` | notes with name, SSN, phone and DOB replaced by `NAM-`/`SSN-`/`PHN-`/`DOB-` tokens |
| `GET /members/{M-100006 token}/claims?as_of=2026-10-01&exclude=CLM-2026-1016` | `claims_agent` | history including paid `CLM-2026-0901`, the duplicate of 1016 |
| `PATCH /claims/CLM-2026-1001/status` body `{"decision":"APPROVED","reason":"Meets policy."}` | `claims_agent` | `403`: the agent can never decide |
| same `PATCH` | `adjuster` | `200`; a second decision on the same claim → `409` |
| `PATCH /claims/CLM-2026-1029/status` ($48,000) | `adjuster` → `403`, `senior_adjuster` → `200` | high-dollar needs a senior adjuster |

Decisions change `claims.db`. Re-run `seed_db.py` to reset the queue.

**Policy RAG (:8003)**

| Request | Token role | Expect |
|---|---|---|
| `POST /search` body `{"query":"prior authorization MRI","plan_id":"GOLD-PPO-2026","k":5}` | `claims_agent` | `PRIOR-AUTH-LIST-2026 §2.1` or `GOLD-PPO-EOC-2026 §7.4` first |
| `POST /search` body `{"query":"out-of-network providers","plan_id":"BRONZE-EPO-2026"}` | `claims_agent` | Bronze EOC §4.2 first; never a Gold or Silver EOC chunk |
| same search with `"service_date":"2025-06-01"` | `claims_agent` | no results: the 2026 policies weren't in effect |
| `GET /chunks/MP-RAD-001::4.1::0` | `claims_agent` | the cited section (one study per 12 months) |
| `POST /search` body `{"query":"timely filing","tenant_id":"other"}` | any | `422`: the tenant comes from config, never the request |

**Customer API (:8002)**

| Request | Token role | Expect |
|---|---|---|
| `GET /members/{member_token}` | `claims_agent` | plan, eligibility, deductible and OOP; no name, SSN or address |
| `GET /members/{M-100008 token}/eligibility?date=2026-07-15` | `claims_agent` | `eligible: false`, `reason: coverage_ended` |
| `GET /members/{member_token}/pii` + header `X-Purpose-Of-Use: payment` | `adjuster` | name, DOB, address, phone, email (never SSN); logged to the audit log (`data/local/audit.db`) |
| same `/pii` call | `claims_agent` | `403`: the agent can never see PII (also logged) |
| `GET /members/M-100001` | any | `404`: plain member IDs are not accepted |

With curl:

```powershell
$jwt = uv run python scripts/dev_token.py agent claims_agent
curl.exe -H "Authorization: Bearer $jwt" http://localhost:8002/members/MBR-xxxxxxxxxxxx
curl.exe -H "Authorization: Bearer $jwt" http://localhost:8001/claims/CLM-2026-1015

$adj = uv run python scripts/dev_token.py alice adjuster
curl.exe -X PATCH -H "Authorization: Bearer $adj" -H "Content-Type: application/json" `
  -d '{\"decision\":\"APPROVED\",\"reason\":\"Meets policy.\"}' http://localhost:8001/claims/CLM-2026-1001/status
```

**Audit log** (Step 2.7): one append-only, hash-chained table in `data/local/audit.db` for all three services and the orchestrator: every read, search, PII access, analysis and decision attempt, never PII values. To see a claim's trail and check that nothing was changed:

```powershell
uv run python scripts/verify_audit.py --claim CLM-2026-1001   # timeline, then "chain OK" or "BROKEN at row N"
```

Keep the printed `head` (`seq:hash`) somewhere else and pass it back with `--expect-head` later: that also catches rows removed from the end.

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
Remove-Item data/local/customer.db, data/local/claims.db, data/local/token_vault.db
uv run python scripts/seed_db.py

# Paused reviews and the audit log (local POC only: a real audit log is never deleted)
Remove-Item data/local/checkpoints.db, data/local/audit.db

# Policy index (rebuild from the PDFs)
Remove-Item -Recurse data/local/chroma
uv run python -m policy_rag.prepare; uv run python -m policy_rag.index
```

### Troubleshooting

| Message | Fix |
|---|---|
| `TOKEN_VAULT_KEY is not set` | Add it to `.env` (step 1) |
| `JWT_SECRET must be set to at least 32 characters` | Add or lengthen it in `.env` (step 1) |
| `AUDIT_KEY must be set to at least 32 characters` | Add it to `.env` (step 1) |
| `POST /auth/login` returns 404 | Set `DEV_LOGIN=true` in `.env` and restart the orchestrator |
| `GET /agent/{id}` says `failed` with `llm_not_configured` | Set `GROQ_API_KEY` (or your provider's key) in `.env` and restart |
| `POST /agent/run/…` returns 409 | A review of that claim is already running; poll it with `GET /agent/{thread_id}` |
| `verify_audit.py`: `BROKEN at row 1: contents changed` on an untouched log | `AUDIT_KEY` changed since the rows were written; restore it, or start a new log (step 6) |
| `503 audit unavailable` | The audit database can't be written (path, permissions, disk); nothing is returned or changed until it can |
| `customer.db not found` / `claims.db not found` | Run `seed_db.py` (step 2) |
| `policy_chunks.jsonl … not found. Run: uv run python -m policy_rag.prepare` | Run `prepare` before `index` (step 2) |
| Policy RAG won't start: `no policy index for tenant …` | Run `policy_rag.prepare` then `policy_rag.index` (step 2) |
| `index … skipped <id>: integrity_check_failed` | The chunk file was edited after ingestion; re-run `policy_rag.prepare` |
| `403 high-dollar claim: a senior adjuster must decide` | Use a `senior_adjuster` token for claims over $10,000 |
| `409 cannot change status from APPROVED to …` | Decisions are final; re-run `seed_db.py` to reset the queue |
| `model ... does not exist or you do not have access to it` | The hosted model was retired; set `LLM_MODEL` (Groq: `openai/gpt-oss-120b`) |
| `GROQ_API_KEY is not set` | Add it to `.env` |
| `401 invalid token` | Token expired, or minted with a different `JWT_SECRET`; mint a new one |
| `404 member not found` | Use the `MBR-` token from `member_tokens.py`, not `M-1000xx` |
| `could not decrypt value: wrong TOKEN_VAULT_KEY?` | The key changed after seeding; reset (step 6) |
