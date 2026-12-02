"""The orchestrator client and the session, without Streamlit (Step 3.1)."""

import httpx
import pytest

from workbench import api as api_mod
from workbench import session as ws
from workbench.api import Api, ApiError


@pytest.fixture
def server(monkeypatch):
    """A fake orchestrator: records requests; `answer` decides the reply."""
    calls: list[httpx.Request] = []
    answer = {"fn": lambda req: httpx.Response(200, json=[])}

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return answer["fn"](req)

    monkeypatch.setattr(api_mod, "transport", httpx.MockTransport(handler))
    monkeypatch.setenv("ORCHESTRATOR_URL", "http://api.test/")
    return calls, answer


class Signal:
    def __init__(self):
        self.count = 0

    def __call__(self):
        self.count += 1


def client(token="tok-123"):
    sig = Signal()
    return Api(token=lambda: token, on_unauthorized=sig), sig


# ------------------------------------------------------------------ client


def test_bearer_on_authenticated_calls_and_no_store(server):
    calls, _ = server
    api, _ = client()
    api.list_claims(status="SUBMITTED", limit=5)
    r = calls[0]
    assert str(r.url) == "http://api.test/claims?status=SUBMITTED&limit=5"
    assert r.headers["Authorization"] == "Bearer tok-123"
    assert r.headers["Cache-Control"] == "no-store"


def test_no_token_to_login_demo_users_or_health(server):
    calls, answer = server
    answer["fn"] = lambda req: httpx.Response(200, json={})
    api, _ = client()
    api.login("alice"), api.demo_users(), api.health()
    assert all("Authorization" not in r.headers for r in calls)
    assert calls[0].content == b'{"username":"alice"}'


def test_without_a_session_no_call_is_made(server):
    calls, _ = server
    api, sig = client(token=None)
    with pytest.raises(ApiError) as e:
        api.list_claims()
    assert e.value.status == 401 and calls == [] and sig.count == 1


def test_a_401_ends_the_session(server):
    _, answer = server
    answer["fn"] = lambda req: httpx.Response(401, json={"detail": "invalid token"})
    api, sig = client()
    with pytest.raises(ApiError) as e:
        api.list_claims()
    assert (e.value.status, str(e.value), sig.count) == (401, "invalid token", 1)


def test_a_401_from_login_ends_nothing(server):
    _, answer = server
    answer["fn"] = lambda req: httpx.Response(401, json={"detail": "unknown user"})
    api, sig = client()
    with pytest.raises(ApiError, match="unknown user"):
        api.login("mallory")
    assert sig.count == 0


def test_keeps_the_orchestrators_refusal_text():
    assert str(ApiError(403, "requires one of: auditor")) == "requires one of: auditor"
    refusal = {"outcome": "forbidden", "detail": "high-dollar claim: a senior adjuster must decide",
               "awaiting_decision": True}
    e = ApiError(403, refusal)
    assert str(e) == "high-dollar claim: a senior adjuster must decide" and e.detail == refusal
    assert str(ApiError(502, None)) == "Request failed (502)"


def test_unreachable_api_is_status_0(server):
    _, answer = server

    def down(req):
        raise httpx.ConnectError("refused")

    answer["fn"] = down
    with pytest.raises(ApiError) as e:
        client()[0].health()
    assert (e.value.status, str(e.value)) == (0, "The orchestrator API is not reachable")


def test_no_cookies_are_kept_between_calls(server):
    calls, answer = server
    answer["fn"] = lambda req: httpx.Response(200, json=[], headers={"Set-Cookie": "sid=abc; Path=/"})
    api, _ = client()
    api.list_claims(), api.list_claims()
    assert "cookie" not in calls[1].headers


# ------------------------------------------------------------------ session


LOGIN = {"access_token": "tok-alice", "token_type": "bearer", "expires_in": 1800, "user": "alice", "role": "adjuster"}


@pytest.fixture
def now(monkeypatch):
    t = {"v": 1_000_000.0}
    monkeypatch.setattr(ws, "clock", lambda: t["v"])
    return t


def test_sign_in_takes_the_role_from_the_api(server, now):
    _, answer = server
    answer["fn"] = lambda req: httpx.Response(200, json=LOGIN)
    state: dict = {ws.LOGOUT: "idle"}
    s = ws.sign_in(state, "alice")
    assert (s.user, s.role, s.token, s.expires_at) == ("alice", "adjuster", "tok-alice", now["v"] + 1800)
    assert ws.current(state) is s and ws.LOGOUT not in state
    assert "tok-alice" not in repr(s)


def test_expiry_and_idle_sign_out(server, now):
    _, answer = server
    answer["fn"] = lambda req: httpx.Response(200, json=LOGIN)
    state: dict = {}
    ws.sign_in(state, "alice")
    for step in (600, 600, 599):  # activity every 10 minutes keeps the session...
        now["v"] += step
        assert ws.enforce(state, activity=True) is not None
    now["v"] += 1  # ...until the token expires at 30 minutes
    assert ws.enforce(state, activity=True) is None and state[ws.LOGOUT] == "expired"

    ws.sign_in(state, "alice")
    now["v"] += 14 * 60
    assert ws.enforce(state, activity=False) is not None  # the timer's check is not activity
    now["v"] += 60
    assert ws.enforce(state, activity=False) is None and state[ws.LOGOUT] == "idle"


def test_a_401_through_the_session_signs_out(server, now):
    _, answer = server
    answer["fn"] = lambda req: httpx.Response(200, json=LOGIN)
    state: dict = {}
    ws.sign_in(state, "alice")
    answer["fn"] = lambda req: httpx.Response(401, json={"detail": "invalid token"})
    with pytest.raises(ApiError):
        ws.api_for(state).list_claims()
    assert ws.current(state) is None and state[ws.LOGOUT] == "unauthorized"


def test_sign_out_without_a_session_leaves_no_message():
    state: dict = {}
    ws.sign_out(state)
    assert state == {}
