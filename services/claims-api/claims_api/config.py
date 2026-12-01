"""Settings from the environment (.env is loaded by the entry points)."""

from __future__ import annotations

import os
from dataclasses import dataclass

# Billed amounts above this need a senior adjuster to decide (scenario HIGH_DOLLAR_SENIOR_REVIEW).
HIGH_DOLLAR_THRESHOLD = 10_000


@dataclass(frozen=True)
class Settings:
    claims_db: str = "data/local/claims.db"
    jwt_secret: str | None = None  # None: $JWT_SECRET
    audit_log: str = "data/local/audit.db"  # $AUDIT_DB, shared by every service: one hash chain (Step 2.7)
    high_dollar_threshold: float = HIGH_DOLLAR_THRESHOLD

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            claims_db=os.environ.get("CLAIMS_DB", cls.claims_db),
            jwt_secret=os.environ.get("JWT_SECRET") or None,
            audit_log=os.environ.get("AUDIT_DB", cls.audit_log),
            high_dollar_threshold=float(os.environ.get("HIGH_DOLLAR_THRESHOLD", HIGH_DOLLAR_THRESHOLD)),
        )
