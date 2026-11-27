"""Repo-wide pytest setup.

The top-level folder `orchestrator/` has the same name as the package inside it
(`orchestrator/orchestrator/`). In --import-mode=importlib, pytest names test
modules after their path (`orchestrator.tests.test_llm`) and registers an empty
`orchestrator` placeholder, which would shadow the real package. Importing the
real package first, here, prevents that.
"""

import orchestrator  # noqa: F401
