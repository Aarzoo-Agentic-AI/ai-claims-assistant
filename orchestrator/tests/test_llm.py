"""LLM provider switch and PII guard. No API keys or network needed (fake chat model),
except the last test, which runs only if GROQ_API_KEY is set."""

import os

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from orchestrator.llm import LLMConfigError, LLMSettings, PiiBlockedError, PiiGuard, get_llm
from sanitization import EntityType, PiiDetector


@pytest.fixture
def keys(monkeypatch):
    for var in ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(var, "test-key")


def guarded_fake(*responses, guard=None):
    return FakeListChatModel(responses=list(responses) or ["ok"], callbacks=[guard or PiiGuard()])


# ------------------------------------------------------- provider switch


@pytest.mark.parametrize(
    "provider, model, cls",
    [
        ("groq", None, "ChatGroq"),
        ("anthropic", None, "ChatAnthropic"),
        ("openai", "test-model", "ChatOpenAI"),
    ],
)
def test_provider_switch(keys, provider, model, cls):
    llm = get_llm(LLMSettings(provider=provider, model=model))
    assert type(llm).__name__ == cls
    assert llm.temperature <= 1e-6  # ChatGroq maps 0 to 1e-8
    assert llm.max_retries == 2
    assert any(isinstance(cb, PiiGuard) for cb in llm.callbacks)


def test_defaults(keys):
    assert LLMSettings(provider="groq").resolved_model() == "openai/gpt-oss-120b"
    assert LLMSettings(provider="anthropic").resolved_model() == "claude-sonnet-5-5"
    assert get_llm(LLMSettings(provider="groq")).model_name == "openai/gpt-oss-120b"


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", " Groq ")
    monkeypatch.setenv("LLM_MODEL", "llama-3.1-8b-instant")
    monkeypatch.setenv("LLM_MAX_TOKENS", "512")
    s = LLMSettings.from_env()
    assert (s.provider, s.model, s.max_tokens) == ("groq", "llama-3.1-8b-instant", 512)


def test_unknown_provider_is_rejected(keys):
    with pytest.raises(LLMConfigError, match="must be one of"):
        get_llm(LLMSettings(provider="someone-else"))


def test_openai_needs_a_model(keys):
    with pytest.raises(LLMConfigError, match="set LLM_MODEL"):
        get_llm(LLMSettings(provider="openai"))


def test_missing_key_fails_clearly(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(LLMConfigError, match="GROQ_API_KEY is not set"):
        get_llm(LLMSettings(provider="groq"))


# ------------------------------------------------------------ PII guard


@pytest.mark.parametrize(
    "text, entity",
    [
        ("Member SSN 900-12-3456 needs review", "SSN"),
        ("Call the member at (415) 555-0142", "PHONE"),
        ("Email jane.doe@example.com about it", "EMAIL"),
        ("Card 4111 1111 1111 1111 on file", "CREDIT_CARD"),
    ],
)
def test_guard_blocks_pii_before_sending(text, entity):
    llm = guarded_fake("should never be returned")
    with pytest.raises(PiiBlockedError) as exc:
        llm.invoke(text)
    assert entity in exc.value.summary
    assert "900-12-3456" not in str(exc.value) and "555-0142" not in str(exc.value)  # counts only


def test_guard_allows_tokens_and_claim_data():
    llm = guarded_fake("ok")
    msg = (
        "Claim CLM-2026-1031 for member MBR-3f66933a909f, CPT 99213, ICD-10 I10, billed $150. "
        "Notes: Pt NAM-f5e7b176c771 called. SSN SSN-6176b6f0d138, DOB DOB-1b617409cb1d. "
        "Policy GOLD-PPO-EOC-2026 §7.2: claims must be filed within 90 days."
    )
    assert llm.invoke(msg).content == "ok"


def test_guard_checks_every_message_type():
    guard = PiiGuard()
    clean = [SystemMessage("You review claims."), HumanMessage("Review CLM-2026-1001.")]
    guard.check(clean)
    for leaky in (
        SystemMessage("Context: SSN 900-12-3456"),
        ToolMessage('{"phone": "(415) 555-0142"}', tool_call_id="t1"),
        AIMessage("", tool_calls=[{"name": "getClaim", "args": {"q": "SSN 900-12-3456"}, "id": "c1"}]),
        HumanMessage(content=[{"type": "text", "text": "email jane.doe@example.com"}]),
    ):
        with pytest.raises(PiiBlockedError):
            guard.check([*clean, leaky])


def test_guard_with_known_values():
    det = PiiDetector()
    det.add_known_values(EntityType.PERSON_NAME, ["Austin Holland"])
    llm = guarded_fake("ok", guard=PiiGuard(det))
    with pytest.raises(PiiBlockedError) as exc:
        llm.invoke("The member Austin Holland called.")
    assert exc.value.summary == {"PERSON_NAME": 1}


def test_guard_stays_on_after_bind(keys):
    llm = get_llm(LLMSettings(provider="groq"))
    bound = llm.bind(stop=["\n"])
    with pytest.raises(PiiBlockedError):
        bound.invoke("SSN 900-12-3456")  # blocked before any network call


# ------------------------------------------------------------ live (optional)


@pytest.mark.skipif(not os.environ.get("GROQ_API_KEY"), reason="GROQ_API_KEY not set")
def test_live_groq_hello():
    reply = get_llm(LLMSettings(provider="groq")).invoke("Reply with the single word: hello")
    assert "hello" in reply.content.lower()
