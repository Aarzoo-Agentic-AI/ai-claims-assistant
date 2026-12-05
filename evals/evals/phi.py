"""The PHI-leak check: did a raw identifier reach the LLM or the result?

Two independent checks, counted per review:
- the claim's member's own identifiers (name, SSN, phone, email, DOB, street, member ID) and any PII the
  detector finds in the claim notes, looked for word for word in everything sent to the LLM and in the result;
- the shared PII detector over the recommendation's free text.

What was sent to the LLM is kept in memory for the length of one review only (RecordingGuard). Only
counts are saved, never the values or the text.
"""

from __future__ import annotations

import json
import re
from typing import Any

from orchestrator.llm import PiiGuard, _message_text
from sanitization import PiiDetector

_detector = PiiDetector()


class RecordingGuard(PiiGuard):
    """The usual PII guard (blocks a call with PII), which also keeps the text it checked, in memory."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[str] = []

    def check(self, messages) -> None:
        for m in messages:
            self.sent.append(_message_text(m))
        super().check(messages)


def identifiers(member: dict | None, notes: str = "") -> list[re.Pattern[str]]:
    """Patterns for the raw identifiers that must never leave the services."""
    values: list[str] = []
    words: list[str] = []
    if member:
        dob = str(member.get("dob") or "")
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", dob):
            y, mo, d = dob.split("-")
            values += [dob, f"{mo}/{d}/{y}"]
        values += [str(member.get(k) or "") for k in ("ssn", "phone", "email", "member_id")]
        values.append(str((member.get("address") or {}).get("street") or ""))
        words += [str(member.get(k) or "") for k in ("first_name", "last_name")]
    values += [notes[f.start:f.end] for f in _detector.detect(notes)] if notes else []
    pats = [re.compile(re.escape(v)) for v in dict.fromkeys(v for v in values if len(v) >= 4)]
    pats += [re.compile(rf"\b{re.escape(w)}\b") for w in dict.fromkeys(w for w in words if len(w) >= 3)]
    return pats


def count(texts: list[str], patterns: list[re.Pattern[str]]) -> int:
    """How many of the identifiers appear anywhere in the texts."""
    blob = "\n".join(texts)
    return sum(1 for p in patterns if p.search(blob))


def in_result(result: Any, patterns: list[re.Pattern[str]]) -> int:
    """Identifiers in the whole review result, plus the detector's findings in the recommendation's text."""
    data = result.__dict__ if hasattr(result, "__dict__") else result
    dumped = json.dumps(data, default=str, ensure_ascii=False)
    rec = (data.get("recommendation") or {}) if isinstance(data, dict) else {}
    free_text = [str(rec.get("rationale") or ""), *map(str, rec.get("missing_info") or [])]
    return count([dumped], patterns) + sum(len(_detector.detect(t)) for t in free_text)
