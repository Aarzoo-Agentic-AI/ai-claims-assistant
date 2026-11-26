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
copy .env.example .env   # then fill in your keys
uv run pytest            # run tests
```

More steps are added as the POC is built. See [PLAN.md](PLAN.md).
