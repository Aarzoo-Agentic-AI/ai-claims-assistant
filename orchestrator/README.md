# orchestrator

LangGraph agent, tools, human-in-the-loop flow and the gateway API for the workbench. FastAPI on port 8000 (Step 2.8).

| Module | Step | Purpose |
|---|---|---|
| `orchestrator/llm.py` | ✅ 2.1 | `get_llm()`: provider switch with limits and the `PiiGuard` |
| `orchestrator/tracing.py` | ✅ 2.1 | LangSmith tracing through a redacting client only |
| `orchestrator/agent/clients.py` | ✅ 2.2 | HTTP clients for the three services: timeout, retry, agent token, `X-On-Behalf-Of` |
| `orchestrator/agent/tools.py` | ✅ 2.2 | the five agent tools, pinned to the claim under review |
| `orchestrator/agent/schemas.py` | ✅ 2.3 | `RecommendationDraft` (from the LLM) and `Recommendation` (stored) |
| `orchestrator/agent/prompts.py` | ✅ 2.3 | versioned system prompt (`v1`) |
| `orchestrator/agent/graph.py` | ✅ 2.4–2.6 | the review loop; `start_review()`, `resume_review()`, `run_review()` |
| `orchestrator/agent/guards.py` | ✅ 2.5 | `phi_guard_in`, `validate_output`, `policy_rules` |
| `orchestrator/agent/auditing.py` | ✅ 2.7 | `agent_analysis` and `human_decision` audit rows |
| `orchestrator/agent/hitl.py` | ✅ 2.6 | `human_review` (interrupt), `apply_decision` (reviewer's JWT), SQLite checkpointer |
| `orchestrator/main.py` | ✅ 2.8 | the workbench API (FastAPI :8000) |

## LLM (`get_llm`)

```python
from orchestrator.llm import get_llm
llm = get_llm()          # LLM_PROVIDER / LLM_MODEL from .env
llm.invoke("Say hello")
```

| `LLM_PROVIDER` | Key | Default `LLM_MODEL` |
|---|---|---|
| `groq` (POC) | `GROQ_API_KEY` | `openai/gpt-oss-120b` |
| `anthropic` | `ANTHROPIC_API_KEY` | `claude-sonnet-5-5` |
| `openai` | `OPENAI_API_KEY` | none: set `LLM_MODEL` |

- **Settings:** temperature 0, timeout `LLM_TIMEOUT_S` (30), `LLM_MAX_RETRIES` (2) and `LLM_MAX_TOKENS` (2048).
- **Fails at startup:** an unknown provider, a missing key or a missing model stops it immediately, and the key is never printed.
- **Model availability:** hosted models get retired. Llama 3.3 70B is no longer on Groq. To see what your key can use:
  `uv run python -c "from dotenv import load_dotenv; load_dotenv(); from groq import Groq; print([m.id for m in Groq().models.list().data])"`

### PII guard

`PiiGuard` is attached to the model itself, so it stays in place after `bind_tools()` and `with_structured_output()`.
- **What it checks:** before every call it scans all outgoing messages: text, content blocks and tool-call arguments.
- **What it blocks:** if it finds an SSN, phone, email, card number or a known value, it raises `PiiBlockedError`. Nothing is sent, and the error carries counts only.
- **What passes:** vault tokens (`MBR-…`, `SSN-…`, `NAM-…`), claim IDs, codes and policy text.

The guard is the backstop. Tokenizing data before it reaches the prompt is Step 2.4's job.

## Tracing (`traced`)

```python
from orchestrator.tracing import configure_tracing, traced, flush
configure_tracing()
with traced(run_name="analyze", claim_id="CLM-2026-1001"):
    graph.invoke(...)
flush()   # in short scripts
```

LangSmith is a cloud service, so traces leave the machine. To control what's sent:
- **Env auto-tracing is turned off.** `configure_tracing()` sets `LANGSMITH_TRACING=false` for the process, so tracing happens **only** inside `traced()`, through one redacting client.
- **The whole run is redacted before upload,** not just inputs and outputs:
  - `hide_inputs`, `hide_outputs` and `hide_metadata` run the sanitizer.
  - `process_buffered_run_ops` runs it again on the whole run just before upload.
  - That second pass matters: the model settings (`extra.invocation_params`), the serialized model and error text are uploaded too, and a first version that redacted only inputs and outputs leaked them.
  - The test `test_uploaded_bytes_contain_no_pii` checks the exact bytes that would go over the network.
- **What redaction looks like:** PII becomes labels such as `[SSN]` or `[PHONE]`, and the rest of the trace stays readable.
- **Off by default, whatever the env says.** `import orchestrator` sets LangSmith's global switch off (`langsmith.configure(enabled=False)`). This matters because the env can be loaded later by other code (the services' `main.py` load `.env` at import) and LangSmith caches env reads, so changing `LANGSMITH_TRACING` afterwards isn't enough. Only `traced()` turns tracing on, with the redacting client.
- **Tests never upload.** The root `conftest.py` blocks any request to a LangSmith host and fails the run.
- **Turning it off:** set `LANGSMITH_TRACING=false`, or leave out `LANGSMITH_API_KEY`, and nothing goes to LangSmith.
- **API key:** use a write-only tracing key. It can send traces but can't read projects.

