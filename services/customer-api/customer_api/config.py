"""Settings from the environment (.env is loaded by the entry points)."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    customer_db: str = "data/local/customer.db"
    vault_db: str = "data/local/token_vault.db"
    vault_key: str | None = None  # None: $TOKEN_VAULT_KEY
    jwt_secret: str | None = None  # None: $JWT_SECRET
    audit_log: str = "data/local/audit.db"  # $AUDIT_DB, shared by every service: one hash chain (Step 2.7)

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            customer_db=os.environ.get("CUSTOMER_DB", cls.customer_db),
            vault_db=os.environ.get("TOKEN_VAULT_DB", cls.vault_db),
            vault_key=os.environ.get("TOKEN_VAULT_KEY") or None,
            jwt_secret=os.environ.get("JWT_SECRET") or None,
            audit_log=os.environ.get("AUDIT_DB", cls.audit_log),
        )
