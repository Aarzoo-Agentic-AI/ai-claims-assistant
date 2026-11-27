"""Request and response models for the search API (extra="forbid")."""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SearchRequest(_Strict):
    """Written by the agent (LLM), so every field here can only NARROW what is returned.
    Who may see what (tenant, roles, clearance) comes from the login token."""

    query: str = Field(min_length=2, max_length=500, examples=["prior authorization lumbar MRI"])
    plan_id: str | None = Field(default=None, pattern=r"^[A-Z0-9-]{3,40}$", examples=["GOLD-PPO-2026"])
    service_date: date | None = Field(default=None, description="Only policies in effect on this date")
    k: int = Field(default=5, ge=1, le=10)


class PolicyResult(_Strict):
    citation: str = Field(examples=["GOLD-PPO-EOC-2026 §7.4"])
    chunk_id: str
    doc_id: str
    doc_type: str
    section: str
    section_title: str
    quote: str = Field(description="Guarded chunk text: access, integrity, injection and PII checked")
    page_start: int
    page_end: int
    effective_date: str | None
    end_date: str | None
    score: float | None = None


class SearchResponse(_Strict):
    search_id: str = Field(description="Audit reference; cite results from this search only")
    results: list[PolicyResult]
    blocked: int = Field(description="Results removed by the retrieval guard (reasons are in the audit log)")
    query_pii_redacted: int = Field(description="PII values removed from the query before it was embedded or logged")


class Health(_Strict):
    status: Literal["ok"]
    chunks: int
    embedding_model: str | None
