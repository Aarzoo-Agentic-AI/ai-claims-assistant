"""Redact detected PII/PHI from text and JSON-like objects."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Callable, Mapping

from .detector import Finding, PiiDetector
from .patterns import EntityType

# (value, entity_type) -> replacement, e.g. a token from shared/tokenization.
Tokenizer = Callable[[str, EntityType], str]


class RedactionMode(StrEnum):
    LABEL = "label"  # "900-12-3456" -> "[SSN]"        (LLM prompts, logs)
    MASK = "mask"    # "900-12-3456" -> "***-**-3456"  (UI display)
    TOKEN = "token"  # "900-12-3456" -> "SSN-4be0c1..." (reversible via vault)


# Types where showing the last 4 characters is a common, accepted UI pattern.
_KEEP_LAST4 = {
    EntityType.SSN,
    EntityType.PHONE,
    EntityType.CREDIT_CARD,
    EntityType.MEMBER_ID,
    EntityType.MRN,
    EntityType.MBI,
}

# Field names whose values are always treated as sensitive in sanitize_obj(),
# whatever they contain. Keys are compared lower-case with "-" and " " as "_".
DEFAULT_SENSITIVE_KEYS: dict[str, EntityType] = {
    "first_name": EntityType.PERSON_NAME,
    "last_name": EntityType.PERSON_NAME,
    "middle_name": EntityType.PERSON_NAME,
    "full_name": EntityType.PERSON_NAME,
    "name": EntityType.PERSON_NAME,
    "patient_name": EntityType.PERSON_NAME,
    "member_name": EntityType.PERSON_NAME,
    "ssn": EntityType.SSN,
    "social_security_number": EntityType.SSN,
    "dob": EntityType.DOB,
    "date_of_birth": EntityType.DOB,
    "birth_date": EntityType.DOB,
    "email": EntityType.EMAIL,
    "phone": EntityType.PHONE,
    "phone_number": EntityType.PHONE,
    "address": EntityType.STREET_ADDRESS,
    "street": EntityType.STREET_ADDRESS,
    "street_address": EntityType.STREET_ADDRESS,
    "zip": EntityType.ZIP_CODE,
    "zip_code": EntityType.ZIP_CODE,
    "postal_code": EntityType.ZIP_CODE,
    "member_id": EntityType.MEMBER_ID,
    "subscriber_id": EntityType.MEMBER_ID,
    "mrn": EntityType.MRN,
    "medical_record_number": EntityType.MRN,
    "mbi": EntityType.MBI,
}


@dataclass
class SanitizeResult:
    text: str
    findings: list[Finding]

    @property
    def found(self) -> bool:
        return bool(self.findings)

    def summary(self) -> dict[str, int]:
        """Counts per entity type. Safe to log (contains no values)."""
        return dict(Counter(f.entity_type.value for f in self.findings))


class Sanitizer:
    """Redacts PII/PHI using a detector and a redaction mode.

    Example, tokenizing with the vault::

        vault = TokenVault.from_env()
        sanitizer = Sanitizer(
            mode=RedactionMode.TOKEN,
            tokenizer=lambda value, et: vault.tokenize(value, TokenKind.from_entity(et)),
        )
    """

    def __init__(
        self,
        detector: PiiDetector | None = None,
        *,
        mode: RedactionMode | str = RedactionMode.LABEL,
        tokenizer: Tokenizer | None = None,
        sensitive_keys: Mapping[str, EntityType] | None = None,
    ) -> None:
        self.detector = detector or PiiDetector()
        self.mode = RedactionMode(mode)
        if self.mode is RedactionMode.TOKEN and tokenizer is None:
            raise ValueError("RedactionMode.TOKEN needs a tokenizer callable")
        self._tokenizer = tokenizer
        keys = DEFAULT_SENSITIVE_KEYS if sensitive_keys is None else sensitive_keys
        self._sensitive_keys = {_norm_key(k): v for k, v in keys.items()}

    def sanitize_text(self, text: str) -> SanitizeResult:
        findings = self.detector.detect(text)
        if not findings:
            return SanitizeResult(text, [])
        parts: list[str] = []
        last = 0
        for f in findings:
            parts.append(text[last : f.start])
            parts.append(self._replace(f.value, f.entity_type))
            last = f.end
        parts.append(text[last:])
        return SanitizeResult("".join(parts), findings)

    def sanitize_obj(self, obj: Any) -> tuple[Any, list[Finding]]:
        """Return a redacted copy of a dict/list structure and the findings.

        Values under sensitive keys (``ssn``, ``first_name``...) are always
        redacted. Every other string is scanned with the detector.
        """
        findings: list[Finding] = []

        def walk(node: Any, forced: EntityType | None, path: str) -> Any:
            if isinstance(node, Mapping):
                return {
                    k: walk(v, self._sensitive_keys.get(_norm_key(str(k)), forced), f"{path}.{k}" if path else str(k))
                    for k, v in node.items()
                }
            if isinstance(node, (list, tuple)):
                return [walk(v, forced, f"{path}[{i}]") for i, v in enumerate(node)]
            if forced is not None and isinstance(node, (str, int, float)) and not isinstance(node, bool):
                value = str(node)
                findings.append(Finding(forced, 0, len(value), value, 1.0, "sensitive_key", field=path))
                return self._replace(value, forced)
            if isinstance(node, str):
                result = self.sanitize_text(node)
                findings.extend(result.findings)
                return result.text
            return node

        return walk(obj, None, ""), findings

    def contains_pii(self, text: str) -> bool:
        return self.detector.contains_pii(text)

    def _replace(self, value: str, entity_type: EntityType) -> str:
        if self.mode is RedactionMode.LABEL:
            return f"[{entity_type.value}]"
        if self.mode is RedactionMode.MASK:
            return _mask(value, entity_type)
        assert self._tokenizer is not None
        return self._tokenizer(value, entity_type)


def _norm_key(key: str) -> str:
    return key.strip().lower().replace("-", "_").replace(" ", "_")


def _mask(value: str, entity_type: EntityType) -> str:
    alnum_count = sum(ch.isalnum() for ch in value)
    if entity_type in _KEEP_LAST4 and alnum_count >= 8:
        keep_from = alnum_count - 4
        out, seen = [], 0
        for ch in value:
            if ch.isalnum():
                out.append(ch if seen >= keep_from else "*")
                seen += 1
            else:
                out.append(ch)
        return "".join(out)
    if entity_type is EntityType.EMAIL and "@" in value:
        local, domain = value.split("@", 1)
        return f"{local[:1]}***@{domain}"
    # Fixed width so the mask does not reveal the value's length.
    return "****"
