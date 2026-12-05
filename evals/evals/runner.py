"""Runs the agent on answer-key claims in a sandbox and saves each result as soon as it is done.

Results go to evals/runs/<experiment>.jsonl, one line per review (gitignored). A run picks up where the
last one stopped: claims already saved are skipped, except those that ended in `llm_error` (rate limit,
quota, timeout), which are tried again. After `max_errors` provider errors in a row the run stops, so a
spent daily quota costs nothing more: run the same command again later.

Saved per review: the outcome, citations (section names), flags, rules, tool names, token counts, model
and prompt version, the rationale (sanitized), and PHI-leak counts. Never the claim, the notes, the
member's data or what was sent to the LLM.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sanitization import Sanitizer

from . import phi
from .sandbox import Sandbox

RUNS_DIR = Path(__file__).resolve().parents[1] / "runs"
REVIEWER = "evals"  # on whose behalf the agent reads the claims (in the sandbox's audit log only)
RETRY_STATUSES = ("llm_error",)
_rationale_sanitizer = Sanitizer(sensitive_keys={})


def experiment_name(provider: str | None, model: str | None, prompt_version: str | None = None) -> str:
    raw = "-".join(p for p in (provider, model, prompt_version) if p)
    return re.sub(r"[^A-Za-z0-9.]+", "-", raw).strip("-").lower() or "experiment"


class RunStore:
    """evals/runs/<experiment>.jsonl: append-only; the last line for a claim wins."""

    def __init__(self, experiment: str, runs_dir: Path = RUNS_DIR):
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,99}", experiment):
            raise ValueError("experiment: lowercase letters, digits, dots and dashes")
        self.experiment = experiment
        self.path = Path(runs_dir) / f"{experiment}.jsonl"

    def load(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        out: dict[str, dict] = {}
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                out[r["claim_id"]] = r
        return out

    def append(self, record: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    @staticmethod
    def experiments(runs_dir: Path = RUNS_DIR) -> list[str]:
        return sorted(p.stem for p in Path(runs_dir).glob("*.jsonl"))


def record_of(experiment: str, scenario: dict, result: Any, phi_counts: dict[str, int]) -> dict:
    """The saved form of one review (see the module docstring for what is and isn't kept)."""
    rec = result.recommendation
    rationale, _ = _rationale_sanitizer.sanitize_obj(rec.get("rationale") or "")
    return {
        "experiment": experiment,
        "claim_id": result.claim_id,
        "scenario": scenario.get("scenario", ""),
        "run_status": result.status,
        "stop_reason": result.stop_reason,
        "recommendation": rec["recommendation"],
        "confidence": rec["confidence"],
        "origin": rec["origin"],
        "risk_flags": list(rec.get("risk_flags") or []),
        "rules_applied": list(rec.get("rules_applied") or []),
        "agent_recommendation": rec.get("agent_recommendation"),
        "citations": [c["citation"] for c in rec.get("policy_citations") or []],
        "missing_info_count": len(rec.get("missing_info") or []),
        "rationale": rationale,
        "tools": [t["tool"] + ("" if t.get("outcome") == "ok" else f":{t.get('outcome')}") for t in result.tool_log],
        "usage": dict(result.usage),
        "duration_s": result.duration_s,
        "llm_provider": rec.get("llm_provider"),
        "model": rec.get("model"),
        "prompt_version": rec.get("prompt_version"),
        "prompt_sha256": rec.get("prompt_sha256"),
        "phi": phi_counts,
        "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


@dataclass
class RunSummary:
    experiment: str
    ran: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    stopped: str | None = None  # why the run stopped early


# make_llm(guard) -> (chat model with the guard attached, provider, model)
LlmFactory = Callable[[phi.RecordingGuard], tuple[Any, str | None, str | None]]


def run(scenarios: list[dict], store: RunStore, make_llm: LlmFactory, sandbox: Sandbox, *,
        rerun: bool = False, max_errors: int = 2, on_result: Callable[[dict], None] | None = None) -> RunSummary:
    """Review each scenario's claim once (see the module docstring). The sandbox must be entered."""
    from orchestrator.agent.graph import run_review

    done = {} if rerun else store.load()
    summary = RunSummary(store.experiment)
    errors_in_a_row = 0
    for s in scenarios:
        claim_id = s["claim_id"]
        prev = done.get(claim_id)
        if prev is not None and prev.get("run_status") not in RETRY_STATUSES:
            summary.skipped.append(claim_id)
            continue
        guard = phi.RecordingGuard()
        llm, provider, model = make_llm(guard)
        result = run_review(claim_id, REVIEWER, llm=llm, clients=sandbox.clients(), llm_provider=provider,
                            model=model, audit=sandbox.audit)
        ids = phi.identifiers(sandbox.member_of(claim_id), sandbox.notes_of(claim_id))
        counts = {"to_llm": phi.count(guard.sent, ids), "in_output": phi.in_result(result, ids)}
        guard.sent.clear()
        record = record_of(store.experiment, s, result, counts)
        store.append(record)
        summary.ran.append(claim_id)
        if on_result:
            on_result(record)
        errors_in_a_row = errors_in_a_row + 1 if result.status in RETRY_STATUSES else 0
        if max_errors and errors_in_a_row >= max_errors:
            summary.stopped = (f"{errors_in_a_row} provider errors in a row (last: {result.stop_reason}). "
                               "Likely a rate or daily limit: run the same command again later to continue.")
            break
    return summary
