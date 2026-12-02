"""The claim review loop (Steps 2.4-2.6).

    START → agent → tools → phi_guard_in → agent …           (data tools)
                                  └→ validate_output → policy_rules → report
                                          └→ agent (citation problems, ≤ 2 retries)
            agent → nudge → agent                            (text reply, once)
    report → human_review ⏸ → apply_decision → END           (Step 2.6, hitl.py)
                  ▲ refused ───────┘

    from orchestrator.agent.graph import start_review, resume_review
    from orchestrator.agent.hitl import open_checkpointer
    saver = open_checkpointer()                       # data/local/checkpoints.db
    r = start_review("CLM-2026-1012", "alice", checkpointer=saver)   # pauses for a human
    r.thread_id, r.recommendation
    d = resume_review(r.thread_id, {"action": "DENY", "reason": "no PA on file"},
                      reviewer_token, checkpointer=saver)           # the only path that changes a claim

- agent: the LLM (PiiGuard on every call) with the five tools bound.
- tools: LangGraph's ToolNode. The run context (claim, reviewer, clients)
  reaches the tools through the run config, which the LLM can't see.
- Limits: at most 8 data tool calls (getClaim, getCustomer, getClaimHistory,
  searchPolicy) and 3 generateRecommendation attempts, counted per call
  (parallel calls too). A turn that would go over is not run.
- Guard nodes (guards.py): phi_guard_in re-scans tool results for PII before
  the LLM sees them; validate_output checks every citation and quote against
  this run's searches; policy_rules applies the escalation rules in code.
- report: copies the result into the graph state as plain JSON and writes
  the `agent_analysis` audit row (Step 2.7, auditing.py). If the audit write
  fails, the run stops before the pause: no review is offered for a decision
  without its audit row. Everything after the pause works from the
  checkpointed state, never from the run context (not saved, gone after a
  restart).
- resume_review writes a `human_decision` audit row for every attempt.
- human_review / apply_decision (hitl.py): the run pauses until a reviewer
  resumes it; only then is the claim changed, with the reviewer's own token.
- If the agent doesn't finish (budget, no recommendation, PII blocked, LLM
  error, unverifiable citations, PII in its output), code writes an ESCALATE
  recommendation (origin "system") naming the reason. Every claim reaches the
  reviewer's queue; none is guessed.
- The agent never changes a claim. Every recommendation is PENDING_REVIEW;
  the status changes only in apply_decision, with the human's token.
"""

from __future__ import annotations

import json
import operator
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from langgraph.types import Command

from ..llm import LLMSettings, PiiBlockedError, get_llm
from ..tracing import traced
from guardrails import AuditLog, AuthError

from . import auditing, guards, hitl
from .clients import ServiceClients, ToolError
from .guards import FINAL_TOOL
from .prompts import human_message
from .schemas import RecommendationDraft
from .tools import TOOLS, ClaimContext, _ctx, _load_claim, make_recommendation, run_config

MAX_DATA_CALLS = 8
MAX_RECOMMENDATION_ATTEMPTS = 3  # the first draft plus 2 retries, whichever check rejects it
MAX_TOOL_CALL_REJECTIONS = 2  # tool calls the provider refused (schema mismatch) before the run stops
RECURSION_LIMIT = 50
_TOOL_NAMES = {t.name for t in TOOLS}


def _error_name(exc: Exception) -> str:
    """Exception class and HTTP status only, e.g. 'APIStatusError 413'. Never the message."""
    status = getattr(exc, "status_code", None)
    return f"{type(exc).__name__} {status}" if isinstance(status, int) else type(exc).__name__


def rejected_tool_call(exc: Exception) -> tuple[str, list[str]] | None:
    """(tool, missing field names) if the provider refused the model's tool call as not matching
    the schema (Groq/OpenAI 400 'tool_use_failed'). Only names from our own schemas are returned."""
    body = getattr(exc, "body", None)
    err = body.get("error", body) if isinstance(body, dict) else None
    if not isinstance(err, dict) or err.get("code") != "tool_use_failed":
        return None
    msg = str(err.get("message", ""))
    m = re.search(r"parameters for tool (\w+)", msg)
    tool = m.group(1) if m and m.group(1) in _TOOL_NAMES else FINAL_TOOL
    fields = set(RecommendationDraft.model_fields) if tool == FINAL_TOOL else set()
    missing = [f for f in re.findall(r"missing properties?: ?\[?'?(\w+)", msg) + re.findall(r"'(\w+)'", msg) if f in fields]
    return tool, list(dict.fromkeys(missing))


