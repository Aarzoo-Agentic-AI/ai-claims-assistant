"""A sandbox with a fast offline embedder (no model download), shared by the module's tests."""

import hashlib
import math
import re

import pytest


class HashEmbedder:
    name = "test-hash-embedder"

    def __call__(self, texts):
        out = []
        for t in texts:
            v = [0.0] * 256
            for w in re.findall(r"[a-z0-9]+", t.lower()):
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % 256] += 1.0
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        return out


@pytest.fixture(autouse=True)
def no_tracing(monkeypatch):
    from orchestrator import tracing

    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    for v in ("LANGSMITH_API_KEY", "LANGCHAIN_API_KEY", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING",
              "LANGSMITH_EVAL_API_KEY"):
        monkeypatch.delenv(v, raising=False)
    tracing._reset_for_tests()
    yield
    tracing._reset_for_tests()


@pytest.fixture(scope="module")
def sandbox():
    from evals.sandbox import Sandbox

    with Sandbox(embedder_factory=HashEmbedder) as sb:
        yield sb
