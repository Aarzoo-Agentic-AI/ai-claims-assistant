"""HTTP access from the agent to the three services.

- One httpx client per service, with a timeout and one retry for timeouts,
  connection errors and 502/503/504. Every call the agent makes is read-only,
  so a retry is safe.
- The agent calls as itself: a short-lived `claims_agent` token, minted here
  and refreshed before it expires. (Production: a workload identity from the IdP.)
- The reviewer the agent works for goes in `X-On-Behalf-Of`. It comes from the
  run context, never from the LLM.
- Failures become a ToolError with a short code. Response bodies are never
  passed on, so service internals never reach the prompt.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any, Mapping

import httpx

from guardrails import create_token

SERVICES = ("claims", "customer", "policy")
_RETRY_STATUS = {502, 503, 504}
_STATUS_CODES = {
    400: "invalid_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    422: "invalid_request",
}


class ToolError(Exception):
    """A tool call that failed. `code` is safe to show to the LLM; nothing else is."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)

    def as_dict(self) -> dict[str, str]:
        out = {"error": self.code}
        if self.detail:
            out["detail"] = self.detail
        return out


@dataclass(frozen=True)
class ServiceSettings:
    claims_url: str = "http://localhost:8001"
    customer_url: str = "http://localhost:8002"
    policy_url: str = "http://localhost:8003"
    jwt_secret: str | None = None  # None: $JWT_SECRET
    agent_subject: str = "claims-agent"
    token_ttl_minutes: int = 5
    timeout_s: float = 10.0
    retries: int = 1

    @classmethod
    def from_env(cls) -> "ServiceSettings":
        return cls(
            claims_url=os.environ.get("CLAIMS_API_URL", cls.claims_url),
            customer_url=os.environ.get("CUSTOMER_API_URL", cls.customer_url),
            policy_url=os.environ.get("POLICY_RAG_URL", cls.policy_url),
            jwt_secret=os.environ.get("JWT_SECRET") or None,
            timeout_s=float(os.environ.get("TOOL_TIMEOUT_S", cls.timeout_s)),
        )

    def url(self, service: str) -> str:
        return {"claims": self.claims_url, "customer": self.customer_url, "policy": self.policy_url}[service]


class ServiceClients:
    """The agent's HTTP clients. `http` replaces a service's client (tests pass FastAPI TestClients)."""

    def __init__(self, settings: ServiceSettings | None = None, *, http: Mapping[str, httpx.Client] | None = None) -> None:
        self.settings = settings or ServiceSettings.from_env()
        given = dict(http or {})
        unknown = set(given) - set(SERVICES)
        if unknown:
            raise ValueError(f"unknown services: {sorted(unknown)}")
        self._own = [s for s in SERVICES if s not in given]
        self._http = {
            s: given.get(s) or httpx.Client(base_url=self.settings.url(s), timeout=self.settings.timeout_s)
            for s in SERVICES
        }
        self._token: str | None = None
        self._token_expires = 0.0

    # ------------------------------------------------------------ identity

    def agent_token(self) -> str:
        """The agent's own token, re-minted when less than a minute is left."""
        if self._token is None or time.monotonic() > self._token_expires - 60:
            s = self.settings
            self._token = create_token(s.agent_subject, ["claims_agent"], secret=s.jwt_secret, ttl_minutes=s.token_ttl_minutes)
            self._token_expires = time.monotonic() + s.token_ttl_minutes * 60
        return self._token

    # ------------------------------------------------------------ requests

    def request(
        self,
        service: str,
        method: str,
        path: str,
        *,
        on_behalf_of: str,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        headers = {"Authorization": f"Bearer {self.agent_token()}", "X-On-Behalf-Of": on_behalf_of}
        params = {k: v for k, v in (params or {}).items() if v is not None}
        attempts = 1 + max(0, self.settings.retries)
        for attempt in range(attempts):
            last = attempt == attempts - 1
            try:
                # The timeout is set on each client (see __init__).
                r = self._http[service].request(method, path, params=params, json=json, headers=headers)
            except httpx.TimeoutException:
                if last:
                    raise ToolError("timeout", f"{service} did not answer in time")
                continue
            except httpx.TransportError:
                if last:
                    raise ToolError("service_unavailable", f"{service} is not reachable")
                continue
            if r.status_code in _RETRY_STATUS and not last:
                continue
            if r.status_code >= 500:
                raise ToolError("service_unavailable", f"{service} returned an error")
            if r.status_code >= 400:
                raise ToolError(_STATUS_CODES.get(r.status_code, "request_failed"))
            try:
                return r.json()
            except ValueError:
                raise ToolError("bad_response", f"{service} returned invalid JSON")
        raise ToolError("service_unavailable")  # not reached

    def get(self, service: str, path: str, *, on_behalf_of: str, params: dict[str, Any] | None = None) -> Any:
        return self.request(service, "GET", path, on_behalf_of=on_behalf_of, params=params)

    def post(self, service: str, path: str, *, on_behalf_of: str, json: Any) -> Any:
        return self.request(service, "POST", path, on_behalf_of=on_behalf_of, json=json)

    def as_reviewer(self, method: str, path: str, *, token: str, json: Any = None) -> tuple[int, Any]:
        """A claims-api call made with a human reviewer's own token (Step 2.6), never the agent's.

        Returns (HTTP status, JSON body or None) instead of raising, so the reviewer can be
        told why claims-api refused. No retry: a status change is not read-only (a repeat
        after a lost answer is handled by the caller, see hitl.apply_decision).
        Status 0 means the service could not be reached.
        """
        return self.as_user("claims", method, path, token=token, json=json)

    def as_user(self, service: str, method: str, path: str, *, token: str, json: Any = None,
                params: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> tuple[int, Any]:
        """A call with a person's own token (the workbench API, Step 2.8), so the service sees,
        checks and audits that person. Same contract as as_reviewer: (status, body), 0 if unreachable."""
        params = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            r = self._http[service].request(method, path, json=json, params=params,
                                            headers={**(headers or {}), "Authorization": f"Bearer {token}"})
        except httpx.HTTPError:
            return 0, None
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, None

    def close(self) -> None:
        for s in self._own:
            self._http[s].close()

    def __enter__(self) -> "ServiceClients":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
