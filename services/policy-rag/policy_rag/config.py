"""Settings for the Policy RAG search API (.env is loaded by the entry point)."""

from __future__ import annotations

import os
from dataclasses import dataclass

DEFAULT_TENANT = "mock-healthcare-test-co"


@dataclass(frozen=True)
class Settings:
    chroma_path: str = "data/local/chroma"
    # Single-tenant POC: the tenant comes from config. Production: a tenant claim in the IdP token.
    tenant_id: str = DEFAULT_TENANT
    jwt_secret: str | None = None  # None: $JWT_SECRET
    audit_log: str = "data/local/audit.db"  # $AUDIT_DB, shared by every service: one hash chain (Step 2.7)
    max_k: int = 10

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            chroma_path=os.environ.get("CHROMA_PATH", cls.chroma_path),
            tenant_id=os.environ.get("POLICY_TENANT", cls.tenant_id),
            jwt_secret=os.environ.get("JWT_SECRET") or None,
            audit_log=os.environ.get("AUDIT_DB", cls.audit_log),
        )