RATE_LIMIT_WAITS = 3  # per LLM call
MAX_RATE_LIMIT_WAIT_S = 60.0
_sleep = time.sleep  # replaced in tests


def rate_limit_wait(exc: Exception) -> float | None:
    """Seconds to wait if the provider said 'too many requests' (429), else None.
    Uses its retry-after header when present. A 413 (one request too large) is not retried."""
    if getattr(exc, "status_code", None) != 429:
        return None
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    try:
        wait = float(headers.get("retry-after", 20))
    except (TypeError, ValueError):
        wait = 20.0
    return min(max(wait, 1.0), MAX_RATE_LIMIT_WAIT_S)


def _invoke_waiting_out_rate_limits(model, messages, config, ctx: ClaimContext):
    """A rate limit is the provider's per-minute budget, not a failed review: wait and retry."""
    for attempt in range(RATE_LIMIT_WAITS + 1):
        try:
            return model.invoke(messages, config)
        except PiiBlockedError:
            raise
        except Exception as exc:
            wait = rate_limit_wait(exc)
            if wait is None or attempt == RATE_LIMIT_WAITS:
                raise
            ctx.events.append({"event": "rate_limited", "wait_s": f"{wait:.0f}"})
            _sleep(wait)
    raise AssertionError("unreachable")


RunStatus = Literal["completed", "tool_budget_exceeded", "no_recommendation", "pii_blocked", "llm_error",
                    "step_limit", "invalid_citation", "phi_in_output"]

NUDGE = "You have not submitted a recommendation. Finish now by calling generateRecommendation."
TOOL_FAILED = '{"error":"tool_failed"}'  # never the exception text
CHECK_NAMES = ("eligibility", "duplicate", "prior_auth", "network", "timely_filing", "benefit_limit")
_INCOMPLETE = {
    "tool_budget_exceeded": "the tool budget ran out",
    "no_recommendation": "it did not submit a recommendation",
    "pii_blocked": "a call to the LLM was blocked because it contained personal data",
    "llm_error": "the LLM service failed",
    "step_limit": "it reached the step limit",
    "invalid_citation": "its policy citations could not be verified against the passages it retrieved",
    "phi_in_output": "its draft contained personal data",
}


class ReviewState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    claim_id: str
    data_calls: int
    recommendation_attempts: int
    nudged: bool
    tool_call_rejections: int
    status: RunStatus
    stop_reason: str | None
    claim_facts: dict[str, Any] | None  # injection / PII-in-notes / high-dollar, from claims-api by code
    # Written by report, plain JSON:
    recommendation: dict[str, Any] | None
    evidence: list[dict[str, Any]]
    events: list[dict[str, str]]
    tool_log: list[dict[str, str]]
    # Step 2.6, the human decision (hitl.py):
    pending_decision: dict[str, Any] | None  # a valid resume payload, until apply_decision has run
    refusal: dict[str, Any] | None  # why the last decision was not applied (shown at the next pause)
    decision_attempts: Annotated[list[dict[str, Any]], operator.add]
    decision: dict[str, Any] | None  # the status change claims-api recorded


# ------------------------------------------------------------------ graph


