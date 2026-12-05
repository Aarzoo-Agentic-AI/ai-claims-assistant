# Architecture

How the AI Claims Assistant is put together, what happens during one review, and where the trust boundaries and guards are. For setup see the [README](../README.md); for the control mapping see [compliance.md](compliance.md).

> Proof of concept: synthetic data only, everything on `localhost`, demo sign-in. The production column in each component README says what changes.

## Components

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

| Component | Package | Role | Holds |
|---|---|---|---|
| Workbench | `workbench` | Streamlit UI for adjusters and auditors; calls the orchestrator **from the server** | The session (server-side only); no secrets |
| Orchestrator | `orchestrator` | Gateway API (login, queue, reviews, decisions, audit view) and the LangGraph agent | Paused reviews (`checkpoints.db`) |
| claims-api | `services/claims-api` | Claims, history, prior auths; the **only** place a claim's status changes | `claims.db` (member IDs as vault tokens, notes tokenized and screened at intake) |
| customer-api | `services/customer-api` | Plan, eligibility, accumulators; contact details through the audited `/pii` route only | `customer.db` (tokens only), `token_vault.db` (encrypted values) |
| policy-rag | `services/policy-rag` | Search over policy documents, with access checks and integrity checks on every result | Chroma index built by guarded ingestion |
| Shared libraries | `shared/*` | PII detection and redaction, token vault, JWT auth, RBAC table, injection filter, audit log | — |
| Evals | `evals` | Scores the agent against the answer key, in-process on a fresh copy of the data | Saved runs (`evals/runs/`) |

All three services and the orchestrator write to **one** audit log (`audit.db`): an append-only SQLite table whose rows are chained with HMAC-SHA256, keyed by `AUDIT_KEY`, which is kept outside the database.

## One review, step by step

```mermaid
sequenceDiagram
    autonumber
    actor A as Adjuster (alice)
    participant W as Workbench
    participant O as Orchestrator
    participant G as Agent graph
    participant S as Services (claims, customer, policy-rag)
    participant L as LLM (Groq)
    participant Au as Audit log

    A->>W: Analyze CLM-2026-1012
    W->>O: POST /agent/run/CLM-2026-1012 (alice's JWT)
    O->>G: start (thread id, claim ID only)
    loop up to 8 data tool calls
        G->>L: prompt + claim ID + tool results so far (PiiGuard checks every message first)
        L-->>G: tool call (getClaim, getCustomer, getClaimHistory, searchPolicy)
        G->>S: call with the agent's short-lived token, on behalf of alice
        S->>Au: read or search recorded
        S-->>G: allow-listed fields, notes and passages wrapped as untrusted data
        G->>G: phi_guard_in: redact any PII left in the results
    end
    L-->>G: generateRecommendation (draft)
    G->>G: validate_output: schema, every citation retrieved in this run, quote in the passage, no PII
    G->>G: policy_rules: injection, low confidence, medical necessity → only more cautious
    G->>Au: analysis recorded (tools, model, prompt version and hash, PHI field names)
    G-->>O: paused: PENDING_REVIEW (human_review interrupt)
    W->>O: poll GET /agent/{thread}
    O-->>W: recommendation, evidence, citations
    A->>W: Deny, reason, "I reviewed the evidence"
    W->>O: POST /agent/{thread}/resume {action, reason} (alice's JWT)
    O->>G: resume with alice's token
    G->>S: PATCH /claims/CLM-2026-1012/status (alice's token, never the agent's)
    S->>S: role, high-dollar and transition checks
    S->>Au: decision recorded (agrees with the AI or overrides it)
    S-->>G: DENIED
    G-->>O: done
```

The graph (`orchestrator/agent/graph.py`):

```
START → agent ⇄ tools → phi_guard_in ─┬→ agent                       (more evidence needed)
                                       └→ validate_output ─┬→ agent    (draft rejected: retry, at most 3 drafts)
                                                           ├→ report   (no valid draft: system ESCALATE)
                                                           └→ policy_rules → report → human_review ⇄ apply_decision → END
```

