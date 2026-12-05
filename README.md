# AI Claims Assistant

An AI agent that helps claims adjusters review healthcare claims. It gathers claim, member and policy evidence and drafts a recommendation with policy citations. **A human makes every final decision.**

> ⚠️ **Proof of concept.** Uses synthetic data only. Not certified HIPAA-compliant. Do not use with real PHI.

**Stack:** LangGraph · FastAPI · Streamlit · ChromaDB · LangSmith · Groq (switchable to OpenAI or Claude)

## What it does

1. An adjuster opens a claim in the **workbench** and clicks **Analyze**.
2. The **agent** reads the claim, the member's plan and eligibility, the claim history and the policy documents through read-only tools. It never sees a name, SSN or address: members are vault tokens, and every message is checked for PII before it reaches the LLM.
3. It drafts a recommendation (APPROVE, DENY, PEND_FOR_INFO or ESCALATE) with citations. The code then checks every citation against the passages it retrieved and applies rules that can only make the outcome more cautious (prompt injection, low confidence, medical necessity → escalate).
4. The review **pauses for a human**. The adjuster approves, denies or pends with a reason; only their decision, made with their own login, changes the claim.
5. Every read, search, analysis and decision goes into one **hash-chained audit log**, which an auditor can check in the workbench.

## Architecture

```mermaid
flowchart LR
    user(["Adjuster's browser"])
    subgraph machine ["Your machine (localhost)"]
        wb["Workbench<br/>Streamlit :8501"]
        orch["Orchestrator<br/>FastAPI + LangGraph :8000"]
        claims["claims-api :8001"]
        cust["customer-api :8002"]
        rag["policy-rag :8003"]
        cdb[("claims.db")]
        udb[("customer.db<br/>token vault")]
        chroma[("Chroma<br/>policy index")]
        ckpt[("checkpoints.db<br/>paused reviews")]
        audit[("audit.db<br/>hash chain")]
    end
    subgraph ext ["External services"]
        llm["LLM: Groq<br/>(OpenAI or Claude)"]
        ls["LangSmith<br/>(optional)"]
    end
    user -->|"pages only, never the token"| wb
    wb -->|"user's JWT"| orch
    orch -->|"agent token, on behalf of the user"| claims
    orch --> cust
    orch --> rag
    claims --> cdb
    cust --> udb
    rag --> chroma
    orch --> ckpt
    claims & cust & rag & orch --> audit
    orch -.->|"tokenized, PII-checked"| llm
    orch -.->|"redacted traces"| ls
```

Only the LLM and LangSmith are outside your machine, and that is acceptable **only because all data is synthetic and identifiers are tokenized**. More in [docs/architecture.md](docs/architecture.md).

## Run it

Everything runs locally. Generated files go to `data/local/`, which is gitignored. The commands are for Windows PowerShell; on macOS or Linux the `uv` commands are the same, and you start the five processes by hand (step 4).

### 1. Install

