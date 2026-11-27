"""Shared guardrails: prompt-injection detection (RBAC and audit come later)."""

from .injection import DEFAULT_THRESHOLD, InjectionResult, scan_injection, wrap_untrusted

__all__ = ["DEFAULT_THRESHOLD", "InjectionResult", "scan_injection", "wrap_untrusted"]
