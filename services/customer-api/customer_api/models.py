"""Response models. Each route returns exactly these fields (extra="forbid"), so a
new database column can't leak through a route by accident."""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MemberSummary(_Strict):
    """What the agent's getCustomer tool gets: plan and benefits, no identity."""

    member_token: str = Field(examples=["MBR-3f9a1c2b7d4e"])
    plan_id: str = Field(examples=["GOLD-PPO-2026"])
    group_number: str
    relationship: str
    eligibility_start: date
    eligibility_end: date | None
    deductible_in_network: float
    deductible_met: float
    deductible_remaining: float
    oop_max_in_network: float
    oop_met: float
    oop_remaining: float


class Eligibility(_Strict):
    member_token: str
    plan_id: str
    date: date
    eligible: bool
    reason: Literal["active", "before_coverage_start", "coverage_ended"]
    eligibility_start: date
    eligibility_end: date | None


class Address(_Strict):
    street: str
    city: str
    state: str
    zip: str


class MemberContact(_Strict):
    """Workbench only (adjuster roles). Never the SSN."""

    member_token: str
    first_name: str
    last_name: str
    dob: date
    address: Address
    phone: str
    email: str


class Health(_Strict):
    status: Literal["ok"]
