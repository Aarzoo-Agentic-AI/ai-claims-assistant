import pytest
from cryptography.fernet import Fernet

from tokenization import (
    TokenKind,
    TokenNotFoundError,
    TokenVault,
    TokenVaultError,
)


@pytest.fixture
def key() -> str:
    return Fernet.generate_key().decode()


@pytest.fixture
def vault(key):
    v = TokenVault(":memory:", key)
    yield v
    v.close()


def test_round_trip(vault):
    token = vault.tokenize("900-12-3456", TokenKind.SSN)
    assert TokenVault.is_token(token)
    assert token.startswith("SSN-")
    assert vault.detokenize(token, actor="adjuster-1", purpose="claim-review") == "900-12-3456"


def test_deterministic_and_normalized(vault):
    assert vault.tokenize("900-12-3456", "SSN") == vault.tokenize("900123456", "SSN")
    assert vault.tokenize("Jane.Doe@Example.com", TokenKind.EMAIL) == vault.tokenize(
        "jane.doe@example.com", TokenKind.EMAIL
    )
    assert vault.tokenize("+1 (555) 123-4567", "PHONE") == vault.tokenize("555.123.4567", "PHONE")


def test_kind_accepts_name_or_prefix(vault):
    assert vault.tokenize("M-100001", "MEMBER_ID") == vault.tokenize("M-100001", "MBR")


def test_same_value_different_kind_gives_different_token(vault):
    a = vault.tokenize("100001", TokenKind.MRN)
    b = vault.tokenize("100001", TokenKind.MEMBER_ID)
    assert a.split("-")[1] != b.split("-")[1]


def test_different_keys_give_different_tokens(key):
    with TokenVault(key=key) as a, TokenVault(key=Fernet.generate_key()) as b:
        assert a.tokenize("Jane Doe", "NAME") != b.tokenize("Jane Doe", "NAME")


def test_tokenizing_a_token_is_noop(vault):
    token = vault.tokenize("Jane Doe", TokenKind.NAME)
    assert vault.tokenize(token, TokenKind.NAME) == token


def test_no_plaintext_on_disk(tmp_path, key):
    path = tmp_path / "vault.db"
    with TokenVault(path, key) as v:
        v.tokenize("Jane Doe", TokenKind.NAME)
        v.tokenize("900-12-3456", TokenKind.SSN)
    data = path.read_bytes()
    assert b"Jane Doe" not in data
    assert b"900-12-3456" not in data


def test_persists_across_instances(tmp_path, key):
    path = tmp_path / "vault.db"
    with TokenVault(path, key) as v:
        token = v.tokenize("M-100001", TokenKind.MEMBER_ID)
    with TokenVault(path, key) as v:
        assert v.detokenize(token, actor="u1", purpose="test") == "M-100001"


def test_wrong_key_cannot_decrypt(tmp_path, key):
    path = tmp_path / "vault.db"
    with TokenVault(path, key) as v:
        token = v.tokenize("Jane Doe", TokenKind.NAME)
    with TokenVault(path, Fernet.generate_key()) as v:
        with pytest.raises(TokenVaultError):
            v.detokenize(token, actor="u1", purpose="test")


@pytest.mark.parametrize("actor, purpose", [("", "claim-review"), ("u1", ""), ("  ", "x")])
def test_detokenize_requires_actor_and_purpose(vault, actor, purpose):
    token = vault.tokenize("Jane Doe", TokenKind.NAME)
    with pytest.raises(ValueError):
        vault.detokenize(token, actor=actor, purpose=purpose)


def test_unknown_token(vault):
    with pytest.raises(TokenNotFoundError):
        vault.detokenize("NAM-000000000000", actor="u1", purpose="test")


def test_audit_event_has_no_value(key):
    events = []
    with TokenVault(key=key, on_detokenize=events.append) as v:
        token = v.tokenize("Jane Doe", TokenKind.NAME)
        v.detokenize(token, actor="adjuster-1", purpose="claim-review")
    [event] = events
    assert (event.actor, event.purpose, event.kind, event.found) == ("adjuster-1", "claim-review", "NAM", True)
    assert "Jane" not in repr(event)


def test_failing_audit_hook_blocks_detokenize(key):
    def broken_hook(event):
        raise RuntimeError("audit store down")

    with TokenVault(key=key, on_detokenize=broken_hook) as v:
        token = v.tokenize("Jane Doe", TokenKind.NAME)
        with pytest.raises(RuntimeError):
            v.detokenize(token, actor="u1", purpose="test")


def test_missing_key(monkeypatch):
    monkeypatch.delenv("TOKEN_VAULT_KEY", raising=False)
    with pytest.raises(TokenVaultError, match="TOKEN_VAULT_KEY"):
        TokenVault()


def test_invalid_key():
    with pytest.raises(TokenVaultError):
        TokenVault(key="not-a-key")


def test_from_entity_mapping():
    assert TokenKind.from_entity("PERSON_NAME") is TokenKind.NAME
    assert TokenKind.from_entity("URL") is TokenKind.GENERIC


def test_sanitizer_integration(vault):
    from sanitization import RedactionMode, Sanitizer

    sanitizer = Sanitizer(
        mode=RedactionMode.TOKEN,
        tokenizer=lambda value, et: vault.tokenize(value, TokenKind.from_entity(et)),
    )
    result = sanitizer.sanitize_text("Member M-100001, SSN 900-12-3456")
    assert "M-100001" not in result.text and "900-12-3456" not in result.text
    # Tokens are ignored on a second pass, so sanitizing twice is stable.
    assert sanitizer.sanitize_text(result.text).text == result.text
