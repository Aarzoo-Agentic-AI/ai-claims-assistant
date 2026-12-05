"""Repo-wide pytest setup.

1. The top-level folder `orchestrator/` has the same name as the package inside it
   (`orchestrator/orchestrator/`). In --import-mode=importlib, pytest names test
   modules after their path (`orchestrator.tests.test_llm`) and registers an empty
   `orchestrator` placeholder, which would shadow the real package. Importing the
   real package first, here, prevents that. (It also switches off LangSmith's
   env-based auto-tracing for the whole test run: see orchestrator/tracing.py.)

2. Tests never upload to LangSmith. The services load .env at import, so a test
   run can hold a real LANGSMITH_API_KEY. Any request to a LangSmith host is
   blocked here and fails the run. Tests that check uploads intercept them first.

3. The audit log (Step 2.7) uses a test key and a throwaway database, set before
   anything loads .env (load_dotenv never overrides), so tests never write to
   data/local/audit.db or use the real AUDIT_KEY.
"""

import os
import tempfile
from urllib.parse import urlparse

os.environ["AUDIT_KEY"] = "test-audit-key-" + "k" * 40
os.environ["AUDIT_DB"] = os.path.join(tempfile.mkdtemp(prefix="audit-tests-"), "audit.db")

import requests  # noqa: E402

import orchestrator  # noqa: E402,F401
import workbench  # noqa: E402,F401  (same folder/package name as orchestrator: see 1.)
import evals  # noqa: E402,F401  (same again)

_blocked: list[str] = []
_original_request = requests.Session.request


def _is_langsmith(url: str) -> bool:
    host = (urlparse(str(url)).hostname or "").lower()
    endpoint = urlparse(os.environ.get("LANGSMITH_ENDPOINT", "")).hostname
    return host.endswith("smith.langchain.com") or (endpoint is not None and host == endpoint.lower())


def _guarded_request(self, method, url, *args, **kwargs):
    if _is_langsmith(url):
        test = os.environ.get("PYTEST_CURRENT_TEST", "?").split(" ")[0]
        _blocked.append(f"{method} {urlparse(str(url)).path} ({test})")
        raise RuntimeError("tests must never upload to LangSmith")
    return _original_request(self, method, url, *args, **kwargs)


requests.Session.request = _guarded_request


def pytest_sessionfinish(session, exitstatus):
    if _blocked:
        print(f"\nERROR: {len(_blocked)} request(s) to LangSmith were attempted and blocked: {sorted(set(_blocked))}")
        session.exitstatus = 1
