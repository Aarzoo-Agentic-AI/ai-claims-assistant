"""Smoke test for the LLM provider switch (Step 2.1).

    uv run python scripts/llm_smoke.py

1. Sends "Say hello" through the provider in .env (LLM_PROVIDER, default groq).
2. Sends a message with a fake SSN and checks that the PII guard blocks it
   BEFORE anything is sent.

With LANGSMITH_TRACING=true and LANGSMITH_API_KEY set, both runs are traced
to LangSmith with PII redacted. Exit code 0 only if both checks pass.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    load_dotenv(ROOT / ".env")
    from orchestrator.llm import LLMConfigError, LLMSettings, PiiBlockedError, get_llm
    from orchestrator.tracing import configure_tracing, flush, traced

    tracing = configure_tracing()
    settings = LLMSettings.from_env()
    try:
        llm = get_llm(settings)
    except LLMConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(f"provider: {settings.provider}   model: {settings.resolved_model()}")
    print(f"tracing:  {'LangSmith project ' + tracing.project + ' (PII redacted)' if tracing.active else 'off'}")

    ok = True
    with traced(run_name="llm-smoke"):
        start = time.perf_counter()
        reply = llm.invoke("Say hello in one short sentence.")
        elapsed = time.perf_counter() - start
        usage = getattr(reply, "usage_metadata", None) or {}
        print(f"\n1. reply ({elapsed:.2f}s, tokens in/out {usage.get('input_tokens', '?')}/{usage.get('output_tokens', '?')}):")
        print(f"   {reply.content}")

        try:
            llm.invoke("Member SSN 900-12-3456, call (415) 555-0142. Summarize.")
            print("\n2. PII guard: FAILED - the message was sent", file=sys.stderr)
            ok = False
        except PiiBlockedError as exc:
            print(f"\n2. PII guard: blocked before sending {exc.summary}")

    if tracing.active:
        flush()
        print(f"\nTrace sent to LangSmith project '{tracing.project}': https://smith.langchain.com")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
