"""POC pattern-based PII/PHI detection and redaction.

Quick use::

    from sanitization import Sanitizer
    Sanitizer().sanitize_text("SSN 900-12-3456").text   # "SSN [SSN]"
"""

from .detector import DEFAULT_IGNORE_PATTERNS, VAULT_TOKEN_RE, Finding, PiiDetector
from .patterns import DEFAULT_PATTERNS, EntityType, PiiPattern
from .sanitizer import (
    DEFAULT_SENSITIVE_KEYS,
    RedactionMode,
    SanitizeResult,
    Sanitizer,
    Tokenizer,
)

__all__ = [
    "DEFAULT_IGNORE_PATTERNS",
    "DEFAULT_PATTERNS",
    "DEFAULT_SENSITIVE_KEYS",
    "EntityType",
    "Finding",
    "PiiDetector",
    "PiiPattern",
    "RedactionMode",
    "SanitizeResult",
    "Sanitizer",
    "Tokenizer",
    "VAULT_TOKEN_RE",
]