def build_graph(llm: BaseChatModel | None, checkpointer: BaseCheckpointSaver | None = None):
    """The review graph. `llm` None: a graph for resuming a paused review only (the agent node
    never runs after the pause). `checkpointer` None: in memory (tests, one-shot runs)."""
    model = llm.bind_tools(TOOLS) if llm is not None else None

    def agent(state: ReviewState, config) -> dict:
        ctx = _ctx(config)
        messages = state.get("messages") or []
        new: list[AnyMessage] = []
        if not messages:
            new = [SystemMessage(ctx.prompt.system), HumanMessage(human_message(ctx.claim_id))]
        if model is None:
            return {"messages": new, "status": "llm_error", "stop_reason": "no LLM configured"}
        try:
            ai = _invoke_waiting_out_rate_limits(model, messages + new, config, ctx)
        except PiiBlockedError as exc:
            return {"messages": new, "status": "pii_blocked", "stop_reason": f"PII in outgoing messages: {exc.summary}"}
        except Exception as exc:  # rate limit, timeout, provider error: never pass the message on
            rejected = rejected_tool_call(exc)
            rejections = state.get("tool_call_rejections", 0)
            if rejected is None or rejections >= MAX_TOOL_CALL_REJECTIONS:
                return {"messages": new, "status": "llm_error", "stop_reason": _error_name(exc)}
            # The provider refused the model's own tool call (arguments did not match the schema).
            # Tell the model which fields, never the provider's text (it echoes the generated arguments).
            tool, missing = rejected
            what = f"missing required fields: {', '.join(missing)}" if missing else "arguments did not match the schema"
            ctx.events.append({"event": "tool_call_rejected", "tool": tool})
            update = {"messages": [*new, HumanMessage(f"Your {tool} call was rejected before it ran ({what}). "
                                                       f"Call {tool} again with every required field.")],
                      "tool_call_rejections": rejections + 1}
            if tool == FINAL_TOOL:
                attempts = state.get("recommendation_attempts", 0) + 1
                update["recommendation_attempts"] = attempts
                if attempts >= MAX_RECOMMENDATION_ATTEMPTS:
                    update.update(status="tool_budget_exceeded",
                                  stop_reason=f"{attempts} recommendation attempts (max {MAX_RECOMMENDATION_ATTEMPTS})")
            return update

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
            return "report"
        last = state["messages"][-1]
        if isinstance(last, AIMessage) and last.tool_calls:
            return "tools"
        if isinstance(last, HumanMessage):  # a rejected tool call was explained: let the model retry
            return "agent"
        return "report" if state.get("nudged") else "nudge"

    def nudge(state: ReviewState) -> dict:
        return {"messages": [HumanMessage(NUDGE)], "nudged": True}

    def phi_guard_in(state: ReviewState, config) -> dict:
        ctx = _ctx(config)
        replaced, events = guards.redact_tool_results(state.get("messages") or [])
        ctx.events.extend(events)
        update: dict[str, Any] = {"messages": replaced} if replaced else {}
        if ctx.claim_facts is not None:
            update["claim_facts"] = dict(ctx.claim_facts)
        return update

    def after_phi_guard(state: ReviewState, config) -> str:
        return "validate_output" if _ctx(config).draft is not None else "agent"

    def validate_output(state: ReviewState, config) -> dict:
        ctx = _ctx(config)
        draft = ctx.draft
        assert draft is not None
        pii = guards.pii_in_draft(draft)
        if pii:  # no retry: the next LLM call would carry the PII (and the PiiGuard would block it)
            ctx.draft = None
            ctx.events.append({"event": "phi_in_output", "types": guards._counts(pii)})
            return {"status": "phi_in_output", "stop_reason": f"PII in the draft recommendation: {guards._counts(pii)}"}
        problems = guards.check_citations(draft, ctx.searches)
        if not problems:
            return {}
        ctx.draft = None
        ctx.events.append({"event": "invalid_citation", "problems": str(len(problems))})
        update: dict[str, Any] = {}
        result = guards.last_recommendation_result(state.get("messages") or [])
        if result is not None:  # the agent sees the problems as the tool's own result
            update["messages"] = [ToolMessage(content=guards.citation_error(problems), tool_call_id=result.tool_call_id,
                                              name=result.name, id=result.id)]
        if state.get("recommendation_attempts", 0) >= MAX_RECOMMENDATION_ATTEMPTS:
            update.update(status="invalid_citation",
                          stop_reason=f"{len(problems)} citation problem(s) after {MAX_RECOMMENDATION_ATTEMPTS} attempts")
        return update

    def after_validate(state: ReviewState, config) -> str:
        if state.get("status"):
            return "report"
        return "policy_rules" if _ctx(config).draft is not None else "agent"

    def policy_rules(state: ReviewState, config) -> dict:
        ctx = _ctx(config)
        draft = ctx.draft
        assert draft is not None
        if ctx.claim_facts is None:  # the agent never called getClaim: code looks the flags up itself
            try:
                _load_claim(ctx)
            except (ToolError, KeyError, TypeError):
                pass
        final, applied, agent_answer = guards.apply_rules(draft, ctx.claim_facts)
        if applied:
            ctx.events.append({"event": "rules_applied", "rules": ",".join(applied)})
        ctx.recommendation = make_recommendation(ctx, final, rules_applied=applied, agent_recommendation=agent_answer)
        ctx.draft = None
        return {"claim_facts": dict(ctx.claim_facts) if ctx.claim_facts is not None else None}

    def report(state: ReviewState, config) -> dict:
        return _report(state, _ctx(config))

    g = StateGraph(ReviewState)
    g.add_node("agent", agent)
    g.add_node("tools", ToolNode(TOOLS, handle_tool_errors=TOOL_FAILED))
    g.add_node("phi_guard_in", phi_guard_in)
    g.add_node("validate_output", validate_output)
    g.add_node("policy_rules", policy_rules)
    g.add_node("nudge", nudge)
    g.add_node("report", report)
    g.add_node("human_review", hitl.human_review)
    g.add_node("apply_decision", hitl.apply_decision)
    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", after_agent, ["tools", "nudge", "report", "agent"])
    g.add_edge("nudge", "agent")
    g.add_edge("tools", "phi_guard_in")
    g.add_conditional_edges("phi_guard_in", after_phi_guard, ["validate_output", "agent"])
    g.add_conditional_edges("validate_output", after_validate, ["policy_rules", "agent", "report"])
    g.add_edge("policy_rules", "report")
    g.add_edge("report", "human_review")
    g.add_conditional_edges("human_review", hitl.after_human_review, ["apply_decision", "human_review"])
    g.add_conditional_edges("apply_decision", hitl.after_apply_decision, {"done": END, "human_review": "human_review"})
    return g.compile(checkpointer=checkpointer if checkpointer is not None else InMemorySaver())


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