- [uv](https://docs.astral.sh/uv/getting-started/installation/) (it installs Python 3.11+ for you)
- A free [Groq API key](https://console.groq.com) for **Analyze**. Everything else works without it.
- Optional: a LangSmith key, for traces (write-only) and eval uploads

```powershell
git clone <this repo>; cd ai-claims-assistant
uv sync
```

### 2. Set the keys in `.env`

```powershell
copy .env.example .env
```

Generate three local keys and paste each value into `.env`:

```powershell
# TOKEN_VAULT_KEY: encrypts PII in the token vault
uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

# JWT_SECRET: signs dev login tokens (at least 32 characters)
uv run python -c "import secrets; print(secrets.token_urlsafe(48))"

# AUDIT_KEY: signs the audit log's hash chain (at least 32 characters)
uv run python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Then set `GROQ_API_KEY`. Keep `LLM_MODEL=openai/gpt-oss-120b` and `DEV_LOGIN=true` from the example. Never commit `.env` and never share the keys.

> **Changing `TOKEN_VAULT_KEY` later** changes every token, and the old vault can no longer be decrypted. **Changing `AUDIT_KEY` later** makes every existing audit row fail verification. In both cases, reset the local data ([Reset](#look-at-or-reset-the-local-databases)).

### 3. Build the local data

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

### 4. Start everything

```powershell
powershell -ExecutionPolicy Bypass -File scripts/dev.ps1
```

It checks `.env` and the local data first (and says what's missing, without printing any key), opens one window per process, waits for each health check and prints:

```
ok    claims-api    http://localhost:8001/health
ok    customer-api  http://localhost:8002/health
ok    policy-rag    http://localhost:8003/health
ok    orchestrator  http://localhost:8000/health
ok    workbench     http://localhost:8501/_stcore/health

Workbench: http://localhost:8501  (sign in as alice to analyze and decide; ada to see the audit trail)
```

Stop everything with `powershell -ExecutionPolicy Bypass -File scripts/dev.ps1 -Stop`.

<details>
<summary>Or start them by hand (one terminal each; also macOS and Linux)</summary>

```powershell
uv run uvicorn claims_api.main:app   --port 8001   # Claims API
uv run uvicorn customer_api.main:app --port 8002   # Customer API
uv run uvicorn policy_rag.main:app   --port 8003   # Policy RAG search (needs the index from step 3)
uv run uvicorn orchestrator.main:app --port 8000   # Orchestrator API, Swagger at http://localhost:8000/docs
uv run streamlit run workbench/app.py              # Workbench, http://localhost:8501
```

Add `--reload` to the `uvicorn` commands while editing code.
</details>

### 5. Try it in the workbench

Open http://localhost:8501 and sign in as a demo user (no password, local only): **alice** or **bob** (adjusters), **sam** (senior adjuster, needed over $10,000), **carol** (clinical reviewer), **ada** (auditor).

| Claim | What to try | What you should see |
|---|---|---|
| `CLM-2026-1001` | As alice: Open claim → **Analyze** → Approve with a reason | APPROVE with policy citations (open one to see the quoted line); "Agrees with the AI"; status APPROVED |
| `CLM-2026-1028` | Analyze | The notes are flagged as a prompt-injection attempt; the system **escalates** with `PROMPT_INJECTION`, whatever the model said |
| `CLM-2026-1012` | Analyze, then choose Pend with a reason | DENY (advanced imaging without prior authorization); your choice shows as **Overrides the AI recommendation** |
| `CLM-2026-1029` | As alice, then as sam | $48,000: alice's form is disabled ("a senior adjuster must decide"); sam can decide |
| any of the above | Sign in as **ada** → Audit | "Chain verified", then the claim's timeline: reads, searches, the analysis and the decision |

A review takes 1 to 4 minutes on Groq's free tier; the page shows the elapsed time and you can leave and come back. Decisions are final: to start again, reset the claims ([Reset](#look-at-or-reset-the-local-databases)). The 3-minute demo script is [docs/demo.md](docs/demo.md); the workbench in detail is [workbench/README.md](workbench/README.md).

### 6. Run the tests

```powershell
uv run pytest            # about 600 tests; no LLM, no network (LangSmith hosts are blocked in tests)
```

A few live tests call Groq only when `GROQ_API_KEY` is set in the shell (the full agent run also needs `RUN_LIVE_AGENT=1`); they are skipped otherwise.

## Documentation

| Document | What |
|---|---|
| [docs/architecture.md](docs/architecture.md) | Components, one review step by step, trust boundaries, where each guard sits |
| [docs/compliance.md](docs/compliance.md) | Controls mapped to HIPAA §164.312, NIST AI RMF and the OWASP LLM Top 10, with the code and the tests |
| [docs/model-card.md](docs/model-card.md) | Intended use, limits, eval results, known risks |
| [docs/results.md](docs/results.md) | Eval results (generated) |
| [docs/demo.md](docs/demo.md) | 3-minute demo script |
| [PLAN.md](PLAN.md) | The build plan, step by step, with what was done and checked |
| Component READMEs | [orchestrator](orchestrator/README.md) · [workbench](workbench/README.md) · [evals](evals/README.md) · [guardrails](shared/guardrails/README.md) · [sanitization](shared/sanitization/README.md) · [tokenization](shared/tokenization/README.md) |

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
| `evals` | Evals: the answer key as a dataset, evaluators, a sandboxed runner, LangSmith upload (results in `docs/results.md`) |
| `scripts` | `dev.ps1` (start/stop everything), seeding, dev tokens, smoke checks, `verify_audit.py` |
| `data` | Synthetic seed data; generated stores in `data/local` |
| `docs` | Architecture, compliance, model card, eval results, demo |

---

## Reference

### Run the evals

No servers needed: the evals start the three services in-process on a fresh copy of the seed data, with throwaway keys, so `data/local` is never touched. It needs the policy index (step 3).

```powershell
uv run python evals/run_evals.py run --scripted   # dry run: no LLM, no tokens (an approve-all baseline)
uv run python evals/run_evals.py run              # 6-claim smoke set on the LLM in .env (~150k Groq tokens)
uv run python evals/run_evals.py run --all        # all 32; on Groq's free tier, run it again on later days to continue
uv run python evals/run_evals.py report           # score the saved runs -> docs/results.md (no LLM)
uv run python evals/run_evals.py upload --experiment groq-openai-gpt-oss-120b-v1   # LangSmith (no LLM)
```

`upload` needs `LANGSMITH_EVAL_API_KEY`, a LangSmith key that can create datasets. Keep `LANGSMITH_API_KEY` write-only for tracing. See [evals/README.md](evals/README.md).

### Check the LLM

Set `GROQ_API_KEY` in `.env` (free at console.groq.com) and `LLM_MODEL=openai/gpt-oss-120b`. Optionally set `LANGSMITH_API_KEY`, using a write-only tracing key.

```powershell
uv run python scripts/llm_smoke.py
```

It prints Groq's reply, and shows that a message containing a fake SSN is **blocked before sending**. With LangSmith configured, the run appears in the `ai-claims-assistant` project with PII redacted. See [orchestrator/README.md](orchestrator/README.md).

### Check the agent tools

With the three services running (step 4):

```powershell
uv run python scripts/tools_smoke.py CLM-2026-1012 --query "MRI prior authorization"
```

It calls `getClaim`, `getCustomer`, `getClaimHistory` and `searchPolicy` the way the agent will (no LLM) and prints what each returns: no prior auth on file, Bronze plan, eligible, no history, and `PRIOR-AUTH-LIST-2026 §2.1` first. Try `CLM-2026-1028` to see injected notes flagged and wrapped as untrusted data.

### Run the agent from the command line

With the three services running and `GROQ_API_KEY` set:

```powershell
uv run python scripts/run_agent.py            # CLM-2026-1001, 1012, 1016
```

For each claim it prints the tools called, the recommendation (decision, confidence, checks, citations, flags, and any escalation rule that changed the agent's answer) and token use, with the answer key's expected result for comparison. Try `CLM-2026-1028 CLM-2026-1031` for the injection and PHI-in-notes cases. Every recommendation is `PENDING_REVIEW`; no claim is changed. With LangSmith configured, each review is one trace named `review CLM-…`, PII redacted. On Groq's free tier a review takes 1.5 to 3.5 minutes.

**Decide as a human.** Add `--pause` to save the run for a reviewer; it prints a `thread_id`. Then:

```powershell
uv run python scripts/decide.py <thread_id>                                        # what is waiting
uv run python scripts/decide.py <thread_id> DENY "No PA on file." --as bob --role adjuster
```

This is the only way a claim changes: claims-api checks the reviewer's own token (never the agent's), requires `senior_adjuster` for high-dollar claims such as CLM-2026-1029, and audits every attempt. A refused decision leaves the review waiting. Paused runs are kept in `data/local/checkpoints.db`. `uv run python scripts/verify_audit.py --claim <claim_id>` then shows the analysis, the status change and the decision in the audit log.

### Use the orchestrator API (Swagger)

With everything running and `DEV_LOGIN=true`, open http://localhost:8000/docs. `POST /auth/login` with `{"username": "alice"}` (or `bob`; `sam` senior adjuster, `carol` clinical reviewer, `ada` auditor), copy `access_token`, click **Authorize**, then `POST /agent/run/CLM-2026-1012`, poll `GET /agent/{thread_id}` until `awaiting_decision`, decide with `POST /agent/{thread_id}/resume`, and log in as `ada` for `GET /audit?claim_id=CLM-2026-1012`.

### Get a login token and a member token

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

### Call the service APIs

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

### Check the audit log

One append-only, hash-chained table in `data/local/audit.db` for all three services and the orchestrator: every read, search, PII access, analysis and decision attempt, never PII values. To see a claim's trail and check that nothing was changed:

```powershell
uv run python scripts/verify_audit.py --claim CLM-2026-1001   # timeline, then "chain OK" or "BROKEN at row N"
```

Keep the printed `head` (`seq:hash`) somewhere else and pass it back with `--expect-head` later: that also catches rows removed from the end.

### Look at or reset the local databases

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

**To reset** (stop everything first: `scripts/dev.ps1 -Stop`):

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
| `dev.ps1`: `not started: …` | Do what the line says; nothing was started |
| `dev.ps1`: `FAIL <name> no answer` | Read the error in that process's window; `dev.ps1 -Stop`, fix, start again |
| `running scripts is disabled on this system` | Start it with `powershell -ExecutionPolicy Bypass -File scripts/dev.ps1` |
| `TOKEN_VAULT_KEY is not set` | Add it to `.env` (step 2) |
| `JWT_SECRET must be set to at least 32 characters` | Add or lengthen it in `.env` (step 2) |
| `AUDIT_KEY must be set to at least 32 characters` | Add it to `.env` (step 2) |
| Workbench: "Sign-in is managed by your identity provider" / `POST /auth/login` returns 404 | Set `DEV_LOGIN=true` in `.env` and restart the orchestrator |
| Workbench: "The orchestrator API is not reachable" | Start the orchestrator (step 4) |
| `GET /agent/{id}` says `failed` with `llm_not_configured` | Set `GROQ_API_KEY` (or your provider's key) in `.env` and restart |
| `POST /agent/run/…` returns 409 | A review of that claim is already running; poll it with `GET /agent/{thread_id}` |
| `verify_audit.py`: `BROKEN at row 1: contents changed` on an untouched log | `AUDIT_KEY` changed since the rows were written; restore it, or start a new log ([Reset](#look-at-or-reset-the-local-databases)) |
| `503 audit unavailable` | The audit database can't be written (path, permissions, disk); nothing is returned or changed until it can |
| `customer.db not found` / `claims.db not found` | Run `seed_db.py` (step 3) |
| `policy_chunks.jsonl … not found. Run: uv run python -m policy_rag.prepare` | Run `prepare` before `index` (step 3) |
| Policy RAG won't start: `no policy index for tenant …` | Run `policy_rag.prepare` then `policy_rag.index` (step 3) |
| `index … skipped <id>: integrity_check_failed` | The chunk file was edited after ingestion; re-run `policy_rag.prepare` |
| `403 high-dollar claim: a senior adjuster must decide` | Sign in as sam (`senior_adjuster`) for claims over $10,000 |
| `409 cannot change status from APPROVED to …` | Decisions are final; re-run `seed_db.py` to reset the queue |
| `model ... does not exist or you do not have access to it` | The hosted model was retired; set `LLM_MODEL` (Groq: `openai/gpt-oss-120b`) |
| `GROQ_API_KEY is not set` | Add it to `.env` |
| Analyze ends in a system ESCALATE with `llm_error` (429 or 413) | Groq's free-tier limit; wait a minute (or until tomorrow for the daily limit) and Analyze again |
| `401 invalid token` | Token expired, or minted with a different `JWT_SECRET`; mint a new one |
| `404 member not found` | Use the `MBR-` token from `member_tokens.py`, not `M-1000xx` |
| `could not decrypt value: wrong TOKEN_VAULT_KEY?` | The key changed after seeding; reset ([Reset](#look-at-or-reset-the-local-databases)) |