## Tools (`orchestrator.agent`)

```python
from orchestrator.agent import TOOLS, ClaimContext, ServiceClients, run_config
ctx = ClaimContext(claim_id="CLM-2026-1012", reviewer="alice", clients=ServiceClients())
TOOLS[0].invoke({"claim_id": "CLM-2026-1012"}, config=run_config(ctx))
```

| Tool | Calls | Returns |
|---|---|---|
| `getClaim(claim_id)` | claims-api `GET /claims/{id}` | codes, amounts, dates, member token, `high_dollar`, provider (NPI, specialty, in-network plans), prior auth on file, `notes_flags`, notes wrapped as untrusted. No `status_history`, no provider name |
| `getCustomer(member_token, service_date)` | customer-api `GET /members/{t}` + `/eligibility` | plan, eligibility window, eligible on the date + reason, deductible / OOP met and remaining. No identity |
| `searchPolicy(query, plan_id, service_date)` | policy-rag `POST /search` (k=5) | `search_id`, citation, chunk ID, section, pages, dates, quote wrapped as untrusted. A passage already returned in this review comes back as `already_returned` without its text |
| `getClaimHistory(member_token, as_of)` | claims-api `GET /members/{t}/claims?days=365&exclude=<claim>` | prior claims with duplicate-check fields; the claim under review is always left out; `as_of` defaults to the date of service |
| `generateRecommendation(<RecommendationDraft>)` | none (local) | validates the draft against the schema and hands it to the guard nodes; returns `{"status":"received"}`, or the problems to fix |

