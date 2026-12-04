"""Orchestrator API client (Step 3.1). Runs on the Streamlit server, never in the browser.

    api = Api(token=lambda: session.token, on_unauthorized=sign_out)
    api.list_claims(status="SUBMITTED")

- `Authorization: Bearer` on every call but health, demo users and login. With no
  session it does not call the API at all: `on_unauthorized`, then a 401.
- A 401 on an authenticated call ends the session (`on_unauthorized`).
- `ApiError` keeps the orchestrator's own message, including structured refusals
  (`{"detail": {"outcome": ..., "detail": "a senior adjuster must decide"}}`).
- Response bodies are never logged: claims and recommendations are PHI.
- No cookies are kept between calls (a new client each call); `no-store` asked.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

DEFAULT_URL = "http://localhost:8000"
TIMEOUT_S = 15.0

# Tests set this to an httpx.MockTransport; None means the network.
transport: httpx.BaseTransport | None = None


def api_url() -> str:
    return os.environ.get("ORCHESTRATOR_URL", DEFAULT_URL).rstrip("/")


class ApiError(Exception):
    """A failed call: `status` (0 = not reachable) and the API's own message."""

    def __init__(self, status: int, detail: Any = None):
        self.status = status
        self.detail = detail
        super().__init__(self.describe(status, detail))

    @staticmethod
    def describe(status: int, detail: Any) -> str:
        if isinstance(detail, str) and detail:
            return detail
        if isinstance(detail, dict) and isinstance(detail.get("detail"), str):
            return detail["detail"]
        return f"Request failed ({status})"


@dataclass
class Api:
    token: Callable[[], str | None]
    on_unauthorized: Callable[[], None]

    def _call(self, method: str, path: str, *, auth: bool = True, params: dict | None = None,
              json: Any = None) -> Any:
        headers = {"Accept": "application/json", "Cache-Control": "no-store"}
        if auth:
            tok = self.token()
            if not tok:
                self.on_unauthorized()
                raise ApiError(401, "Not signed in")
            headers["Authorization"] = f"Bearer {tok}"
        params = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            with httpx.Client(base_url=api_url(), timeout=TIMEOUT_S, transport=transport) as c:
                r = c.request(method, path, params=params or None, json=json, headers=headers)
        except httpx.HTTPError:
            raise ApiError(0, "The orchestrator API is not reachable") from None
        try:
            body = r.json()
        except ValueError:
            body = None
        if r.status_code >= 400:
            if r.status_code == 401 and auth:
                self.on_unauthorized()
            raise ApiError(r.status_code, body.get("detail") if isinstance(body, dict) else None)
        return body

    # ---------------------------------------------------------------- no token

    def health(self) -> dict:
        return self._call("GET", "/health", auth=False)

    def demo_users(self) -> list[dict]:
        return self._call("GET", "/auth/demo-users", auth=False)

    def login(self, username: str) -> dict:
        return self._call("POST", "/auth/login", auth=False, json={"username": username})

    # ---------------------------------------------------------------- with your token

    def list_claims(self, status: str | None = None, limit: int | None = None) -> list[dict]:
        return self._call("GET", "/claims", params={"status": status, "limit": limit})

    def get_claim(self, claim_id: str) -> dict:
        return self._call("GET", f"/claims/{claim_id}")

    def latest_review(self, claim_id: str) -> dict | None:
        """The claim's latest review, or None if it has never been reviewed."""
        try:
            return self._call("GET", f"/claims/{claim_id}/review")
        except ApiError as e:
            if e.status == 404:
                return None
            raise

    def start_review(self, claim_id: str) -> dict:
        """202 {thread_id, claim_id, status: queued, poll}."""
        return self._call("POST", f"/agent/run/{claim_id}")

    def get_review(self, thread_id: str) -> dict:
        return self._call("GET", f"/agent/{thread_id}")

    def audit_trail(self, claim_id: str) -> dict:
        """Auditor only (Step 3.5): {claim_id, entries, related, related_complete, chain}. Reading it is audited."""
        return self._call("GET", "/audit", params={"claim_id": claim_id})

    def decide(self, thread_id: str, action: str, reason: str) -> dict:
        """The human decision (Step 3.4). Only {action, reason}: the reviewer is this token's subject."""
        return self._call("POST", f"/agent/{thread_id}/resume", json={"action": action, "reason": reason})
