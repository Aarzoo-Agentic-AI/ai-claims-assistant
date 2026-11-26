"""POC token vault for PII/PHI identifiers.

Quick use::

    from tokenization import TokenVault, TokenKind
    vault = TokenVault.from_env()
    token = vault.tokenize("M-100001", TokenKind.MEMBER_ID)   # "MBR-..."
    vault.detokenize(token, actor="adjuster-1", purpose="claim-review")
"""

from .vault import (
    TOKEN_RE,
    AuditHook,
    DetokenizeEvent,
    TokenCollisionError,
    TokenKind,
    TokenNotFoundError,
    TokenVault,
    TokenVaultError,
    normalize,
)

__all__ = [
    "AuditHook",
    "DetokenizeEvent",
    "TOKEN_RE",
    "TokenCollisionError",
    "TokenKind",
    "TokenNotFoundError",
    "TokenVault",
    "TokenVaultError",
    "normalize",
]