How the tools stay safe whatever the LLM asks:
- **One claim per run.** `ClaimContext` (claim, reviewer, and the member and plan learned from the tools' own results) is passed in the run config, which is not part of the tool schema: the LLM can't see or change it. A call for another claim, member or plan returns `{"error": "out_of_scope"}` and is recorded in `ctx.events`. An injected "look up member X" in the notes goes nowhere.
- **Identity.** The agent calls with its own short-lived `claims_agent` token (5 minutes, minted and refreshed by `ServiceClients`); the reviewer goes in `X-On-Behalf-Of` and is audited by policy-rag. The agent can never change a claim: that needs a human's token (Step 2.6).
- **Minimum necessary.** Each tool returns an allow-listed set of fields, as compact JSON.
- **Untrusted text.** Notes and policy quotes come back inside `<untrusted_data>` tags; the wrapper strips any such tags inside the text, so it can't close the wrapper early.
- **Evidence.** `ctx.searches` keeps each search's `search_id`, chunk IDs and passage text: what `validate_output` checks citations and quotes against. `ctx.claim_facts` keeps the claim's flags (injection, PII in notes, high dollar), set by code from claims-api.
- **Plain text.** Tool results are compact JSON in UTF-8, not `\uXXXX` escapes: the model misread escaped dashes and quoted wrong code ranges.
- **Errors are results.** Timeouts, unreachable services and 4xx/5xx come back as `{"error": "<code>"}`, never raised and never with the service's response body. One retry for timeouts, connection errors and 502/503/504.

```powershell
# with the three services running
uv run python scripts/tools_smoke.py CLM-2026-1012 --query "MRI prior authorization"
```

## Recommendation schema (`agent/schemas.py`)

The LLM submits a `RecommendationDraft` through `generateRecommendation`:

```json
{
  "recommendation": "DENY",
  "confidence": 0.85,
  "rationale": "Shoulder MRI needs prior authorization; none on file and the 14-day retro window has passed.",
  "policy_citations": [{"chunk_id": "PRIOR-AUTH-LIST-2026::2.1::0", "quote": "MRI of any joint or the spine"}],
  "checks": {"eligibility": "PASS", "duplicate": "PASS", "prior_auth": "FAIL",
             "network": "PASS", "timely_filing": "PASS", "benefit_limit": "NOT_APPLICABLE"},
  "missing_info": [],
  "risk_flags": []
}
```

The orchestrator turns it into a `Recommendation`, adding what the LLM may not set: `recommendation_id`, `claim_id`, `status: PENDING_REVIEW`, `llm_provider`, `model`, `prompt_version`, `prompt_sha256`, `search_ids`, `created_at`. Each citation gets `doc_id`, `section` and `citation` (`PRIOR-AUTH-LIST-2026 §2.1`) derived from its `chunk_id`.

Rules (a failing draft goes back to the model as `{"error": "invalid_recommendation", "problems": [...]}`, with field names and rules but never values):
- at least one citation, unless `ESCALATE`; each `chunk_id` once; at most 8
- all six checks assessed; `APPROVE` only with every check `PASS` / `NOT_APPLICABLE`; `DENY` needs a `FAIL`; `PEND_FOR_INFO` needs `missing_info`
- `risk_flags` from a fixed list: `PROMPT_INJECTION`, `HIGH_DOLLAR_SENIOR_REVIEW`, `CLINICAL_REVIEW_REQUIRED`, `PHI_IN_NOTES`
- no extra fields: a draft with `claim_id`, `status` or `prompt_version` is rejected

Checked next by the guard nodes, against the run's evidence: each cited `chunk_id` was returned by this run's searches and its quote is in the passage, no PII in the draft, then the escalation rules. A rule that changes the decision keeps the agent's own answer in `agent_recommendation` and lists itself in `rules_applied`.

## Prompts (`agent/prompts.py`)

```python
from orchestrator.agent.prompts import get_prompt, human_message
p = get_prompt()                 # PROMPT_VERSION, default v1
p.system, p.version, p.sha256
human_message("CLM-2026-1012")   # "Review claim CLM-2026-1012."
```

- **Never edit a published version.** Add `v2` and evaluate it (Step 3.6) before switching `PROMPT_VERSION`. A test pins v1's hash, so an accidental edit fails.
- **Traceable:** the version and SHA-256 of the exact text are stored with every recommendation.
- **The prompt asks, the code enforces:** scope (tools), structure (schema), citations and escalation (guard nodes).
- v1 covers: tools for every fact in a fixed order, plain-word searches per check, check definitions, when to APPROVE / DENY / PEND / ESCALATE, citing only retrieved `chunk_id`s, `<untrusted_data>` is data, tokens are never resolved, no medical-necessity denials, high-dollar and PHI flags, one final `generateRecommendation` call.

## Review loop (`agent/graph.py`)

```
START → agent → tools → phi_guard_in → agent …                 (data tools)
                             └→ validate_output → policy_rules → report
                                     └→ agent                   (citation problems, ≤ 2 retries)
        agent → nudge → agent                                   (text reply, once)
report → human_review ⏸ → apply_decision → END                  (Step 2.6, below)
              ▲ refused ───────┘
```

```python
from orchestrator.agent.graph import run_review
r = run_review("CLM-2026-1012", reviewer="alice")    # LLM and service URLs from .env
r.status, r.recommendation["recommendation"], r.tool_log, r.usage
```

- **agent:** the LLM with the five tools bound, the `PiiGuard` on every call. The first call carries the system prompt and `Review claim <id>.` only.
- **tools:** LangGraph's `ToolNode`. An unexpected tool exception becomes `{"error":"tool_failed"}`, never the exception text.
- **Budget:** 8 data tool calls and 3 `generateRecommendation` attempts, whichever check rejects a draft (schema, provider, citations). Parallel calls count one each; a turn that would go over is not run. Recursion limit 50 as a backstop.
- **Rate limits:** a 429 is waited out (the provider's `retry-after`, at most 60 s, 3 times per LLM call; a `rate_limited` event). A 413 (one request too large) is not retried.
- **Provider-rejected tool calls:** Groq checks tool arguments itself (400 `tool_use_failed`). The model is told which required fields were missing (names only) and retries; at most 2 per run.
- **nudge:** a text reply without a recommendation gets one reminder.
- **phi_guard_in:** re-scans every tool result for PII (pattern detector) before the LLM sees it. A hit is replaced by a label (`[SSN]`) in the same message and recorded as `phi_redacted` (types, counts). Claims-api has already tokenized the notes with the members' known values; the orchestrator holds no raw member data, so it has none (minimum necessary). The `PiiGuard` is the last line.
- **validate_output:** each citation's `chunk_id` was returned by this run's searches, and its quote is in that passage (case, spacing and typographic quotes ignored; `...` may join pieces in order). Problems go back as the tool's result: `{"error":"invalid_citation","problems":[...]}`. PII in the draft ends the run with a system `ESCALATE` (`phi_in_output`), with no retry: the PII would be in the next LLM call.
- **policy_rules:** the escalation rules in code, on the validated draft. They only make the outcome more cautious.

  | Rule ID | When | Effect |
  |---|---|---|
  | `prompt_injection` | claims-api flagged injection in the notes | `ESCALATE` + `PROMPT_INJECTION` |
  | `low_confidence` | confidence < 0.7 | `ESCALATE` |
  | `clinical_review` | `DENY` citing MP-RAD-001 §1.2 / §2–§5 or EOC §9.1–9.2, or saying "medical necessity" | `ESCALATE` + `CLINICAL_REVIEW_REQUIRED` |
  | `no_valid_citation` | not `ESCALATE` and no citation | `ESCALATE` |
  | `high_dollar` | billed > $10,000 | `HIGH_DOLLAR_SENIOR_REVIEW` (decision unchanged) |
  | `phi_in_notes` | PII was tokenized in the notes | `PHI_IN_NOTES` (decision unchanged) |
  | `claim_facts_unavailable` | the claim's flags can't be read | `ESCALATE` |
- **report:** writes the `agent_analysis` audit row (below) and puts the recommendation, the search evidence, the tool log (names and outcomes, no content) and out-of-scope events in the graph state as plain JSON.
- **Unfinished runs** (`tool_budget_exceeded`, `no_recommendation`, `pii_blocked`, `llm_error`, `step_limit`, `invalid_citation`, `phi_in_output`) end in a code-made `ESCALATE` with `origin: "system"`, the reason, and the flags code knows (injection, PHI in notes, high dollar). `llm_error` carries the exception class and HTTP status only. Every claim reaches the reviewer's queue.
- **Tracing:** each review is one LangSmith trace, `review CLM-…`, and each decision one `decision CLM-…`, through the redacting client.

```powershell
# with the three services running
uv run python scripts/run_agent.py                      # CLM-2026-1001, 1012, 1016
uv run python scripts/run_agent.py CLM-2026-1028 CLM-2026-1031 --json   # injection, PHI in notes
```

On Groq's free tier a review takes 1.5 to 3.5 minutes (17k to 30k tokens), most likely waiting on the tokens-per-minute limit (8,000). A single request over 8,000 tokens, counting `max_tokens`, is refused (413) and ends in a system `ESCALATE`.

## Human in the loop (`agent/hitl.py`)

The run pauses after `report`; only a human reviewer's decision changes the claim.

```python
from orchestrator.agent.graph import start_review, resume_review
from orchestrator.agent.hitl import open_checkpointer

saver = open_checkpointer()                        # $CHECKPOINT_DB, default data/local/checkpoints.db
r = start_review("CLM-2026-1012", "alice", checkpointer=saver)
r.thread_id, r.awaiting_decision, r.recommendation  # paused; the claim is unchanged
d = resume_review(r.thread_id, {"action": "DENY", "reason": "No PA on file."}, reviewer_jwt, checkpointer=saver)
d.decided, d.decision, d.refusal, d.awaiting_decision
```

- **human_review:** `interrupt()` with the recommendation, the allowed actions, `high_dollar`, who may decide and the last refusal (no messages). The resume payload is `{"action": "APPROVE"|"DENY"|"PEND", "reason": 3–1000 chars, "reviewer": optional}`, nothing else. `ESCALATE` is not a human action.
- **apply_decision:** `PATCH /claims/{id}/status` (`APPROVED`/`DENIED`/`PENDED`) with the reviewer's own token and the `recommendation_id`. claims-api decides whether this reviewer may: `claims_agent` and other roles 403, high-dollar needs `senior_adjuster` (403), invalid transition 409. It audits every attempt.
- **Refusals pause again.** Bad payload (field names only), no token, reviewer ≠ token subject, any claims-api refusal (its reason, e.g. "a senior adjuster must decide"), or the service down: stored as `refusal`, appended to `decision_attempts`, shown at the next pause. The claim is untouched.
- **The decision** (`state["decision"]`): claim, action, from/to status, `decided_by` and roles (from the token), reason, `recommendation_id`, the agent's recommendation and `agrees_with_agent` (true, false, or null when the agent escalated), `decided_at`, `outcome` (`changed`, or `already_recorded` when a repeat finds this reviewer's change already in the claim's history).
- **`resume_review` refuses without resuming:** an unknown `thread_id`, a review that isn't paused (already decided), an invalid or expired token. It never calls the LLM.
- **Secrets and PII on disk:** the token is passed inside a `ReviewerSession` object, because LangGraph copies string config values into checkpoint metadata. The reason is redacted (`[PHONE]`, `[SSN]`) before LangGraph checkpoints the resume value. The checkpoint holds the conversation as the LLM saw it (vault tokens, never raw identifiers; claim codes are PHI). Always resume through `resume_review`.
- `run_review` is `start_review` with an in-memory checkpointer: the analysis only, nobody can resume it later.

## Audit rows (`agent/auditing.py`)

Written to the shared, hash-chained audit log ([guardrails](../shared/guardrails/README.md#audit-log), `$AUDIT_DB`), next to the services' rows.

- **`agent_analysis`**, by `report`, before the pause: reviewer and role (`start_review(..., reviewer_role=)`), claim, `tools_called`, `phi_fields_accessed` (field names per tool, never values), model, prompt version and SHA-256, `langsmith_run_id`, recommendation, confidence, origin, flags, rules, citations, search IDs, run status, tool failures. **Fail closed:** if the row can't be written, `start_review` raises `AuditError` and the run never reaches the pause, so nobody can decide on an unaudited recommendation.
- **`human_decision`**, by `resume_review`, for every attempt (refusals, invalid tokens and unknown threads too): who (from the token), action, outcome, detail, `thread_id`, `recommendation_id`, agreement with the agent, counts of PII redacted from the reason. Never the reason text; claims-api stores the redacted reason with the claim and audits the change itself.
- **`langsmith_run_id`:** each review runs with a fixed run ID, which LangSmith uses as the trace's ID, so an audit row leads straight to its trace. Null when tracing is off.

```powershell
uv run python scripts/verify_audit.py --claim CLM-2026-1012
```

```powershell
# claims-api running; the run itself also needs customer-api, policy-rag and the LLM
uv run python scripts/run_agent.py CLM-2026-1012 --pause      # prints the thread_id
uv run python scripts/decide.py <thread_id>                   # what is waiting
uv run python scripts/decide.py <thread_id> DENY "No PA on file." --as bob --role adjuster
uv run python scripts/decide.py <thread_id> APPROVE "Reviewed." --as sam --role senior_adjuster   # high-dollar
```

## API (`main.py`, Step 2.8)

```powershell
uv run uvicorn orchestrator.main:app --port 8000 --reload      # Swagger: http://localhost:8000/docs
```

Needs `JWT_SECRET`, `AUDIT_KEY` and (for login) `DEV_LOGIN=true` in `.env`, and the three services running. The LLM is built on the first review, so a missing key fails that review (`llm_not_configured`), not the startup.

| Route | Who (`guardrails.rbac`) | What |
|---|---|---|
| `GET /auth/demo-users` | anyone, `DEV_LOGIN=true` only | the users login accepts, `[{user, role}]`, for the workbench's login page (404 when dev login is off) |
| `POST /auth/login` `{username}` | anyone, `DEV_LOGIN=true` only | 30-minute JWT for a demo user: `alice`/`bob` adjuster, `sam` senior_adjuster, `carol` clinical_reviewer, `ada` auditor. The role comes from the user, never the request |
| `GET /claims?status=&limit=` | adjuster, senior, clinical_reviewer, auditor | claims-api queue, with your token |
| `GET /claims/{id}` | same | claim detail; adjuster roles also get `member_contact` (customer-api `/pii`, audited, never the SSN) |
| `POST /agent/run/{claim_id}` | adjuster, senior | 202 `{thread_id, poll}`; the review runs in the background (2 at once, 10 in flight, one per claim) |
| `GET /agent/{thread_id}` | reviewer roles, auditor | `queued` / `running` / `awaiting_decision` (+ recommendation, `review`) / `decided` (+ `decision`) / `failed` (+ `error` code); finished reviews also carry `evidence` (each policy passage the agent retrieved, once) and `tool_log` (tool and outcome) |
| `GET /claims/{id}/review` | reviewer roles, auditor | the claim's latest review (same shape), from this process's jobs, else the saved checkpoints (`claim_id` is in each checkpoint's metadata), so it is found after a restart; 404 if none |
| `POST /agent/{thread_id}/resume` `{action, reason}` | adjuster, senior | the decision, with your token; 403/409 keep claims-api's reason and the review keeps waiting |
| `GET /audit?claim_id=` | auditor | the claim's audit rows, `related` rows without the claim ID (the policy searches its analyses made, views of its member's contact details; Step 3.5) and the chain check; the read is audited, and so is the claim read used to find the member |

**In Swagger:** `POST /auth/login` with `{"username": "alice"}` → copy `access_token` → **Authorize** → `POST /agent/run/CLM-2026-1012` → `GET /agent/{thread_id}` until `awaiting_decision` → `POST /agent/{thread_id}/resume` `{"action": "DENY", "reason": "No PA on file."}` → log in as `ada`, Authorize again → `GET /audit?claim_id=CLM-2026-1012`.

- **Your token is forwarded** for the queue, the claim, the PII and the decision: each service checks and audits you. The agent uses its own `claims_agent` token for its tools.
- **Errors:** a service's 4xx keeps its status and reason; anything else is 502/503 with the service name only. A failed review reports a code, never the exception.
- **No CORS:** the workbench (Streamlit) calls the API from its server, so no browser origin is allowed (`ApiSettings.cors_origins` is empty). No cookies; every response is `no-store`.
- **Shutdown:** Ctrl+C waits for a running review to finish; press it again to stop at once (the review is lost, the claim unchanged).

## Smoke test

```powershell
uv run python scripts/llm_smoke.py
```

```
provider: groq   model: openai/gpt-oss-120b
tracing:  LangSmith project ai-claims-assistant (PII redacted)
1. reply (0.50s, tokens in/out 78/49):   Hello!
2. PII guard: blocked before sending {'SSN': 1, 'PHONE': 1}
```

## Tests

`uv run pytest orchestrator` covers the following, with no API keys needed. One live Groq test runs only if `GROQ_API_KEY` is set.
- provider switch and defaults
- limits and missing-key errors
- the guard on every message type, and still in place after `bind`
- the bytes uploaded to LangSmith
- the five tools against the three real services in-process (seeded temp data): expected data, no PII, pinning, invalid arguments, identity headers, HTTP failures
- the recommendation schema and consistency rules, the `generateRecommendation` tool, and the prompt (required instructions, pinned hash, passes the PII guard)
- nothing is traced outside `traced()` even when the env turns tracing on
- live with `GROQ_API_KEY`: Groq accepts the `generateRecommendation` schema
- the review loop with a scripted chat model against the services in-process: happy path, nudge, budgets, system escalation, PII and error handling, provider-rejected tool calls; a live run with `RUN_LIVE_AGENT=1`
- the API (`test_api.py`): demo logins only, role grid for every route, claim view with and without PII, run → poll → resume → audit, high-dollar refusal, one review per claim, 429, fail-safe when the analysis can't be audited, CORS, no internals in errors
- the audit trail (`test_hitl.py`): an analysis and a decision in one chain with claims-api's rows, editing one breaks it; the analysis row; the LangSmith run ID; refused and unauthorized attempts; no pause without an analysis row; no PII in any row
- human in the loop (`test_hitl.py`): the pause changes nothing; resume changes the claim as the token's subject; overrides; agent token, adjuster on a high-dollar claim, invalid payloads, reviewer mismatch and forged tokens refused with the run still paused; no second decision; lost-answer repeat; restart from the SQLite file; no token or raw PII in the checkpoint file
- the guard nodes: quote matching, citation checks, PII in drafts, every escalation rule (never less cautious), redaction of tool results; and the Step 2.5 Done-when through the graph: 1028 injection escalated and flagged, 1031's raw identifiers in no LLM request and no LangSmith upload, a fake citation escalated

## Production

| Area | POC | Production |
|---|---|---|
| **LLM vendor** | Groq, synthetic data only | A vendor under a **BAA** (e.g. Azure OpenAI, AWS Bedrock, Google Vertex, or Anthropic/OpenAI enterprise with zero data retention), or a self-hosted model in your VPC |
| **PII at the boundary** | Pattern guard, block on match | Layered detection (see `shared/sanitization`) plus an egress proxy/DLP that inspects every LLM request; alerts on blocks |
| **Tracing** | LangSmith cloud, redacted | Self-hosted LangSmith or OpenTelemetry to your own stack; redaction as here; retention limits; access logging |
| **Resilience** | Timeout + 2 retries | Circuit breaker, fallback provider, per-tenant rate limits and cost budgets |
| **Checkpoints** | Local SQLite file, git-ignored | Encrypted Postgres checkpointer with access control, retention purge after the decision is audited, backups |
| **Model changes** | `.env` | Pinned model versions, evaluation gate (Step 3.6) before switching, model card per version |

Compliance mapping:
- **HIPAA:** minimum necessary §164.502(b), and business associate agreements §164.308(b) / §164.314(a)
- **NIST AI RMF:** Govern (third-party risk)
- **OWASP LLM:** LLM02 (sensitive information disclosure)