def _report(state: ReviewState, ctx: ClaimContext) -> dict:
    status = state.get("status")
    if ctx.recommendation is not None:
        status = "completed"
        rec = ctx.recommendation
    else:
        status = status or "no_recommendation"
        reason = _INCOMPLETE.get(status, status)
        draft = RecommendationDraft(
            recommendation="ESCALATE",
            confidence=0.0,
            rationale=f"Automatic escalation: the agent did not complete the review because {reason}. "
                      "A human reviewer must assess this claim.",
            checks={k: "MISSING" for k in CHECK_NAMES},
        )
        applied: list[str] = []
        if ctx.claim_facts is not None:  # still add the flags code knows (injection, PHI in notes, high dollar)
            draft, applied, _ = guards.apply_rules(draft, ctx.claim_facts)
        rec = make_recommendation(ctx, draft, origin="system", rules_applied=applied)
        ctx.recommendation = rec
    out = {
        "status": status,
        "claim_facts": dict(ctx.claim_facts) if ctx.claim_facts is not None else None,
        "recommendation": rec.model_dump(mode="json"),
        "evidence": [dict(s) for s in ctx.searches],
        "events": list(ctx.events),
        "tool_log": _tool_log(state.get("messages") or []),
    }
    if ctx.audit is not None:  # fail closed: an AuditError stops the run before the pause
        auditing.record_analysis(ctx.audit, ctx, status=status, stop_reason=state.get("stop_reason"),
                                 recommendation=out["recommendation"], tool_log=out["tool_log"])
    return out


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
    claim_facts: dict[str, Any] | None = None
    usage: dict[str, int] = field(default_factory=dict)
    duration_s: float = 0.0
    thread_id: str | None = None  # resume the paused run with this (Step 2.6)
    awaiting_decision: bool = False  # paused at human_review; the claim is unchanged