- **Bounded:** at most 8 data tool calls, 3 recommendation drafts, one nudge if the model replies in text, rate-limit waits capped. Any failure ends in a **system ESCALATE**, never a guess, and the provider's error text never reaches the model or the result.
- **Read-only agent:** the tools can only read. The agent's role (`claims_agent`) is refused by claims-api's status route, so no prompt can make the agent decide.
- **The pause is durable:** `human_review` is a LangGraph `interrupt()`, checkpointed in SQLite. A review survives an orchestrator restart; the workbench finds a claim's latest review again.
- **A refused decision pauses again:** a 403 (for example, an adjuster on a $48,000 claim) or a 409 leaves the review waiting for the right person.

## Trust boundaries

| Boundary | What crosses it | Controls |
|---|---|---|
| Browser ↔ workbench | Rendered pages, form input | localhost only; the token stays in server-side session state; text escaped with `plain()`, no HTML; idle and expiry sign-out; no telemetry |
| Workbench ↔ orchestrator | The user's JWT, `{action, reason}` | JWT checked and RBAC table on every route; the reviewer is the token's subject, never a field; errors without internals |
| Orchestrator ↔ services | The agent's short-lived token plus the user it acts for; the user's own token for decisions | Each service checks the role and audits the call; field allow-lists; tenant from config, never the request |
| Claim notes and policy text → agent | Untrusted text | Injection scan at intake and at ingestion; `<untrusted_data>` wrapping; read-only tools; deterministic escalation |
| Orchestrator → LLM (external) | Prompt, claim ID, tokenized tool results | `PiiGuard` on every call (fail closed); `phi_guard_in` redaction; minimum necessary fields. Acceptable only with synthetic data: no BAA with Groq |
| Orchestrator → LangSmith (external, optional) | Traces, eval results | Redacting client: the whole run sanitized before upload; env auto-tracing switched off; tests fail on any LangSmith request |
| Anything → audit log | Event, actor, role, outcome, field names | Never PII values; append-only (triggers); HMAC chain; fail closed (`503 audit unavailable`) |

## Where each guard sits

| Guard | Code | Runs |
|---|---|---|
| Notes screening (injection flag, PII tokenized) | `claims_api` seeding, `guardrails.injection`, `sanitization` | Once, when a claim is taken in |
| Guarded ingestion (integrity, injection quarantine, PII tokenized) | `policy_rag.prepare` | When policy documents are indexed |
| Retrieval guard (access metadata, plan, effective date, hash, injection, PII) | `policy_rag` search and `RetrievalGuard` | On every search result |
| Field allow-lists, scope (same claim, member and plan only) | `orchestrator/agent/tools.py` | On every tool call |
| `PiiGuard` | `orchestrator/llm.py` | Before every LLM call |
| `phi_guard_in` | `orchestrator/agent/guards.py` | After every tool turn |
| `validate_output` (citations, quotes, PII in the draft) | `guards.py`, `schemas.py` | On every draft |
| `policy_rules` (deterministic escalation) | `guards.apply_rules` | On the accepted draft |
| Human decision (role, high-dollar, transitions) | `hitl.apply_decision`, claims-api `PATCH /status` | On every decision attempt |
| Audit | `guardrails.audit` | Every read, search, PII view, analysis and decision attempt |

## Data

- **Synthetic only:** 12 members, 10 providers, 9 prior authorizations, 49 claims (32 in the review queue, each with an expected outcome in `data/seed/scenarios.json`), 5 policy PDFs (Gold, Silver and Bronze EOCs, the prior-auth list, an advanced-imaging medical policy), generated by `scripts/generate_seed.py`.
- **At rest:** identity fields are vault tokens (`MBR-`, `NAM-`, `SSN-`, …); values are Fernet-encrypted in `token_vault.db` and read only through the audited `/pii` route (adjusters, with a purpose of use).
- **Generated stores** live in `data/local/` (gitignored): the databases, the Chroma index, checkpoints, the audit log.
