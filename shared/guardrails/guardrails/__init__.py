"""Shared guardrails: prompt-injection detection, POC authentication and a JSONL audit log (RBAC matrix and hash chain come later)."""

from .audit import AuditError, AuditLog
from .auth import ROLES, AuthError, Principal, create_token, verify_token
from .injection import DEFAULT_THRESHOLD, InjectionResult, scan_injection, wrap_untrusted

__all__ = [
    "DEFAULT_THRESHOLD",
    "ROLES",
    "AuditError",
    "AuditLog",
    "AuthError",
    "InjectionResult",
    "Principal",
    "create_token",
    "scan_injection",
    "verify_token",
    "wrap_untrusted",
]
