"""Shared guardrails: prompt-injection detection, POC authentication and the hash-chained audit log (RBAC matrix comes later)."""

from .audit import AuditError, AuditLog, ChainReport
from .auth import ROLES, AuthError, Principal, create_token, verify_token
from .injection import DEFAULT_THRESHOLD, InjectionResult, scan_injection, wrap_untrusted

__all__ = [
    "DEFAULT_THRESHOLD",
    "ROLES",
    "AuditError",
    "AuditLog",
    "ChainReport",
    "AuthError",
    "InjectionResult",
    "Principal",
    "create_token",
    "scan_injection",
    "verify_token",
    "wrap_untrusted",
]
