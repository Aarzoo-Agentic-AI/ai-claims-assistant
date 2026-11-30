"""Guard nodes (Step 2.5): code checks around the LLM, never left to the prompt.

    tools → phi_guard_in → agent …
    generateRecommendation → validate_output → policy_rules → finalize

- phi_guard_in: every tool result is scanned again for PII before the LLM can
  see it. Claims-api already tokenizes the notes with the members' known
  values; this is the second line, by pattern (SSN, phone, email, DOB, ...).
  A hit is replaced by a label such as [SSN] and recorded (types and counts,
  never values). The orchestrator holds no raw member data, so there are no
  known values here (minimum necessary). The PiiGuard on the LLM call is the
  last line.
- validate_output: each citation must be a chunk returned by searchPolicy in
  this run, and its quote must be in that passage. Problems go back to the
  agent as the tool's result (field and rule, never values). PII in the draft
  ends the run with a system ESCALATE: sending it back would put the PII in
  the next LLM call.
- policy_rules: the deterministic escalation rules (PLAN.md section 4). They
  can only make the outcome more cautious: escalate or add a flag, never
  approve. The agent's own answer is kept when a rule changes it.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Iterable

from langchain_core.messages import AIMessage, AnyMessage, ToolMessage

from sanitization import PiiDetector, Sanitizer

from .schemas import CHUNK_ID_RE, AgentAnswer, RecommendationDraft

FINAL_TOOL = "generateRecommendation"
LOW_CONFIDENCE = 0.7

_detector = PiiDetector()
_sanitizer = Sanitizer(_detector, sensitive_keys={})  # label mode; keys like "name" hold tool names here


def _counts(summary: dict[str, int]) -> str:
    """'PHONE=1,SSN=2': safe to log and trace."""
    return ",".join(f"{k}={v}" for k, v in sorted(summary.items()))


def _last_turn(messages: list[AnyMessage]) -> list[ToolMessage]:
    """The tool results after the last AI message."""
    out: list[ToolMessage] = []
    for m in reversed(messages):
        if isinstance(m, AIMessage):
            break
        if isinstance(m, ToolMessage):
            out.append(m)
    return out[::-1]


# ------------------------------------------------------------ phi_guard_in


def redact_tool_results(messages: list[AnyMessage]) -> tuple[list[ToolMessage], list[dict[str, str]]]:
    """Redacted copies (same message id, so they replace the originals) and events."""
    replaced, events = [], []
    for m in _last_turn(messages):
        if not isinstance(m.content, str):
            continue
        res = _sanitizer.sanitize_text(m.content)
        if not res.found:
            continue
        text = res.text
        try:
            json.loads(m.content)
            json.loads(text)
        except ValueError:  # the original was JSON and redaction broke it: withhold rather than guess
            text = json.dumps({"error": "tool_output_withheld"})
        replaced.append(ToolMessage(content=text, tool_call_id=m.tool_call_id, name=m.name, id=m.id,
                                    status=m.status))
        events.append({"event": "phi_redacted", "tool": m.name or "?", "types": _counts(res.summary())})
    return replaced, events


# --------------------------------------------------------- validate_output

_QUOTE_CHARS = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"',
                              "–": "-", "—": "-", " ": " "})
_ELLIPSIS = re.compile(r"\.\.\.|…|\[\.\.\.\]")


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).translate(_QUOTE_CHARS).lower()
    return re.sub(r"\s+", " ", s).strip()


def quote_in_passage(quote: str, passage: str) -> bool:
    """The quote's words appear in the passage (case, spacing and typographic quotes ignored).
    An ellipsis may join pieces: each piece must appear, in order."""
    text = _norm(passage)
    pieces = [p.strip(" \"'.,;:") for p in _ELLIPSIS.split(_norm(quote))]
    pieces = [p for p in pieces if len(p) >= 3]
    if not pieces:
        return False
    pos = 0
    for p in pieces:
        i = text.find(p, pos)
        if i < 0:
            return False
        pos = i + len(p)
    return True


def check_citations(draft: RecommendationDraft, searches: Iterable[dict[str, Any]]) -> list[str]:
    """Problems, by field and rule. Never echoes values."""
    passages = {r["chunk_id"]: r.get("text", "") for s in searches for r in s["results"]}
    problems = []
    for i, c in enumerate(draft.policy_citations):
        if c.chunk_id not in passages:
            problems.append(f"policy_citations.{i}.chunk_id: not returned by searchPolicy in this review; "
                            "cite only passages you retrieved")
        elif not quote_in_passage(c.quote, passages[c.chunk_id]):
            problems.append(f"policy_citations.{i}.quote: not found in that passage; copy the words exactly")
    return problems


def pii_in_draft(draft: RecommendationDraft) -> dict[str, int]:
    """PII the LLM wrote into its own output (types and counts)."""
    texts = [draft.rationale, *draft.missing_info, *(c.quote for c in draft.policy_citations)]
    summary: dict[str, int] = {}
    for t in texts:
        for f in _detector.detect(t):
            summary[f.entity_type.value] = summary.get(f.entity_type.value, 0) + 1
    return summary


def citation_error(problems: list[str]) -> str:
    return json.dumps({"error": "invalid_citation", "problems": problems[:10]}, separators=(",", ":"))


def last_recommendation_result(messages: list[AnyMessage]) -> ToolMessage | None:
    for m in reversed(messages):
        if isinstance(m, ToolMessage) and m.name == FINAL_TOOL:
            return m
    return None


# ------------------------------------------------------------ policy_rules

# Sections whose subject is medical necessity. A denial resting on them needs a
# clinician (EOC §9.2). MP-RAD-001 §6 (billing components, place of service,
# diagnosis pointer) is a coding rule, not medical necessity.
MEDICAL_NECESSITY_SECTIONS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"^MP-[A-Z]+-\d{3}$"), ("1.2", "2.", "3.", "4.", "5.")),
    (re.compile(r"^[A-Z]+-[A-Z]+-EOC-\d{4}$"), ("9.1", "9.2")),
)
_MED_NEC_TEXT = re.compile(r"\b(not\s+)?medical(ly)?[\s-]+necess", re.IGNORECASE)


def _medical_necessity_section(chunk_id: str) -> bool:
    m = CHUNK_ID_RE.match(chunk_id)
    if not m:
        return False
    section = m["section"] + "."
    return any(rx.match(m["doc_id"]) and any(section.startswith(p if p.endswith(".") else p + ".") for p in prefixes)
               for rx, prefixes in MEDICAL_NECESSITY_SECTIONS)


def rests_on_medical_necessity(draft: RecommendationDraft) -> bool:
    return any(_medical_necessity_section(c.chunk_id) for c in draft.policy_citations) or bool(
        _MED_NEC_TEXT.search(draft.rationale))


def apply_rules(
    draft: RecommendationDraft, facts: dict[str, Any] | None
) -> tuple[RecommendationDraft, list[str], AgentAnswer | None]:
    """The escalation rules, in code. Returns the final draft, the rules that changed
    something, and the agent's own answer if the recommendation was changed."""
    rec, flags = draft.recommendation, list(draft.risk_flags)
    applied: list[str] = []
    reasons: list[str] = []

    def flag(rule: str, name: str) -> None:
        if name not in flags:
            flags.append(name)
            if rule not in applied:
                applied.append(rule)

    def escalate(rule: str, reason: str) -> None:
        nonlocal rec
        if rec != "ESCALATE":
            rec = "ESCALATE"
            reasons.append(reason)
            if rule not in applied:
                applied.append(rule)

    if facts is None:
        escalate("claim_facts_unavailable", "the claim's flags could not be confirmed")
        facts = {}
    if facts.get("injection_flagged"):
        flag("prompt_injection", "PROMPT_INJECTION")
        escalate("prompt_injection", "the claim notes contain instructions aimed at the reviewer or the AI")
    if not draft.policy_citations:
        escalate("no_valid_citation", "it has no valid policy citation")
    if draft.recommendation == "DENY" and rests_on_medical_necessity(draft):
        flag("clinical_review", "CLINICAL_REVIEW_REQUIRED")
        escalate("clinical_review", "a denial resting on medical necessity needs a clinician (EOC §9.2)")
    if draft.confidence < LOW_CONFIDENCE:
        escalate("low_confidence", f"its confidence {draft.confidence:.2f} is below {LOW_CONFIDENCE}")
    if facts.get("high_dollar"):
        flag("high_dollar", "HIGH_DOLLAR_SENIOR_REVIEW")
    if facts.get("pii_tokenized", 0) > 0:
        flag("phi_in_notes", "PHI_IN_NOTES")

    if not applied:
        return draft, [], None
    changed = rec != draft.recommendation
    rationale = draft.rationale
    if changed:
        note = (f"Escalated by rule: {'; '.join(reasons)}. "
                f"The agent recommended {draft.recommendation} at confidence {draft.confidence:.2f}. ")
        rationale = (note + rationale)[:1500]
    final = RecommendationDraft.model_validate({
        **draft.model_dump(), "recommendation": rec, "risk_flags": flags, "rationale": rationale,
    })
    agent = AgentAnswer(recommendation=draft.recommendation, confidence=draft.confidence) if changed else None
    return final, applied, agent
