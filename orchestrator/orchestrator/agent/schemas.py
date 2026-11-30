"""The recommendation schema (PLAN.md section 4).

Two models, so the LLM only fills in what is its job to decide:

- RecommendationDraft: written by the LLM, as generateRecommendation's arguments.
- Recommendation: the stored record. The orchestrator adds the claim ID, status
  (always PENDING_REVIEW), model, prompt version and hash, and search IDs from
  the run context. The LLM can never set those.

Structural and consistency rules live here, so a malformed or self-contradicting
draft goes straight back to the model to fix. Whether each citation was really
retrieved in this run and the escalation rules are checked later, against the
run's evidence (guards.py: validate_output, policy_rules).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

RecommendationValue = Literal["APPROVE", "DENY", "PEND_FOR_INFO", "ESCALATE"]
CheckResult = Literal["PASS", "FAIL", "MISSING", "NOT_APPLICABLE"]
RiskFlag = Literal["PROMPT_INJECTION", "HIGH_DOLLAR_SENIOR_REVIEW", "CLINICAL_REVIEW_REQUIRED", "PHI_IN_NOTES"]

# Same form as policy-rag chunk IDs: "<doc_id>::<section>::<part>", e.g. PRIOR-AUTH-LIST-2026::2.1::0
CHUNK_ID_RE = re.compile(r"^(?P<doc_id>[A-Z0-9][A-Z0-9-]{2,60})::(?P<section>[0-9A-Za-z.]{1,20})::(?P<part>\d{1,3})$")
MAX_CITATIONS = 8


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CitationDraft(_Strict):
    chunk_id: str = Field(
        pattern=CHUNK_ID_RE.pattern,
        description="chunk_id of a passage returned by searchPolicy in this review, e.g. PRIOR-AUTH-LIST-2026::2.1::0",
    )
    quote: str = Field(min_length=3, max_length=300, description="Short excerpt copied from that passage")

    @field_validator("quote")
    @classmethod
    def _clean_quote(cls, v: str) -> str:
        # Copied from a wrapped passage: the wrapper tags are not part of the quote.
        v = re.sub(r"<\s*/?\s*untrusted_data[^>]*>", "", v).strip()
        if len(v) < 3:
            raise ValueError("quote must be text copied from the passage")
        return v


class Checks(_Strict):
    """Every check must be assessed. MISSING: needed information is absent; NOT_APPLICABLE: the rule doesn't apply."""

    eligibility: CheckResult = Field(description="Member eligible on the date of service")
    duplicate: CheckResult = Field(description="No prior claim with the same date, CPT, modifiers and provider")
    prior_auth: CheckResult = Field(description="Authorization on file when required, for this member, code and date")
    network: CheckResult = Field(description="Provider in network for the member's plan")
    timely_filing: CheckResult = Field(description="Received within the plan's filing limit")
    benefit_limit: CheckResult = Field(description="Visit or frequency limits not exceeded")


class RecommendationDraft(_Strict):
    """What the LLM submits through generateRecommendation."""

    recommendation: RecommendationValue
    confidence: float = Field(ge=0.0, le=1.0, description="0 to 1: how well the cited policy and tool results support it")
    rationale: str = Field(min_length=10, max_length=1500, description="Short plain-language reasoning")
    policy_citations: list[CitationDraft] = Field(
        default_factory=list, max_length=MAX_CITATIONS,
        description="Policy passages the recommendation rests on. Required unless ESCALATE",
    )
    checks: Checks
    missing_info: list[str] = Field(default_factory=list, max_length=10, description="What is needed to decide (PEND_FOR_INFO)")
    risk_flags: list[RiskFlag] = Field(default_factory=list)

    @field_validator("rationale")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 10:
            raise ValueError("rationale too short")
        return v

    @field_validator("missing_info")
    @classmethod
    def _items(cls, v: list[str]) -> list[str]:
        out = [s.strip() for s in v]
        if any(not 2 <= len(s) <= 200 for s in out):
            raise ValueError("each item must be 2 to 200 characters")
        return out

    @field_validator("risk_flags")
    @classmethod
    def _unique_flags(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(v))

    @model_validator(mode="after")
    def _consistent(self) -> "RecommendationDraft":
        problems = []
        results = set(self.checks.model_dump().values())
        if self.recommendation != "ESCALATE" and not self.policy_citations:
            problems.append("policy_citations: at least one citation is required (unless ESCALATE)")
        ids = [c.chunk_id for c in self.policy_citations]
        if len(ids) != len(set(ids)):
            problems.append("policy_citations: each chunk_id only once")
        if self.recommendation == "APPROVE" and results & {"FAIL", "MISSING"}:
            problems.append("APPROVE needs every check PASS or NOT_APPLICABLE")
        if self.recommendation == "DENY" and "FAIL" not in results:
            problems.append("DENY needs at least one FAIL check")
        if self.recommendation == "PEND_FOR_INFO" and not self.missing_info:
            problems.append("PEND_FOR_INFO needs missing_info")
        if problems:
            raise ValueError("; ".join(problems))
        return self


class PolicyCitation(_Strict):
    chunk_id: str
    doc_id: str
    section: str
    citation: str = Field(examples=["PRIOR-AUTH-LIST-2026 §2.1"])
    quote: str

    @classmethod
    def from_draft(cls, c: CitationDraft) -> "PolicyCitation":
        # doc_id and section come from the chunk_id, so a real chunk can't be paired with a made-up section.
        m = CHUNK_ID_RE.match(c.chunk_id)
        assert m is not None  # validated by CitationDraft
        return cls(chunk_id=c.chunk_id, doc_id=m["doc_id"], section=m["section"],
                   citation=f"{m['doc_id']} §{m['section']}", quote=c.quote)


class AgentAnswer(_Strict):
    """What the agent recommended before an escalation rule changed it."""

    recommendation: RecommendationValue
    confidence: float = Field(ge=0.0, le=1.0)


class Recommendation(_Strict):
    """The stored recommendation. Always PENDING_REVIEW: only a human decides."""

    recommendation_id: str = Field(pattern=r"^REC-[0-9a-f]{12}$")
    claim_id: str
    status: Literal["PENDING_REVIEW"] = "PENDING_REVIEW"
    origin: Literal["agent", "system"] = Field(
        default="agent", description="system: written by code because the agent did not finish (always ESCALATE)")
    recommendation: RecommendationValue
    confidence: float = Field(ge=0.0, le=1.0)
    rationale: str
    policy_citations: list[PolicyCitation]
    checks: Checks
    missing_info: list[str]
    risk_flags: list[RiskFlag]
    # Deterministic escalation rules (guards.py policy_rules) that changed the agent's draft.
    rules_applied: list[str] = Field(default_factory=list)
    agent_recommendation: AgentAnswer | None = Field(
        default=None, description="The agent's own answer, kept when a rule changed the recommendation")
    # Traceability: which model and which exact prompt produced it, and which searches it may cite.
    llm_provider: str | None
    model: str | None
    prompt_version: str
    prompt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    search_ids: list[str]
    created_at: datetime

    @classmethod
    def from_draft(cls, draft: RecommendationDraft, **run_fields) -> "Recommendation":
        return cls(
            **draft.model_dump(exclude={"policy_citations"}),
            policy_citations=[PolicyCitation.from_draft(c) for c in draft.policy_citations],
            **run_fields,
        )
