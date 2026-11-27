"""Guardrails around the policy RAG.

Ingestion (before chunking, metadata and auth metadata):
    IngestGuard.check_document  -> injection scan of the whole document;
                                   a flagged document is quarantined
    IngestGuard.clean_section   -> PII/PHI detected and tokenized (or redacted)
    IngestGuard.verify_chunk    -> final re-scan of each chunk before it is written

Retrieval (after the vector search, before anything reaches the LLM):
    RetrievalGuard.apply        -> access check, integrity check, injection
                                   re-scan, PII/PHI re-scan
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, replace
from typing import Any

from guardrails import scan_injection
from sanitization import Finding, RedactionMode, Sanitizer

from .access import AccessContext, check_access


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _summary(findings: list[Finding]) -> dict[str, int]:
    out: dict[str, int] = {}
    for f in findings:
        out[f.entity_type.value] = out.get(f.entity_type.value, 0) + 1
    return out


# --------------------------------------------------------------------------- #
# Ingestion
# --------------------------------------------------------------------------- #


@dataclass
class DocumentGuardResult:
    doc_id: str
    status: str = "ok"                      # ok | quarantined
    reasons: list[str] = field(default_factory=list)
    injection_rules: list[str] = field(default_factory=list)
    pii_summary: dict[str, int] = field(default_factory=dict)  # counts only

    def add_pii(self, findings: list[Finding]) -> None:
        for k, v in _summary(findings).items():
            self.pii_summary[k] = self.pii_summary.get(k, 0) + v

    def quarantine(self, reason: str) -> None:
        self.status = "quarantined"
        if reason not in self.reasons:
            self.reasons.append(reason)


class IngestGuard:
    """Args:
        sanitizer: redacts PII/PHI. Use RedactionMode.TOKEN with the vault so
            authorized users can recover values; LABEL when nobody should.
        pii_action: "redact" (default) keeps the document with PII replaced;
            "quarantine" rejects any document that contains PII.
    """

    def __init__(self, sanitizer: Sanitizer, *, pii_action: str = "redact", injection_threshold: float = 0.8):
        if pii_action not in ("redact", "quarantine"):
            raise ValueError("pii_action must be 'redact' or 'quarantine'")
        self.sanitizer = sanitizer
        self.pii_action = pii_action
        self.injection_threshold = injection_threshold

    def check_document(self, doc_id: str, full_text: str) -> DocumentGuardResult:
        result = DocumentGuardResult(doc_id)
        injection = scan_injection(full_text, threshold=self.injection_threshold)
        if injection.flagged:
            result.injection_rules = injection.rules
            result.quarantine("prompt_injection_detected")
        return result

    def clean_section(self, text: str, result: DocumentGuardResult) -> str:
        sanitized = self.sanitizer.sanitize_text(text)
        if sanitized.found:
            result.add_pii(sanitized.findings)
            if self.pii_action == "quarantine":
                result.quarantine("pii_detected")
        return sanitized.text

    def verify_chunk(self, text: str) -> list[str]:
        """Problems left in a final chunk (should be empty). Never stored text."""
        problems = []
        if self.sanitizer.contains_pii(text):
            problems.append("pii_after_sanitization")
        if scan_injection(text, threshold=self.injection_threshold).flagged:
            problems.append("injection_after_sanitization")
        return problems


# --------------------------------------------------------------------------- #
# Retrieval
# --------------------------------------------------------------------------- #


@dataclass
class RetrievedChunk:
    id: str
    text: str
    metadata: dict[str, Any]
    score: float | None = None


@dataclass
class GuardedRetrieval:
    allowed: list[RetrievedChunk]
    blocked: list[dict[str, str]]           # [{"id", "reason"}], no text: safe to log/audit
    pii_redacted: dict[str, int]

    def audit_record(self) -> dict:
        return {
            "returned": [c.id for c in self.allowed],
            "blocked": self.blocked,
            "pii_redacted": self.pii_redacted,
        }


class RetrievalGuard:
    def __init__(self, sanitizer: Sanitizer | None = None, *, injection_threshold: float = 0.8):
        # Label mode by default: retrieved policy text never needs re-identification.
        self.sanitizer = sanitizer or Sanitizer(mode=RedactionMode.LABEL)
        self.injection_threshold = injection_threshold

    def apply(self, results: list[RetrievedChunk], ctx: AccessContext) -> GuardedRetrieval:
        allowed: list[RetrievedChunk] = []
        blocked: list[dict[str, str]] = []
        pii: dict[str, int] = {}

        for chunk in results:
            ok, reason = check_access(chunk.metadata, ctx)
            if not ok:
                blocked.append({"id": chunk.id, "reason": reason})
                continue
            expected = chunk.metadata.get("content_sha256")
            if not expected or content_hash(chunk.text) != expected:
                blocked.append({"id": chunk.id, "reason": "integrity_check_failed"})
                continue
            if scan_injection(chunk.text, threshold=self.injection_threshold).flagged:
                blocked.append({"id": chunk.id, "reason": "prompt_injection_detected"})
                continue
            sanitized = self.sanitizer.sanitize_text(chunk.text)
            for k, v in _summary(sanitized.findings).items():
                pii[k] = pii.get(k, 0) + v
            allowed.append(replace(chunk, text=sanitized.text))

        return GuardedRetrieval(allowed, blocked, pii)
