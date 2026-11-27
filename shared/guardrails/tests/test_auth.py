import pytest

from guardrails import AuthError, create_token, verify_token

SECRET = "s" * 40


def test_round_trip():
    p = verify_token(create_token("alice", ["adjuster"], secret=SECRET), secret=SECRET)
    assert p.subject == "alice" and p.roles == {"adjuster"} and p.has_any("adjuster", "auditor")


def test_wrong_secret_and_expired_tokens_are_rejected():
    with pytest.raises(AuthError):
        verify_token(create_token("alice", ["adjuster"], secret=SECRET), secret="t" * 40)
    with pytest.raises(AuthError):
        verify_token(create_token("alice", ["adjuster"], secret=SECRET, ttl_minutes=-1), secret=SECRET)


def test_unsigned_token_is_rejected():
    import jwt

    forged = jwt.encode({"sub": "x", "roles": ["adjuster"]}, key=None, algorithm="none")
    with pytest.raises(AuthError):
        verify_token(forged, secret=SECRET)


def test_short_or_missing_secret_fails_closed(monkeypatch):
    monkeypatch.delenv("JWT_SECRET", raising=False)
    with pytest.raises(AuthError):
        create_token("alice", ["adjuster"])
    with pytest.raises(AuthError):
        create_token("alice", ["adjuster"], secret="short")


def test_unknown_roles_cannot_be_minted():
    with pytest.raises(ValueError):
        create_token("alice", ["superuser"], secret=SECRET)
