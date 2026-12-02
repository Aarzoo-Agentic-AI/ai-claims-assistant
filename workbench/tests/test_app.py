"""The Streamlit app, run headless with AppTest against a fake orchestrator (Steps 3.1, 3.2)."""

import json
from pathlib import Path

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from workbench import api as api_mod
from workbench import session as ws
from workbench.ui import plain

APP = str(Path(__file__).resolve().parents[1] / "app.py")
USERS = [{"user": "alice", "role": "adjuster"}, {"user": "sam", "role": "senior_adjuster"},
         {"user": "ada", "role": "auditor"}]
TOKENS = {u["user"]: f"tok-{u['user']}" for u in USERS}


def claim(cid, status, received, billed, member, high=False, flagged=False):
    return {"claim_id": cid, "member_token": member, "service_date": "2026-02-20", "received_date": received,
            "cpt_code": "99213", "billed_amount": billed, "status": status, "high_dollar": high,
            "notes_injection_flagged": flagged}


CLAIMS = [
    claim("CLM-2026-1003", "SUBMITTED", "2026-03-05", 12400.0, "MBR-0a1b2c3d4e5f", high=True),
    claim("CLM-2026-1002", "SUBMITTED", "2026-03-01", 180.0, "MBR-99887766aabb", flagged=True),
    claim("CLM-2026-1001", "SUBMITTED", "2026-03-01", 250.5, "MBR-0a1b2c3d4e5f"),
    claim("CLM-2026-0990", "PAID", "2026-01-10", 95.0, "MBR-1234567890ab"),
]


class Orchestrator:
    """Records every request; answers like the real API (dev login on)."""

    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.dev_login = True
        self.down = False
        self.claims_status = 200
        self.claims = list(CLAIMS)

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
                detail = "invalid token" if self.claims_status == 401 else "requires one of: adjuster"
                return httpx.Response(self.claims_status, json={"detail": detail})
            status = req.url.params.get("status")
            return httpx.Response(200, json=[c for c in self.claims if status in (None, c["status"])])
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
    assert "Showing 3 claims, oldest received first." in texts(at)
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
    at = at.button(key="queue_refresh").click().run()
    assert at.title[0].value == "Sign in"
    assert "no longer valid" in texts(at)
    for key in (ws.AUTH, "queue", "queue_status"):  # nothing of the session is left
        assert key not in at.session_state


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


# ------------------------------------------------------------ the queue (Step 3.2)


def claims_calls(orch) -> list[dict]:
    return [dict(r.url.params) for r in orch.calls if r.url.path == "/claims"]


def table(at: AppTest):
    return at.dataframe[0].value


def test_the_queue_shows_submitted_claims_by_default(orch):
    """Step 3.2 Done-when: the claims appear in the table."""
    at = sign_in(start(), "alice")
    assert claims_calls(orch) == [{"status": "SUBMITTED", "limit": "200"}]
    df = table(at)
    assert list(df.columns) == ["Claim ID", "Member", "CPT", "Billed", "Service date", "Received", "Status", "Flags"]
    assert list(df["Claim ID"]) == ["CLM-2026-1001", "CLM-2026-1002", "CLM-2026-1003"]  # oldest received first
    first = df.iloc[0].to_dict()
    assert (first["Member"], first["Billed"], first["Status"]) == ("MBR-…3d4e5f", 250.5, "Submitted")
    assert list(df["Flags"]) == ["", "Notes flagged", "Senior review"]
    assert "MBR-0a1b2c3d4e5f" not in df.to_string()  # never the full member token


def test_the_status_filter_asks_the_api(orch):
    at = sign_in(start(), "alice")
    at = at.button_group(key="queue_status").set_value("All").run()
    assert len(table(at)) == 4 and claims_calls(orch)[-1] == {"limit": "200"}
    at = at.button_group(key="queue_status").set_value("Paid").run()
    assert list(table(at)["Claim ID"]) == ["CLM-2026-0990"] and claims_calls(orch)[-1]["status"] == "PAID"
    at = at.button_group(key="queue_status").set_value("Pended").run()
    assert "No claims with this status." in texts(at) and len(at.dataframe) == 0


def test_the_queue_is_reused_until_refresh_or_a_minute(orch, now):
    at = sign_in(start(), "alice")
    at.run()
    now["v"] += 30
    at.run()
    assert len(claims_calls(orch)) == 1  # reruns don't fetch (and audit) the queue again
    at = at.button(key="queue_refresh").click().run()
    assert len(claims_calls(orch)) == 2
    now["v"] += 60
    at.run()
    assert len(claims_calls(orch)) == 3


def test_queue_errors(orch):
    at = sign_in(start(), "alice")
    orch.claims_status = 403
    at = at.button(key="queue_refresh").click().run()
    assert at.error[0].value == plain("requires one of: adjuster") and at.title[0].value == "Claims"
    orch.claims_status, orch.down = 200, True
    at = at.button(key="queue_refresh").click().run()
    assert "not reachable" in at.error[0].value
    assert at.button(key="queue_refresh")  # still there to try again
    orch.down = False
    at = at.button(key="queue_refresh").click().run()
    assert len(table(at)) == 3 and not at.error


def test_a_full_page_says_to_narrow_the_filter(orch):
    orch.claims = [claim(f"CLM-2026-{1000 + i}", "SUBMITTED", "2026-03-01", 10.0, "MBR-0a1b2c3d4e5f")
                   for i in range(200)]
    at = sign_in(start(), "alice")
    assert "Only the first 200 are shown" in texts(at)


def test_sign_out_leaves_no_claims_in_the_session(orch):
    at = sign_in(start(), "alice")
    assert "queue" in at.session_state
    at = at.button(key="sign_out").click().run()
    assert "queue" not in at.session_state and ws.AUTH not in at.session_state
    assert at.title[0].value == "Sign in"
