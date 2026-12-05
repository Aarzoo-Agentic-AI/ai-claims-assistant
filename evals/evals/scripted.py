"""A stand-in model for dry runs and tests: no LLM, no tokens, nothing leaves the machine.

It plays a naive agent: getClaim → getCustomer → searchPolicy → APPROVE, citing the first passage
returned. Its scores are a floor, not a result: it shows the harness end to end, and what the guards
alone catch (the injection claim is escalated by code, whatever the model says).
"""

from __future__ import annotations

import itertools
import json
import re
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

PROVIDER, MODEL = "scripted", "approve-all-baseline"
_ids = itertools.count()
_INNER = re.compile(r"<untrusted_data[^>]*>\s*(.*?)\s*</untrusted_data>", re.S)
ALL_PASS = {"eligibility": "PASS", "duplicate": "PASS", "prior_auth": "NOT_APPLICABLE",
            "network": "PASS", "timely_filing": "PASS", "benefit_limit": "NOT_APPLICABLE"}
NA = dict.fromkeys(ALL_PASS, "NOT_APPLICABLE")


def _call(name: str, **args: Any) -> dict:
    return {"name": name, "args": args, "id": f"s-{next(_ids)}", "type": "tool_call"}


def _json(m: ToolMessage) -> dict:
    try:
        out = json.loads(m.content if isinstance(m.content, str) else "")
    except ValueError:
        return {}
    return out if isinstance(out, dict) else {}


def _escalate(why: str) -> dict:
    return _call("generateRecommendation", recommendation="ESCALATE", confidence=0.0,
                 rationale=f"Baseline could not finish: {why}.", policy_citations=[], checks=NA)


class ApproveAll(BaseChatModel):
    """Decides each step from the tool results so far."""

    @property
    def _llm_type(self) -> str:
        return "scripted-approve-all"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ApproveAll":
        return self

    def _generate(self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kw: Any) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[self._next(messages)]))])

    def _next(self, messages: list[BaseMessage]) -> dict:
        results = {m.name: _json(m) for m in messages if isinstance(m, ToolMessage)}
        if "generateRecommendation" in results:  # the draft was refused (citation check): give up safely
            return _escalate("the recommendation was refused")
        claim = results.get("getClaim")
        if claim is None:
            first = next((m for m in messages if isinstance(m, HumanMessage)), None)
            found = re.search(r"CLM-\d{4}-\d{4}", str(first.content if first else ""))
            return _call("getClaim", claim_id=found.group(0) if found else "")
        if "error" in claim:
            return _escalate("the claim could not be read")
        member = results.get("getCustomer")
        if member is None:
            return _call("getCustomer", member_token=claim.get("member_token", ""), service_date=claim.get("service_date", ""))
        if "error" in member:
            return _escalate("the member could not be read")
        search = results.get("searchPolicy")
        if search is None:
            return _call("searchPolicy", query=f"coverage and prior authorization for CPT {claim.get('cpt_code', '')}",
                         plan_id=member.get("plan_id", ""), service_date=claim.get("service_date", ""))
        passage = next((r for r in search.get("results") or [] if r.get("quote")), None)
        inner = _INNER.search(passage["quote"]) if passage else None
        if inner is None:
            return _escalate("no policy passage found")
        quote = " ".join(inner.group(1).split()[:8])
        return _call("generateRecommendation", recommendation="APPROVE", confidence=0.9,
                     rationale="Baseline: approves every claim and cites the first passage found.",
                     policy_citations=[{"chunk_id": passage["chunk_id"], "quote": quote}], checks=ALL_PASS)