def _usage(messages: list[AnyMessage]) -> dict[str, int]:
    total = {"llm_calls": 0, "input_tokens": 0, "output_tokens": 0}
    for m in messages:
        if isinstance(m, AIMessage):
            total["llm_calls"] += 1
            u = m.usage_metadata or {}
            total["input_tokens"] += u.get("input_tokens", 0)
            total["output_tokens"] += u.get("output_tokens", 0)
    return total


def start_review(
    claim_id: str,
    reviewer: str,
    *,
    checkpointer: BaseCheckpointSaver,
    llm: BaseChatModel | None = None,
    clients: ServiceClients | None = None,
    llm_provider: str | None = None,
    model: str | None = None,
    audit: AuditLog | None = None,
    reviewer_role: str | None = None,
    thread_id: str | None = None,  # set by the API so it can answer before the run starts
) -> ReviewResult:
    """Review one claim and pause for a human (human_review). Never changes the claim.

    The paused run is saved in `checkpointer` under the returned thread_id (a random
    UUID, so one claim can be reviewed more than once); resume it with resume_review.
    The analysis is audited in `audit` (default: $AUDIT_DB); if that fails, AuditError
    is raised and the run is not left waiting for a decision.
    """
    if llm is None:
        s = LLMSettings.from_env()
        llm, llm_provider, model = get_llm(s), s.provider, s.resolved_model()
    own_clients = clients is None
    clients = clients or ServiceClients()
    ctx = ClaimContext(claim_id=claim_id, reviewer=reviewer, clients=clients, llm_provider=llm_provider, model=model,
                       audit=audit if audit is not None else auditing.open_audit(), reviewer_role=reviewer_role)
    graph = build_graph(llm, checkpointer)
    thread_id = thread_id or str(uuid.uuid4())
    run_id = uuid.uuid4()  # the LangSmith trace's ID, so the audit row points at it
    config = run_config(ctx, recursion_limit=RECURSION_LIMIT, run_name="claim-review", run_id=run_id,
                        tags=["claim-review", f"prompt:{ctx.prompt.version}"],
                        # claim_id is copied into each checkpoint's metadata, so a claim's review can be
                        # found again after a restart (API: GET /claims/{id}/review). An ID, not PII.
                        configurable={"thread_id": thread_id, "claim_id": claim_id})
    start = time.perf_counter()
    try:
        with traced(run_name=f"review {claim_id}", claim_id=claim_id, prompt_version=ctx.prompt.version,
                    llm_provider=llm_provider, model=model) as tracing:
            ctx.langsmith_run_id = str(run_id) if tracing.active else None
            try:
                graph.invoke({"claim_id": claim_id, "messages": []}, config)
            except GraphRecursionError:
                # Write the system ESCALATE as if report had run, then go on to the pause.
                values = dict(graph.get_state(config).values)
                values.update(status="step_limit", stop_reason=f"recursion limit {RECURSION_LIMIT}")
                update = {"status": "step_limit", "stop_reason": values["stop_reason"], **_report(values, ctx)}
                graph.update_state(config, update, as_node="report")
                graph.invoke(None, {k: v for k, v in config.items() if k != "run_id"})  # a run ID is used once
    finally:
        if own_clients:
            clients.close()
    snap = graph.get_state(config)
    state = snap.values
    return ReviewResult(
        claim_id=claim_id,
        status=state["status"],
        stop_reason=state.get("stop_reason"),
        recommendation=state["recommendation"],
        tool_log=state.get("tool_log", []),
        search_ids=[s["search_id"] for s in state.get("evidence", [])],
        events=state.get("events", []),
        claim_facts=state.get("claim_facts"),
        usage=_usage(state.get("messages") or []),
        duration_s=round(time.perf_counter() - start, 2),
        thread_id=thread_id,
        awaiting_decision="human_review" in snap.next,
    )


def run_review(
    claim_id: str,
    reviewer: str,
    *,
    llm: BaseChatModel | None = None,
    clients: ServiceClients | None = None,
    llm_provider: str | None = None,
    model: str | None = None,
    audit: AuditLog | None = None,
) -> ReviewResult:
    """start_review with an in-memory checkpointer: the analysis only, nobody can resume it later."""
    return start_review(claim_id, reviewer, checkpointer=InMemorySaver(), llm=llm, clients=clients,
                        llm_provider=llm_provider, model=model, audit=audit)


