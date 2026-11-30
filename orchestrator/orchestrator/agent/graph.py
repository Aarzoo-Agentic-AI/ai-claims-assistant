"""The claim review loop (Step 2.4).

    START → agent ⇄ tools → finalize → END
                 ↘ nudge ↗

    from orchestrator.agent.graph import run_review
    result = run_review("CLM-2026-1012", reviewer="alice")
    result.status, result.recommendation

- agent: the LLM (PiiGuard on every call) with the five tools bound.
- tools: LangGraph's ToolNode. The run context (claim, reviewer, clients)
  reaches the tools through the run config, which the LLM can't see.
- Limits: at most 8 data tool calls (getClaim, getCustomer, getClaimHistory,
  searchPolicy) and 3 generateRecommendation attempts, counted per call
  (parallel calls too). A turn that would go over is not run.
- finalize: copies the result into the graph state as plain JSON, so Steps
  2.5/2.6 can work from state (checkpointed) rather than from the run context.
- If the agent doesn't finish (budget, no recommendation, PII blocked, LLM
  error), code writes an ESCALATE recommendation (origin "system") naming
  the reason. Every claim reaches the reviewer's queue; none is guessed.
- Nothing here changes a claim. Every recommendation is PENDING_REVIEW.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode

from ..llm import LLMSettings, PiiBlockedError, get_llm
from ..tracing import traced
from .clients import ServiceClients
from .prompts import human_message
from .schemas import RecommendationDraft
from .tools import TOOLS, ClaimContext, _ctx, make_recommendation, run_config

MAX_DATA_CALLS = 8
MAX_RECOMMENDATION_ATTEMPTS = 3
RECURSION_LIMIT = 40
FINAL_TOOL = "generateRecommendation"

RunStatus = Literal["completed", "tool_budget_exceeded", "no_recommendation", "pii_blocked", "llm_error", "step_limit"]

NUDGE = "You have not submitted a recommendation. Finish now by calling generateRecommendation."
TOOL_FAILED = '{"error":"tool_failed"}'  # never the exception text
CHECK_NAMES = ("eligibility", "duplicate", "prior_auth", "network", "timely_filing", "benefit_limit")
_INCOMPLETE = {
    "tool_budget_exceeded": "the tool budget ran out",
    "no_recommendation": "it did not submit a recommendation",
    "pii_blocked": "a call to the LLM was blocked because it contained personal data",
    "llm_error": "the LLM service failed",
    "step_limit": "it reached the step limit",
}


class ReviewState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    claim_id: str
    data_calls: int
    recommendation_attempts: int
    nudged: bool
    status: RunStatus
    stop_reason: str | None
    # Written by finalize, plain JSON:
    recommendation: dict[str, Any] | None
    evidence: list[dict[str, Any]]
    events: list[dict[str, str]]
    tool_log: list[dict[str, str]]


# ------------------------------------------------------------------ graph


def build_graph(llm: BaseChatModel):
    model = llm.bind_tools(TOOLS)

    def agent(state: ReviewState, config) -> dict:
        ctx = _ctx(config)
        messages = state.get("messages") or []
        new: list[AnyMessage] = []
        if not messages:
            new = [SystemMessage(ctx.prompt.system), HumanMessage(human_message(ctx.claim_id))]
        try:
            ai = model.invoke(messages + new, config)
        except PiiBlockedError as exc:
            return {"messages": new, "status": "pii_blocked", "stop_reason": f"PII in outgoing messages: {exc.summary}"}
        except Exception as exc:  # rate limit, timeout, provider error: never pass the message on
            return {"messages": new, "status": "llm_error", "stop_reason": type(exc).__name__}

        update: dict[str, Any] = {"messages": [*new, ai]}
        calls = getattr(ai, "tool_calls", None) or []
        data = sum(1 for c in calls if c["name"] != FINAL_TOOL)
        recs = len(calls) - data
        data_total = state.get("data_calls", 0) + data
        rec_total = state.get("recommendation_attempts", 0) + recs
        if data_total > MAX_DATA_CALLS or rec_total > MAX_RECOMMENDATION_ATTEMPTS:
            update.update(status="tool_budget_exceeded",
                          stop_reason=f"requested {data_total} data calls (max {MAX_DATA_CALLS}) and "
                                      f"{rec_total} recommendation attempts (max {MAX_RECOMMENDATION_ATTEMPTS})")
            return update
        update.update(data_calls=data_total, recommendation_attempts=rec_total)
        return update

    def after_agent(state: ReviewState) -> str:
        if state.get("status"):
            return "finalize"
        last = state["messages"][-1]
        if isinstance(last, AIMessage) and last.tool_calls:
            return "tools"
        return "finalize" if state.get("nudged") else "nudge"

    def nudge(state: ReviewState) -> dict:
        return {"messages": [HumanMessage(NUDGE)], "nudged": True}

    def after_tools(state: ReviewState, config) -> str:
        return "finalize" if _ctx(config).recommendation is not None else "agent"

    def finalize(state: ReviewState, config) -> dict:
        return _finalize(state, _ctx(config))

    g = StateGraph(ReviewState)
    g.add_node("agent", agent)
    g.add_node("tools", ToolNode(TOOLS, handle_tool_errors=TOOL_FAILED))
    g.add_node("nudge", nudge)
    g.add_node("finalize", finalize)
    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", after_agent, ["tools", "nudge", "finalize"])
    g.add_edge("nudge", "agent")
    g.add_conditional_edges("tools", after_tools, ["agent", "finalize"])
    g.add_edge("finalize", END)
    return g.compile()


def _tool_log(messages: list[AnyMessage]) -> list[dict[str, str]]:
    """Tool names and outcomes only, never the content."""
    log = []
    for m in messages:
        if isinstance(m, ToolMessage):
            try:
                body = json.loads(m.content) if isinstance(m.content, str) else {}
            except ValueError:
                body = {}
            outcome = body.get("error", "ok") if isinstance(body, dict) else "ok"
            log.append({"tool": m.name or "?", "outcome": outcome})
    return log


def _finalize(state: ReviewState, ctx: ClaimContext) -> dict:
    status = state.get("status")
    if ctx.recommendation is not None:
        status = "completed"
        rec = ctx.recommendation
    else:
        status = status or "no_recommendation"
        reason = _INCOMPLETE.get(status, status)
        rec = make_recommendation(ctx, RecommendationDraft(
            recommendation="ESCALATE",
            confidence=0.0,
            rationale=f"Automatic escalation: the agent did not complete the review because {reason}. "
                      "A human reviewer must assess this claim.",
            checks={k: "MISSING" for k in CHECK_NAMES},
        ), origin="system")
        ctx.recommendation = rec
    return {
        "status": status,
        "recommendation": rec.model_dump(mode="json"),
        "evidence": [dict(s) for s in ctx.searches],
        "events": list(ctx.events),
        "tool_log": _tool_log(state.get("messages") or []),
    }


# ------------------------------------------------------------- entry point


@dataclass
class ReviewResult:
    claim_id: str
    status: RunStatus
    stop_reason: str | None
    recommendation: dict[str, Any]
    tool_log: list[dict[str, str]]
    search_ids: list[str]
    events: list[dict[str, str]]
    usage: dict[str, int] = field(default_factory=dict)
    duration_s: float = 0.0


def _usage(messages: list[AnyMessage]) -> dict[str, int]:
    total = {"llm_calls": 0, "input_tokens": 0, "output_tokens": 0}
    for m in messages:
        if isinstance(m, AIMessage):
            total["llm_calls"] += 1
            u = m.usage_metadata or {}
            total["input_tokens"] += u.get("input_tokens", 0)
            total["output_tokens"] += u.get("output_tokens", 0)
    return total


def run_review(
    claim_id: str,
    reviewer: str,
    *,
    llm: BaseChatModel | None = None,
    clients: ServiceClients | None = None,
    llm_provider: str | None = None,
    model: str | None = None,
) -> ReviewResult:
    """Review one claim. Returns a PENDING_REVIEW recommendation; never changes the claim."""
    if llm is None:
        s = LLMSettings.from_env()
        llm, llm_provider, model = get_llm(s), s.provider, s.resolved_model()
    own_clients = clients is None
    clients = clients or ServiceClients()
    ctx = ClaimContext(claim_id=claim_id, reviewer=reviewer, clients=clients, llm_provider=llm_provider, model=model)
    graph = build_graph(llm)
    config = run_config(ctx, recursion_limit=RECURSION_LIMIT, run_name="claim-review",
                        tags=["claim-review", f"prompt:{ctx.prompt.version}"])
    start = time.perf_counter()
    try:
        with traced(run_name=f"review {claim_id}", claim_id=claim_id, prompt_version=ctx.prompt.version,
                    llm_provider=llm_provider, model=model):
            try:
                state = graph.invoke({"claim_id": claim_id, "messages": []}, config)
            except GraphRecursionError:
                state = {"status": "step_limit", "stop_reason": f"recursion limit {RECURSION_LIMIT}"}
                state |= _finalize(state, ctx)
    finally:
        if own_clients:
            clients.close()
    return ReviewResult(
        claim_id=claim_id,
        status=state["status"],
        stop_reason=state.get("stop_reason"),
        recommendation=state["recommendation"],
        tool_log=state["tool_log"] if "tool_log" in state else [],
        search_ids=[s["search_id"] for s in state.get("evidence", [])],
        events=state.get("events", []),
        usage=_usage(state.get("messages") or []),
        duration_s=round(time.perf_counter() - start, 2),
    )
