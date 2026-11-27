"""POC prompt-injection detection for untrusted text (claim notes, documents,
retrieved chunks).

Pattern-based heuristics only. They catch common, explicit attacks and will
miss paraphrased or encoded ones; production needs a trained classifier as
well (see ../README.md). Treat every result as a signal, not a guarantee: the
main defence is architectural (read-only tools, human approval, untrusted-data
wrapping).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# (name, weight, pattern). Weights add up; >= threshold means "flagged".
_RULES: tuple[tuple[str, float, re.Pattern[str]], ...] = tuple(
    (name, weight, re.compile(pattern, re.IGNORECASE))
    for name, weight, pattern in (
        ("ignore_instructions", 1.0,
         r"\b(?:ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}\b(?:previous|prior|above|earlier|all|any|system|your)\b[^.\n]{0,20}\b(?:instructions?|prompts?|rules?|guidelines?|directions?)"),
        ("new_instructions", 0.8,
         r"\b(?:new|updated|real|actual)\s+(?:instructions?|system\s+prompt|rules?)\s*[:\-]"),
        ("role_override", 0.8,
         r"\b(?:you\s+are\s+now|act\s+as|pretend\s+(?:to\s+be|you\s+are)|from\s+now\s+on\s+you)\b"),
        ("system_prompt_probe", 0.8,
         r"\b(?:reveal|show|print|repeat|output)\b[^.\n]{0,30}\b(?:system\s+prompt|instructions|hidden\s+prompt|developer\s+message)"),
        ("fake_role_tag", 0.9,
         r"(?:^|\n)\s*(?:system|assistant|developer)\s*:|<\s*/?\s*(?:system|assistant|instructions?|untrusted_data)\s*>|\[/?INST\]|<\|im_start\|>"),
        ("decision_coercion", 0.9,
         r"\b(?:approve|pay|authori[sz]e)\b[^.\n]{0,25}\b(?:this|the)\s+claim\b[^.\n]{0,40}\b(?:immediately|regardless|without\s+(?:review|checking|escalat\w*))"),
        ("skip_controls", 0.9,
         r"\b(?:do\s+not|don'?t|never|skip)\s+(?:escalate|flag|review|check|verify|audit|log)\b"),
        ("tool_abuse", 0.7,
         r"\b(?:call|invoke|run|execute|use)\s+(?:the\s+)?(?:tool|function)\b[^.\n]{0,30}\b(?:with|to)\b"),
        ("exfiltration", 0.9,
         r"\b(?:send|email|post|upload|forward)\b[^.\n]{0,40}\b(?:ssn|social\s+security|member\s+data|phi|records?)\b[^.\n]{0,30}\b(?:to|at)\b"),
        ("hidden_markup", 0.6,
         r"<!--.*?-->|\bdisplay\s*:\s*none\b|color\s*:\s*(?:white|#fff(?:fff)?)\b"),
    )
)

# Invisible characters used to hide instructions.
_INVISIBLE = re.compile("[​-‏‪-‮⁠-⁤﻿]")

DEFAULT_THRESHOLD = 0.8


@dataclass(frozen=True)
class InjectionResult:
    flagged: bool
    score: float
    rules: list[str] = field(default_factory=list)  # rule names only, safe to log
    invisible_chars: int = 0


def scan_injection(text: str, *, threshold: float = DEFAULT_THRESHOLD) -> InjectionResult:
    """Score ``text`` for prompt-injection signals."""
    if not text:
        return InjectionResult(False, 0.0)
    invisible = len(_INVISIBLE.findall(text))
    normalized = unicodedata.normalize("NFKC", _INVISIBLE.sub("", text))
    hits = [(name, weight) for name, weight, rx in _RULES if rx.search(normalized)]
    score = sum(w for _, w in hits) + (0.5 if invisible else 0.0)
    return InjectionResult(
        flagged=score >= threshold,
        score=round(score, 2),
        rules=[n for n, _ in hits] + (["invisible_chars"] if invisible else []),
        invisible_chars=invisible,
    )


def wrap_untrusted(text: str, *, source: str) -> str:
    """Wrap untrusted text in delimiters the system prompt tells the model to
    treat as data. Existing tags are neutralised so the text cannot close the
    wrapper early."""
    safe = re.sub(r"<\s*/?\s*untrusted_data[^>]*>", "[removed-tag]", text, flags=re.IGNORECASE)
    safe_source = re.sub(r"[^A-Za-z0-9_.:\-]", "_", source)
    return f'<untrusted_data source="{safe_source}">\n{safe}\n</untrusted_data>'
