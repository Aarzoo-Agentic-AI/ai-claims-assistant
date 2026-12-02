"""The signed-in session (Step 3.1): kept in Streamlit's server-side session state only.

The token never reaches the browser: no cookie, no browser storage, no URL. A page
refresh opens a new Streamlit session, so it means signing in again.

Automatic sign-out (HIPAA §164.312(a)(2)(iii)), checked on every rerun and by a
30-second timer in the app:
- `expired`: the token's lifetime (30 minutes) is over
- `idle`: no interaction for 15 minutes (the timer's own checks don't count)
- `unauthorized`: the API answered 401

Signing out, for any reason, clears all of the session's data, not just the token.
"""

from __future__ import annotations

import time
from collections.abc import MutableMapping
from dataclasses import dataclass, field
from typing import Any

from .api import Api

IDLE_S = 15 * 60
AUTH = "auth"
LOGOUT = "logout_reason"

clock = time.time  # tests replace it

LOGOUT_MESSAGES = {
    "signed_out": "You signed out.",
    "expired": "Your session expired. Please sign in again.",
    "idle": "You were signed out after 15 minutes without activity.",
    "unauthorized": "Your session is no longer valid. Please sign in again.",
}

State = MutableMapping[str, Any]


@dataclass
class Session:
    user: str
    role: str
    token: str = field(repr=False)
    expires_at: float
    last_activity: float


def current(state: State) -> Session | None:
    s = state.get(AUTH)
    return s if isinstance(s, Session) else None


def api_for(state: State) -> Api:
    """An API client for this session; a 401 signs it out."""

    def token() -> str | None:
        s = current(state)
        return s.token if s else None

    return Api(token=token, on_unauthorized=lambda: sign_out(state, "unauthorized"))


def sign_in(state: State, username: str) -> Session:
    """Log in as a demo user. The role comes from the API's answer, never from the page."""
    out = api_for(state).login(username)
    now = clock()
    s = Session(user=out["user"], role=out["role"], token=out["access_token"],
                expires_at=now + int(out["expires_in"]), last_activity=now)
    state[AUTH] = s
    state.pop(LOGOUT, None)
    return s


def sign_out(state: State, reason: str = "signed_out") -> None:
    """Ends the session and clears everything it held (claims, filters, reviews), keeping only the reason."""
    if current(state) is None:
        return
    for key in list(state.keys()):
        del state[key]
    state[LOGOUT] = reason


def enforce(state: State, *, activity: bool) -> Session | None:
    """End the session if it expired or sat idle; otherwise record the activity (if any)."""
    s = current(state)
    if s is None:
        return None
    now = clock()
    if now >= s.expires_at:
        sign_out(state, "expired")
        return None
    if now - s.last_activity >= IDLE_S:
        sign_out(state, "idle")
        return None
    if activity:
        s.last_activity = now
    return s
