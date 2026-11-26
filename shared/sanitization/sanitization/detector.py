"""Find PII/PHI spans in text using patterns and known values."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

from .patterns import DEFAULT_PATTERNS, EntityType, PiiPattern

# Tokens issued by the token vault (shared/tokenization), e.g. "MBR-7f3a9c2e1b4d".
# They are already safe, so they are never flagged again.
VAULT_TOKEN_RE = re.compile(r"\b[A-Z]{3}-[0-9a-f]{12}\b")
DEFAULT_IGNORE_PATTERNS: tuple[re.Pattern[str], ...] = (VAULT_TOKEN_RE,)


@dataclass(frozen=True)
class Finding:
    """One detected sensitive span.

    ``value`` is excluded from repr() so findings can be logged without
    leaking the data they describe. Never log ``finding.value`` itself.
    """

    entity_type: EntityType
    start: int
    end: int
    value: str = field(repr=False)
    confidence: float
    source: str
    field: str | None = None  # set when found by key name in sanitize_obj()


class PiiDetector:
    """Pattern-based detector (POC).

    Args:
        patterns: rules to use. Defaults to ``DEFAULT_PATTERNS``.
        entity_types: only detect these types. When omitted, every pattern
            with ``enabled_by_default=True`` is used.
        ignore_patterns: spans matching these are never reported.
        min_confidence: drop findings below this confidence.
    """

    def __init__(
        self,
        patterns: Iterable[PiiPattern] | None = None,
        *,
        entity_types: Iterable[EntityType] | None = None,
        ignore_patterns: Iterable[re.Pattern[str]] = DEFAULT_IGNORE_PATTERNS,
        min_confidence: float = 0.0,
    ) -> None:
        pats = list(patterns) if patterns is not None else list(DEFAULT_PATTERNS)
        if entity_types is not None:
            wanted = set(entity_types)
            pats = [p for p in pats if p.entity_type in wanted]
        else:
            pats = [p for p in pats if p.enabled_by_default]
        self._patterns = pats
        self._ignore = tuple(ignore_patterns)
        self._min_confidence = min_confidence
        self._known_values: dict[EntityType, set[str]] = {}
        self._known_regex: dict[EntityType, re.Pattern[str]] = {}

    def add_known_values(
        self, entity_type: EntityType, values: Iterable[str], *, min_length: int = 3
    ) -> None:
        """Flag exact (case-insensitive) occurrences of values you already know.

        Useful for names and addresses, which patterns cannot find reliably:
        load the member's own PII from the source system and check that none
        of it appears in LLM input, output or traces.
        """
        bucket = self._known_values.setdefault(entity_type, set())
        bucket.update(v.strip() for v in values if v and len(v.strip()) >= min_length)
        if not bucket:
            return
        alternatives = "|".join(re.escape(v) for v in sorted(bucket, key=len, reverse=True))
        self._known_regex[entity_type] = re.compile(
            rf"(?<!\w)(?:{alternatives})(?!\w)", re.IGNORECASE
        )

    def detect(self, text: str) -> list[Finding]:
        """Return non-overlapping findings, ordered by position."""
        if not text:
            return []

        candidates: list[Finding] = []
        for pattern in self._patterns:
            for match in pattern.regex.finditer(text):
                value = match.group(pattern.group)
                if value is None:
                    continue
                if pattern.validator and not pattern.validator(value):
                    continue
                start, end = match.span(pattern.group)
                candidates.append(
                    Finding(pattern.entity_type, start, end, value, pattern.confidence, pattern.name)
                )

        for entity_type, regex in self._known_regex.items():
            for match in regex.finditer(text):
                candidates.append(
                    Finding(entity_type, match.start(), match.end(), match.group(0), 0.95, "known_values")
                )

        ignored = [m.span() for rx in self._ignore for m in rx.finditer(text)]
        candidates = [
            c
            for c in candidates
            if c.confidence >= self._min_confidence
            and not any(_overlaps(c.start, c.end, s, e) for s, e in ignored)
        ]
        return _resolve_overlaps(candidates)

    def contains_pii(self, text: str) -> bool:
        return bool(self.detect(text))


def _overlaps(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start < b_end and b_start < a_end


def _resolve_overlaps(findings: list[Finding]) -> list[Finding]:
    """Keep the most confident (then longest) finding where spans overlap."""
    chosen: list[Finding] = []
    for f in sorted(findings, key=lambda f: (-f.confidence, -(f.end - f.start), f.start)):
        if not any(_overlaps(f.start, f.end, c.start, c.end) for c in chosen):
            chosen.append(f)
    return sorted(chosen, key=lambda f: f.start)
