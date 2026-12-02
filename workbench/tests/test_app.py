"""The Streamlit app, run headless with AppTest against a fake orchestrator (Step 3.1)."""

import json
from pathlib import Path

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from workbench import api as api_mod
from workbench import session as ws

APP = str(Path(__file__).resolve().parents[1] / "app.py")
USERS = [{"user": "alice", "role": "adjuster"}, {"user": "sam", "role": "senior_adjuster"},
         {"user": "ada", "role": "auditor"}]
TOKENS = {u["user"]: f"tok-{u['user']}" for u in USERS}


class Orchestrator:
    """Records every request; answers like the real API (dev login on)."""

    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.dev_login = True
        self.down = False
        self.claims_status = 200

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        if self.down:
            raise httpx.ConnectError("refused")
        path = req.url.path
        if path == "/auth/demo-users":
            return httpx.Response(200, json=USERS) if self.dev_login else httpx.Response(404, json={"detail": "Not Found"})
        if path == "/auth/login":
            user = json.loads(req.content)["username"]
            role = {u["user"]: u["role"] for u in USERS}[user]
            return httpx.Response(200, json={"access_token": TOKENS[user], "token_type": "bearer",
                                             "expires_in": 1800, "user": user, "role": role})
        if path == "/claims":
            if self.claims_status != 200:
                return httpx.Response(self.claims_status, json={"detail": "invalid token"})
            return httpx.Response(200, json=[{"claim_id": "CLM-2026-1001"}, {"claim_id": "CLM-2026-1002"}])
        return httpx.Response(404, json={"detail": "Not Found"})

    def authorized(self) -> list[str]:
        return [r.headers.get("Authorization") for r in self.calls if r.url.path == "/claims"]


@pytest.fixture
def orch(monkeypatch):
    o = Orchestrator()
    monkeypatch.setattr(api_mod, "transport", httpx.MockTransport(o))
    return o


@pytest.fixture
def now(monkeypatch):
    t = {"v": 1_000_000.0}
    monkeypatch.setattr(ws, "clock", lambda: t["v"])
    return t


def start() -> AppTest:
    return AppTest.from_file(APP, default_timeout=10).run()


def texts(at: AppTest) -> str:
    parts = [e.value for kind in ("markdown", "caption", "title", "info", "warning", "error")
             for e in getattr(at, kind)]
    return "\n".join(str(p) for p in parts)


def sign_in(at: AppTest, user: str) -> AppTest:
    return at.button(key=f"login-{user}").click().run()


def test_signed_out_shows_the_demo_users_and_calls_nothing_with_a_token(orch):
    at = start()
    assert not at.exception
    assert [b.label for b in at.button] == ["Sign in as alice", "Sign in as sam", "Sign in as ada"]
    page = texts(at)
    assert "Synthetic data only" in page and "Everything an adjuster does" in page
    assert orch.authorized() == []


def test_dev_login_off_points_to_the_identity_provider(orch):
    orch.dev_login = False
    at = start()
    assert "managed by your identity provider" in texts(at)
    assert len(at.button) == 0


def test_api_not_reachable(orch):
    orch.down = True
    at = start()
    assert "not reachable" in at.error[0].value


def test_after_sign_in_the_queue_call_carries_the_token(orch):
    """Step 3.1 Done-when: log in, and the token is sent on API calls."""
    at = sign_in(start(), "sam")
    assert not at.exception
    assert at.title[0].value == "Claims"
    assert "**2** claims in the queue." in texts(at)
    assert orch.authorized() == ["Bearer tok-sam"]
    assert [m.value for m in at.sidebar.markdown] == ["**sam**  \nSenior adjuster"]
    login = next(r for r in orch.calls if r.url.path == "/auth/login")
    assert login.content == b'{"username":"sam"}'  # a user, never a role


def test_the_token_never_appears_on_the_page(orch):
    at = sign_in(start(), "sam")
    shown = texts(at) + "".join(m.value for m in at.sidebar.markdown)
    assert "sam" in shown and "tok-sam" not in shown


def test_sign_out(orch):
    at = sign_in(start(), "alice")
    at = at.button(key="sign_out").click().run()
    assert at.title[0].value == "Sign in"
    assert "You signed out." in texts(at)
    n = len(orch.authorized())
    at.run()
    assert len(orch.authorized()) == n  # nothing more sent with a token


def test_a_401_signs_out(orch):
    at = sign_in(start(), "alice")
    orch.claims_status = 401
    at.run()
    assert at.title[0].value == "Sign in"
    assert "no longer valid" in texts(at)


def test_idle_and_expiry_sign_out(orch, now):
    at = sign_in(start(), "alice")
    now["v"] += 15 * 60
    at.run()
    assert at.title[0].value == "Sign in" and "15 minutes without activity" in texts(at)

    at = sign_in(at, "alice")
    for _ in range(3):
        now["v"] += 10 * 60 - 1
        at.run()
        assert at.title[0].value == "Claims"  # activity keeps it until the token's 30 minutes
    now["v"] += 3
    at.run()
    assert at.title[0].value == "Sign in" and "session expired" in texts(at)


def test_audit_page_is_listed_for_auditors_only(orch):
    alice = sign_in(start(), "alice")
    with pytest.raises(ValueError, match=r"Known pages: \['[^,]*claims\.py'\]"):  # alice's only page is Claims
        alice.switch_page("views/audit.py")
    ada = sign_in(start(), "ada")
    ada.switch_page("views/audit.py").run()
    assert ada.title[0].value == "Audit"


def test_a_new_session_has_no_token(orch):
    sign_in(start(), "sam")
    fresh = start()  # a page refresh is a new Streamlit session
    assert fresh.title[0].value == "Sign in"


def test_api_text_is_shown_as_written():
    """Data and API messages go through plain(): no links, formatting, directives or HTML."""
    from workbench.ui import plain

    raw = "[click](https://evil.example) **x** :red[alert] :material/home: <b>hi</b> `c` # h"
    out = plain(raw)
    assert out.replace("\\", "") == raw  # nothing lost, only escaped
    for ch in "[]()*:<>`#":
        assert ch not in out.replace("\\" + ch, "")  # every special character is escaped
    assert plain("a\\b") == "a\\\\b"
