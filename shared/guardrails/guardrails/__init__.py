"""Shared guardrails: prompt-injection detection and POC authentication (RBAC matrix and audit come later)."""

from .auth import ROLES, AuthError, Principal, create_token, verify_token
from .injection import DEFAULT_THRESHOLD, InjectionResult, scan_injection, wrap_untrusted

__all__ = [
    "DEFAULT_THRESHOLD",
    "ROLES",
    "AuthError",
    "InjectionResult",
    "Principal",
    "create_token",
    "scan_injection",
    "verify_token",
    "wrap_untrusted",
]
