"""POC token vault: swaps sensitive values for opaque, reversible tokens.

- Tokens are deterministic (HMAC-SHA256 over the normalized value), so the
  same member always gets the same token and joins across systems still work.
- Original values are stored Fernet-encrypted (AES-128-CBC + HMAC) in SQLite.
- Detokenizing requires an actor and a purpose, and emits an audit event.

POC ONLY. See ../README.md for what a production vault needs (KMS/HSM keys,
rotation, separate service, access policies, retention and deletion).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Callable

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

TOKEN_RE = re.compile(r"^[A-Z]{3}-[0-9a-f]{12}$")
_HMAC_INFO = b"ai-claims-assistant/token-vault/hmac/v1"
_DEFAULT_DB = "data/local/token_vault.db"
_KEY_HELP = (
    'Generate one with: uv run python -c "from cryptography.fernet import Fernet; '
    'print(Fernet.generate_key().decode())"'
)


class TokenKind(StrEnum):
    """Token type; its value is the 3-letter token prefix."""

    MEMBER_ID = "MBR"
    SSN = "SSN"
    NAME = "NAM"
    DOB = "DOB"
    EMAIL = "EML"
    PHONE = "PHN"
    ADDRESS = "ADR"
    MRN = "MRN"
    MBI = "MBI"
    GENERIC = "TOK"

    @classmethod
    def parse(cls, kind: "TokenKind | str") -> "TokenKind":
        """Accept a kind, its prefix ("MBR") or its name ("MEMBER_ID")."""
        if isinstance(kind, TokenKind):
            return kind
        try:
            return cls(kind)
        except ValueError:
            return cls[str(kind).upper()]

    @classmethod
    def from_entity(cls, entity_type: str) -> "TokenKind":
        """Map a sanitization EntityType (or its name) to a token kind."""
        return _ENTITY_TO_KIND.get(str(entity_type), cls.GENERIC)


_ENTITY_TO_KIND: dict[str, TokenKind] = {
    "MEMBER_ID": TokenKind.MEMBER_ID,
    "SSN": TokenKind.SSN,
    "PERSON_NAME": TokenKind.NAME,
    "DOB": TokenKind.DOB,
    "EMAIL": TokenKind.EMAIL,
    "PHONE": TokenKind.PHONE,
    "STREET_ADDRESS": TokenKind.ADDRESS,
    "ZIP_CODE": TokenKind.ADDRESS,
    "MRN": TokenKind.MRN,
    "MBI": TokenKind.MBI,
}


class TokenVaultError(Exception):
    pass


class TokenNotFoundError(TokenVaultError, KeyError):
    pass


class TokenCollisionError(TokenVaultError):
    pass


@dataclass(frozen=True)
class DetokenizeEvent:
    """Audit record for one detokenize call. Never contains the value."""

    token: str
    kind: str | None
    actor: str
    purpose: str
    found: bool
    timestamp: str


AuditHook = Callable[[DetokenizeEvent], None]


def normalize(value: str, kind: TokenKind) -> str:
    """Canonical form, so "900-12-3456" and "900123456" share one token."""
    v = value.strip()
    if kind in (TokenKind.SSN, TokenKind.PHONE):
        digits = "".join(ch for ch in v if ch.isdigit())
        if kind is TokenKind.PHONE and len(digits) == 11 and digits.startswith("1"):
            digits = digits[1:]
        return digits
    if kind is TokenKind.EMAIL:
        return v.lower()
    if kind is TokenKind.MBI:
        return v.replace("-", "").upper()
    if kind in (TokenKind.MEMBER_ID, TokenKind.MRN):
        return "".join(v.split()).upper()
    return " ".join(v.split()).casefold()


class TokenVault:
    """Deterministic, encrypted token vault backed by SQLite.

    Args:
        db_path: SQLite file, or ":memory:" for tests.
        key: Fernet key (urlsafe base64, 32 bytes). Defaults to $TOKEN_VAULT_KEY.
        on_detokenize: called with a DetokenizeEvent before every detokenize.
            If it raises, detokenize fails (fail closed: no audit, no value).
    """

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        key: str | bytes | None = None,
        *,
        on_detokenize: AuditHook | None = None,
    ) -> None:
        key = key or os.environ.get("TOKEN_VAULT_KEY")
        if not key:
            raise TokenVaultError(f"TOKEN_VAULT_KEY is not set. {_KEY_HELP}")
        key_bytes = key.encode() if isinstance(key, str) else key
        try:
            self._fernet = Fernet(key_bytes)
            raw_key = base64.urlsafe_b64decode(key_bytes)
        except (ValueError, binascii.Error) as exc:
            raise TokenVaultError(f"TOKEN_VAULT_KEY is not a valid Fernet key. {_KEY_HELP}") from exc

        # Separate subkey for token HMACs, so token generation never uses the
        # encryption key directly. (Production: two independent KMS keys.)
        self._hmac_key = HKDF(
            algorithm=hashes.SHA256(), length=32, salt=None, info=_HMAC_INFO
        ).derive(raw_key)

        db = str(db_path)
        if db != ":memory:":
            Path(db).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db, check_same_thread=False)
        self._lock = threading.Lock()
        self._on_detokenize = on_detokenize
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tokens (
                    token       TEXT PRIMARY KEY,
                    kind        TEXT NOT NULL,
                    value_hmac  TEXT NOT NULL,
                    ciphertext  BLOB NOT NULL,
                    created_at  TEXT NOT NULL
                )
                """
            )
            self._conn.commit()

    @classmethod
    def from_env(cls, db_path: str | Path | None = None, **kwargs) -> "TokenVault":
        """Vault using $TOKEN_VAULT_KEY and $TOKEN_VAULT_DB (default data/local/token_vault.db)."""
        return cls(db_path or os.environ.get("TOKEN_VAULT_DB", _DEFAULT_DB), **kwargs)

    # ------------------------------------------------------------------ #

    def tokenize(self, value: str, kind: TokenKind | str = TokenKind.GENERIC) -> str:
        """Return the token for ``value``, storing the encrypted value if new."""
        if not isinstance(value, str) or not value.strip():
            raise ValueError("value must be a non-empty string")
        if TOKEN_RE.match(value.strip()):
            return value.strip()  # already a token; tokenizing twice is a no-op

        kind = TokenKind.parse(kind)
        digest = hmac.new(
            self._hmac_key, f"{kind.value}:{normalize(value, kind)}".encode(), hashlib.sha256
        ).hexdigest()
        token = f"{kind.value}-{digest[:12]}"

        with self._lock:
            row = self._conn.execute(
                "SELECT value_hmac FROM tokens WHERE token = ?", (token,)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO tokens (token, kind, value_hmac, ciphertext, created_at) VALUES (?, ?, ?, ?, ?)",
                    (token, kind.value, digest, self._fernet.encrypt(value.encode()), _now()),
                )
                self._conn.commit()
            elif row[0] != digest:
                # 48-bit token space: rare, but never silently map two values to one token.
                raise TokenCollisionError(f"token collision for kind {kind.value}")
        return token

    def detokenize(self, token: str, *, actor: str, purpose: str) -> str:
        """Return the original value. ``actor`` and ``purpose`` are required for audit."""
        if not actor or not actor.strip() or not purpose or not purpose.strip():
            raise ValueError("actor and purpose are required to detokenize")
        with self._lock:
            row = self._conn.execute(
                "SELECT kind, ciphertext FROM tokens WHERE token = ?", (token,)
            ).fetchone()
        if self._on_detokenize is not None:
            self._on_detokenize(
                DetokenizeEvent(token, row[0] if row else None, actor, purpose, row is not None, _now())
            )
        if row is None:
            raise TokenNotFoundError(token)
        try:
            return self._fernet.decrypt(row[1]).decode()
        except InvalidToken as exc:
            raise TokenVaultError("could not decrypt value: wrong TOKEN_VAULT_KEY?") from exc

    @staticmethod
    def is_token(value: str) -> bool:
        return bool(TOKEN_RE.match(value or ""))

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "TokenVault":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
