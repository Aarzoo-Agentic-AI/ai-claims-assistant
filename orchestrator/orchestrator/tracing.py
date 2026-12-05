"""LangSmith tracing with PII redaction.

LangSmith is a cloud service, so trace data leaves the machine. Every trace
input and output goes through the sanitizer first: PII becomes labels such as
[SSN] or [PHONE], and the rest of the trace stays readable.

The redacting client is the ONLY way traces are sent. LangChain's environment-
based auto-tracing would use an unredacted default client, so it is switched off
as soon as this module is imported (`import orchestrator` does it), with
LangSmith's global setting. That setting wins over LANGSMITH_TRACING even when
the env is loaded later (LangSmith caches env reads, so changing the env var
afterwards would not be enough). Tracing then happens only inside `traced()`.

    from orchestrator.tracing import configure_tracing, traced
    configure_tracing()
    with traced(run_name="analyze CLM-2026-1001"):
        graph.invoke(...)

LANGSMITH_TRACING=false (or no LANGSMITH_API_KEY): nothing is sent to LangSmith.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

import langsmith
from langsmith import Client
from langsmith import utils as ls_utils
from langsmith.run_helpers import tracing_context

from sanitization import Sanitizer

_TRACE_ENV_FLAGS = ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING")
# Scan every string value. No key-based shortcuts: trace keys such as "name"
# hold tool and run names, not people.
_trace_sanitizer = Sanitizer(sensitive_keys={})


def redact(data: Any) -> Any:
    """Sanitized copy of a trace payload (label mode)."""
    clean, _ = _trace_sanitizer.sanitize_obj(data)
    return clean


# Every part of a run that can carry data. inputs/outputs alone are NOT enough:
# model settings (extra.invocation_params), metadata, the serialized model and
# error text are uploaded too. IDs, timestamps and dotted_order are left as they
# are, so the upload stays valid.
_RUN_CONTENT_FIELDS = ("inputs", "outputs", "extra", "serialized", "error", "events", "tags", "name")


def redact_run(run: dict) -> dict:
    out = dict(run)
    for k in _RUN_CONTENT_FIELDS:
        if out.get(k) is not None:
            out[k] = redact(out[k])
    return out


def _redact_run_ops(runs):
    return [redact_run(r) for r in runs]


@dataclass(frozen=True)
class TracingSettings:
    enabled: bool
    project: str
    api_key_set: bool

    @property
    def active(self) -> bool:
        return self.enabled and self.api_key_set


_settings: TracingSettings | None = None
_client: Client | None = None


def block_auto_tracing() -> None:
    """Fail safe: no tracing in this process outside `traced()`, whatever the env says."""
    langsmith.configure(enabled=False)


block_auto_tracing()


def configure_tracing() -> TracingSettings:
    """Read the tracing settings once, then turn off env-based auto-tracing."""
    global _settings, _client
    if _settings is None:
        flag = next((os.environ[v] for v in _TRACE_ENV_FLAGS if v in os.environ), "false")
        _settings = TracingSettings(
            enabled=flag.strip().lower() in ("1", "true", "yes"),
            project=os.environ.get("LANGSMITH_PROJECT", "ai-claims-assistant"),
            api_key_set=bool(os.environ.get("LANGSMITH_API_KEY") or os.environ.get("LANGCHAIN_API_KEY")),
        )
        for v in _TRACE_ENV_FLAGS:
            os.environ[v] = "false"
        ls_utils.get_env_var.cache_clear()
        block_auto_tracing()
        if _settings.active:
            _client = redacting_client()
    return _settings


def redacting_client(api_key: str | None = None) -> Client:
    """A LangSmith client that redacts every run before upload. `api_key` None: $LANGSMITH_API_KEY.

    Also used by the evals (Step 3.6), with a key that can create datasets."""
    return Client(
        api_key=api_key,
        hide_inputs=redact,
        hide_outputs=redact,
        hide_metadata=redact,
        # Last step before upload: redact the whole run, not only inputs/outputs.
        process_buffered_run_ops=_redact_run_ops,
        run_ops_buffer_size=1,
    )


def get_client() -> Client | None:
    configure_tracing()
    return _client


@contextmanager
def traced(run_name: str | None = None, **metadata: Any) -> Iterator[TracingSettings]:
    """Trace LLM and graph calls in this block to LangSmith, redacted. No-op if tracing is off."""
    s = configure_tracing()
    if not s.active:
        with tracing_context(enabled=False):
            yield s
        return
    md = {k: str(v) for k, v in metadata.items()}
    if run_name:
        md["run_name"] = run_name
    with tracing_context(enabled=True, client=_client, project_name=s.project, metadata=md):
        yield s


def flush() -> None:
    """Wait for queued traces to be sent (call before a short script exits)."""
    if _client is not None:
        _client.flush()


def _reset_for_tests() -> None:
    global _settings, _client
    _settings, _client = None, None