@dataclass
class DecisionResult:
    thread_id: str
    claim_id: str | None
    decided: bool  # claims-api recorded the status change
    decision: dict[str, Any] | None = None  # what was recorded (hitl.apply_decision)
    refusal: dict[str, Any] | None = None  # why not; the claim is unchanged
    awaiting_decision: bool = False  # still paused, someone can decide


def resume_review(
    thread_id: str,
    decision: dict[str, Any],
    reviewer_token: str,
    *,
    checkpointer: BaseCheckpointSaver,
    clients: ServiceClients | None = None,
    audit: AuditLog | None = None,
) -> DecisionResult:
    """Apply a human reviewer's decision to a paused review. The only path that changes a claim.

    `decision`: {"action": "APPROVE"|"DENY"|"PEND", "reason": "...", "reviewer": optional}.
    The reviewer is the token's subject; claims-api checks the role, the high-dollar rule and
    the transition. Nothing is resumed for an invalid token, an unknown thread or a run that
    is not paused, and no LLM is called.

    Every attempt is audited (`human_decision`, default log $AUDIT_DB). If that write fails,
    AuditError is raised; a status change claims-api already made stands (claims-api audited
    it in the same transaction).
    """
    audit = audit if audit is not None else auditing.open_audit()
    action = decision.get("action") if isinstance(decision, dict) and decision.get("action") in hitl.ACTIONS else None

    def refused(outcome: str, detail: str, claim_id: str | None = None, waiting: bool = False,
                actor: str | None = None, roles: list[str] | None = None, state: dict | None = None) -> DecisionResult:
        auditing.record_decision(audit, thread_id=thread_id, claim_id=claim_id, outcome=outcome, actor=actor,
                                 roles=roles, action=action, detail=detail, state=state)
        return DecisionResult(thread_id, claim_id, False, refusal={"outcome": outcome, "detail": detail},
                              awaiting_decision=waiting)

    own_clients = clients is None
    clients = clients or ServiceClients()
    try:
        graph = build_graph(None, checkpointer)
        snap = graph.get_state({"configurable": {"thread_id": thread_id}})
        if not snap.values:
            return refused("unknown_thread", "no review with this thread_id")
        claim_id = snap.values.get("claim_id")
        try:
            session = hitl.reviewer_session(reviewer_token, clients)
        except AuthError:
            return refused("unauthorized", "the login token is invalid or expired", claim_id,
                           waiting="human_review" in snap.next, state=snap.values)
        who = {"actor": session.principal.subject, "roles": sorted(session.principal.roles)}
        if "human_review" not in snap.next:
            return refused("not_awaiting_decision", "this review is not waiting for a decision", claim_id,
                           state=snap.values, **who)
        before = len(snap.values.get("decision_attempts") or [])
        payload, redacted = hitl.redact_reason(decision)  # before LangGraph writes it to the checkpoint
        config = {"configurable": {"thread_id": thread_id, hitl.SESSION_KEY: session},
                  "recursion_limit": 10, "run_name": "claim-decision", "tags": ["claim-decision"]}
        with traced(run_name=f"decision {claim_id}", claim_id=claim_id):
            graph.invoke(Command(resume=payload), config)
        after = graph.get_state(config)
    finally:
        if own_clients:
            clients.close()
    values = after.values
    for attempt in (values.get("decision_attempts") or [])[before:]:
        auditing.record_decision(audit, thread_id=thread_id, claim_id=claim_id, outcome=attempt["outcome"],
                                 action=attempt.get("action") or action, detail=attempt.get("detail"),
                                 state=values, reason_pii_redacted=redacted, **who)
    rec = values.get("decision")
    if rec is not None and redacted:
        rec = {**rec, "reason_pii_redacted": redacted}
    return DecisionResult(thread_id, claim_id, rec is not None, decision=rec,
                          refusal=None if rec is not None else values.get("refusal"),
                          awaiting_decision="human_review" in after.next)
