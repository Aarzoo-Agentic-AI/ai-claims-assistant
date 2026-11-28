"""LangSmith tracing: only through the redacting client, never env auto-tracing."""

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from orchestrator import tracing
from orchestrator.llm import PiiBlockedError, PiiGuard


@pytest.fixture(autouse=True)
def reset(monkeypatch):
    import requests

    for v in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING", "LANGSMITH_API_KEY", "LANGCHAIN_API_KEY"):
        monkeypatch.delenv(v, raising=False)

    def offline(self, method, url, *args, **kwargs):
        # A new LangSmith client asks the server for /info in the background. Answer it here:
        # these tests never touch the network (and the root conftest fails the run if they do).
        r = requests.Response()
        r.status_code, r._content, r.url = 200, b'{"version":"0.0.0"}', url
        r.headers["Content-Type"] = "application/json"
        return r

    monkeypatch.setattr(requests.Session, "request", offline)
    tracing._reset_for_tests()
    yield
    tracing._reset_for_tests()


def test_redact_replaces_pii_and_keeps_the_rest():
    payload = {
        "messages": [[{"type": "human", "content": "Member SSN 900-12-3456, phone (415) 555-0142, claim CLM-2026-1001"}]],
        "name": "getClaim",
        "member_token": "MBR-3f66933a909f",
    }
    out = tracing.redact(payload)
    text = out["messages"][0][0]["content"]
    assert "900-12-3456" not in text and "555-0142" not in text
    assert "[SSN]" in text and "[PHONE]" in text and "CLM-2026-1001" in text
    assert out["name"] == "getClaim" and out["member_token"] == "MBR-3f66933a909f"


def test_off_without_api_key(monkeypatch):
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    s = tracing.configure_tracing()
    assert s.enabled and not s.active and tracing.get_client() is None


def test_env_auto_tracing_is_switched_off(monkeypatch):
    import os

    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "dummy")
    s = tracing.configure_tracing()
    assert s.active
    assert all(os.environ[v] == "false" for v in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING"))


def _capture_uploads(client):
    """Replace the client's HTTP session: record the exact bytes it would upload, send nothing."""
    import requests

    received = []

    def fake_request(method, url, *args, **kwargs):
        body = kwargs.get("data") or b""
        if hasattr(body, "read"):
            body = body.read()
        received.append(body.encode() if isinstance(body, str) else bytes(body or b""))
        r = requests.Response()
        r.status_code, r._content, r.url = 200, b'{"version":"0.0.0"}', url
        r.headers["Content-Type"] = "application/json"
        return r

    client.session.request = fake_request
    return received


def test_uploaded_bytes_contain_no_pii(monkeypatch):
    """End to end at the network boundary: inputs, outputs, model settings, metadata,
    serialized model and errors are all redacted. (A test that only checked
    inputs/outputs passed while model settings still leaked.)"""
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "dummy")
    tracing.configure_tracing()
    received = _capture_uploads(tracing.get_client())
    # The fake model's canned reply is copied into invocation_params, metadata and serialized.
    llm = FakeListChatModel(responses=["Hello! Your SSN 900-12-3456 is on file.", "again"], callbacks=[PiiGuard()])

    llm.invoke("outside traced(): not traced")
    tracing.flush()
    assert received == []

    with tracing.traced(run_name="test", claim_id="CLM-2026-1001"):
        llm.invoke("Say hello")
        with pytest.raises(PiiBlockedError):
            llm.invoke("Member SSN 900-12-3456")  # blocked call: its input is traced as an error run
    tracing.flush()
    blob = b"".join(received)
    assert blob, "nothing was uploaded"
    assert b"900-12-3456" not in blob
    assert b"[SSN]" in blob and b"Say hello" in blob and b"CLM-2026-1001" in blob


def test_redact_run_keeps_ids_and_timestamps():
    run = {
        "id": "01a21c02-51cf-72e7-a3a3-0699e21f1344",
        "dotted_order": "20261127T075723850354Z01a21c02-51cf-72e7-a3a3-0699e21f1344",
        "start_time": "2026-11-27T07:57:23.850354+00:00",
        "inputs": {"q": "SSN 900-12-3456"},
        "extra": {"invocation_params": {"responses": ["call (415) 555-0142"]}},
        "error": "failed for SSN 900-12-3456",
    }
    out = tracing.redact_run(run)
    assert {k: out[k] for k in ("id", "dotted_order", "start_time")} == {k: run[k] for k in ("id", "dotted_order", "start_time")}
    assert "900-12-3456" not in str(out) and "555-0142" not in str(out)


def test_traced_is_a_noop_when_off():
    with tracing.traced(run_name="x") as s:
        assert not s.active


def test_nothing_is_traced_outside_traced_even_if_env_turns_tracing_on(monkeypatch):
    """Regression: the services' main.py modules load .env at import. In a test run,
    that put LANGSMITH_TRACING=true and the real key into the process, and tool calls
    made outside traced() were auto-traced by LangChain's default (unredacted) client.
    LangSmith caches env reads, so the env has to be overridden by its global setting."""
    import langsmith
    import requests
    from langchain_core.tools import tool
    from langchain_core.tracers.langchain import wait_for_all_tracers
    from langsmith import utils as ls_utils

    sent = []

    def capture(self, method, url, *args, **kwargs):
        sent.append(url)
        r = requests.Response()
        r.status_code, r._content = 200, b"{}"
        return r

    monkeypatch.setattr(requests.Session, "request", capture)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "lsv2_fake_test_key")
    ls_utils.get_env_var.cache_clear()
    assert ls_utils.get_env_var("TRACING") == "true"  # the env now says: trace, and it is cached

    @tool
    def echo(text: str) -> str:
        """Echo the text."""
        return text

    def run_untraced():
        echo.invoke({"text": "Member SSN 900-12-3456"})
        FakeListChatModel(responses=["ok"]).invoke("hello")
        wait_for_all_tracers()

    try:
        # Control: without the global switch the same calls ARE uploaded, so this test can see a leak.
        langsmith.configure(enabled=None)
        run_untraced()
        assert any("smith.langchain.com" in u for u in sent)

        sent.clear()
        tracing.block_auto_tracing()  # what importing orchestrator does
        run_untraced()
        assert sent == []
    finally:
        tracing.block_auto_tracing()
        ls_utils.get_env_var.cache_clear()
