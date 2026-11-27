"""LLM provider switch with a PII check on every outgoing call.

    from orchestrator.llm import get_llm
    llm = get_llm()            # provider and model from .env
    llm.invoke("Say hello")

- Providers: groq (POC default), openai, anthropic, chosen with LLM_PROVIDER.
- Every call has a timeout, limited retries and an output-token cap.
- Every call passes the PiiGuard first: if the outgoing messages contain PII
  (SSN, phone, email, card, known member values...), the call is blocked
  before anything leaves the machine. Vault tokens (MBR-..., SSN-...) are fine.

This is the single point where data reaches an LLM vendor, so the "no raw
identifiers to the LLM" rule is enforced here, whatever the graph does upstream.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any

from langchain.chat_models import init_chat_model
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage

from sanitization import PiiDetector

PROVIDERS: dict[str, dict[str, str | None]] = {
    # provider: API key variable, default model (None: LLM_MODEL must be set)
    "groq": {"key": "GROQ_API_KEY", "model": "openai/gpt-oss-120b"},
    "anthropic": {"key": "ANTHROPIC_API_KEY", "model": "claude-sonnet-5-5"},
    "openai": {"key": "OPENAI_API_KEY", "model": None},
}


class LLMConfigError(Exception):
    """Unknown provider, missing API key or missing model. Never contains the key."""


class PiiBlockedError(Exception):
    """An outgoing LLM call contained PII and was not sent. Carries counts only."""

    def __init__(self, summary: dict[str, int]) -> None:
        self.summary = summary
        super().__init__(f"LLM call blocked: PII in outgoing messages {summary}")


@dataclass(frozen=True)
class LLMSettings:
    provider: str = "groq"
    model: str | None = None
    temperature: float = 0.0
    timeout_s: float = 30.0
    max_retries: int = 2
    max_tokens: int = 2048

    @classmethod
    def from_env(cls) -> "LLMSettings":
        return cls(
            provider=os.environ.get("LLM_PROVIDER", "groq").strip().lower(),
            model=os.environ.get("LLM_MODEL", "").strip() or None,
            timeout_s=float(os.environ.get("LLM_TIMEOUT_S", 30)),
            max_retries=int(os.environ.get("LLM_MAX_RETRIES", 2)),
            max_tokens=int(os.environ.get("LLM_MAX_TOKENS", 2048)),
        )

    def resolved_model(self) -> str:
        if self.provider not in PROVIDERS:
            raise LLMConfigError(f"LLM_PROVIDER must be one of {sorted(PROVIDERS)}, not {self.provider!r}")
        model = self.model or PROVIDERS[self.provider]["model"]
        if not model:
            raise LLMConfigError(f"set LLM_MODEL for provider {self.provider!r}")
        return model


def _message_text(m: BaseMessage) -> str:
    """Everything in a message that would be sent: text, content blocks and tool-call arguments."""
    parts: list[str] = []
    if isinstance(m.content, str):
        parts.append(m.content)
    else:
        for block in m.content:
            parts.append(block.get("text", "") if isinstance(block, dict) else str(block))
    for call in getattr(m, "tool_calls", None) or []:
        parts.append(json.dumps(call.get("args", {}), default=str))
    return "\n".join(parts)


class PiiGuard(BaseCallbackHandler):
    """Blocks a chat-model call whose messages contain PII. Fail closed.

    Runs in on_chat_model_start, before the provider is called. raise_error
    makes LangChain propagate the exception instead of logging it.
    """

    raise_error = True

    def __init__(self, detector: PiiDetector | None = None) -> None:
        self.detector = detector or PiiDetector()

    def check(self, messages: list[BaseMessage]) -> None:
        summary: dict[str, int] = {}
        for m in messages:
            for f in self.detector.detect(_message_text(m)):
                summary[f.entity_type.value] = summary.get(f.entity_type.value, 0) + 1
        if summary:
            raise PiiBlockedError(summary)

    def on_chat_model_start(self, serialized: dict[str, Any], messages: list[list[BaseMessage]], **kwargs: Any) -> None:
        for batch in messages:
            self.check(batch)


def get_llm(settings: LLMSettings | None = None, *, guard: PiiGuard | None = None) -> BaseChatModel:
    """The configured chat model, with limits and the PII guard attached.

    The guard is set on the model itself, so it stays in place after
    bind_tools() / with_structured_output() in later steps.
    """
    s = settings or LLMSettings.from_env()
    model = s.resolved_model()
    key_var = PROVIDERS[s.provider]["key"]
    if not os.environ.get(key_var):
        raise LLMConfigError(f"{key_var} is not set (needed for LLM_PROVIDER={s.provider}). Add it to .env")
    return init_chat_model(
        model,
        model_provider=s.provider,
        temperature=s.temperature,
        timeout=s.timeout_s,
        max_retries=s.max_retries,
        max_tokens=s.max_tokens,
        callbacks=[guard or PiiGuard()],
    )
