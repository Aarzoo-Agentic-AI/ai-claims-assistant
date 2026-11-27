# orchestrator

LangGraph agent, tools, human-in-the-loop flow and the gateway API for the workbench. FastAPI on port 8000 (Step 2.8).

| Module | Step | Purpose |
|---|---|---|
| `orchestrator/llm.py` | ✅ 2.1 | `get_llm()`: provider switch with limits and the `PiiGuard` |
| `orchestrator/tracing.py` | ✅ 2.1 | LangSmith tracing through a redacting client only |
| `orchestrator/agent/` | 2.2–2.6 | tools, schema, graph, guard nodes, human in the loop |
| `orchestrator/main.py` | 2.8 | gateway API |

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
- **Turning it off:** set `LANGSMITH_TRACING=false`, or leave out `LANGSMITH_API_KEY`, and nothing goes to LangSmith.
- **API key:** use a write-only tracing key. It can send traces but can't read projects.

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

## Production

| Area | POC | Production |
|---|---|---|
| **LLM vendor** | Groq, synthetic data only | A vendor under a **BAA** (e.g. Azure OpenAI, AWS Bedrock, Google Vertex, or Anthropic/OpenAI enterprise with zero data retention), or a self-hosted model in your VPC |
| **PII at the boundary** | Pattern guard, block on match | Layered detection (see `shared/sanitization`) plus an egress proxy/DLP that inspects every LLM request; alerts on blocks |
| **Tracing** | LangSmith cloud, redacted | Self-hosted LangSmith or OpenTelemetry to your own stack; redaction as here; retention limits; access logging |
| **Resilience** | Timeout + 2 retries | Circuit breaker, fallback provider, per-tenant rate limits and cost budgets |
| **Model changes** | `.env` | Pinned model versions, evaluation gate (Step 3.6) before switching, model card per version |

Compliance mapping:
- **HIPAA:** minimum necessary §164.502(b), and business associate agreements §164.308(b) / §164.314(a)
- **NIST AI RMF:** Govern (third-party risk)
- **OWASP LLM:** LLM02 (sensitive information disclosure)
