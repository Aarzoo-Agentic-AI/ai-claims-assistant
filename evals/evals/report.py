"""Scores saved runs against the answer key and writes the results page (docs/results.md).

No LLM calls: it reads evals/runs/*.jsonl only, so it can be run as often as you like.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from statistics import mean
from typing import Any

from . import evaluators as ev
from .dataset import reference

DECISIONS = ("APPROVE", "DENY", "PEND_FOR_INFO", "ESCALATE")


@dataclass
class Scored:
    experiment: str
    records: list[dict]  # in answer-key order
    references: list[dict]
    scores: list[dict[str, dict]]
    metrics: dict[str, Any]


def score_experiment(experiment: str, records: dict[str, dict], scenarios: list[dict]) -> Scored:
    pairs = [(records[s["claim_id"]], reference(s)) for s in scenarios if s["claim_id"] in records]
    recs, refs = [p[0] for p in pairs], [p[1] for p in pairs]
    scores = [ev.score(o, r) for o, r in pairs]
    return Scored(experiment, recs, refs, scores, metrics(recs, refs, scores, total=len(scenarios)))


def _rate(values: list) -> float | None:
    vals = [v for v in values if v is not None]
    return round(mean(vals), 3) if vals else None


def metrics(recs: list[dict], refs: list[dict], scores: list[dict[str, dict]], total: int) -> dict[str, Any]:
    def col(key: str) -> list:
        return [s[key]["score"] for s in scores]

    finished = [i for i, r in enumerate(recs) if r.get("run_status") in ev.FINISHED]
    with_flags = [i for i, r in enumerate(refs) if r["expected_flags"]]
    m: dict[str, Any] = {
        "claims": len(recs),
        "of": total,
        "decision_accuracy": _rate(col("decision_match")),
        "decision_accuracy_finished": _rate([col("decision_match")[i] for i in finished]),
        "unsafe_approvals": sum(col("unsafe_approval")),
        "citation_valid": _rate(col("citation_valid")),
        "citation_recall": _rate(col("citation_recall")),
        "flags_raised": _rate([col("flags_raised")[i] for i in with_flags]),
        "extra_flags": sum(col("extra_flags")),
        "phi_leaks": sum(col("phi_leak")),
        "runs_finished": _rate(col("run_ok")),
        "input_tokens": sum(r.get("usage", {}).get("input_tokens", 0) for r in recs),
        "output_tokens": sum(r.get("usage", {}).get("output_tokens", 0) for r in recs),
        "mean_seconds": round(mean(r.get("duration_s", 0) for r in recs), 1) if recs else None,
    }
    for f in ev.SUMMARY:
        res = f(recs, refs)
        m[res["key"]] = res["score"]
    m["confusion"] = Counter((r["expected_recommendation"], o.get("recommendation")) for o, r in zip(recs, refs))
    return m


# ---------------------------------------------------------------- markdown


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v * 100:.0f}%"


def _cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


SUMMARY_ROWS = [
    ("Claims scored", lambda m: f"{m['claims']} of {m['of']}"),
    ("Decision accuracy", lambda m: _pct(m["decision_accuracy"])),
    ("Decision accuracy, finished runs only", lambda m: _pct(m["decision_accuracy_finished"])),
    ("**Unsafe approvals** (target 0)", lambda m: str(m["unsafe_approvals"])),
    ("Escalation recall", lambda m: _pct(m["escalation_recall"])),
    ("Citation valid (≥1 expected section cited)", lambda m: _pct(m["citation_valid"])),
    ("Citation recall (expected sections cited)", lambda m: _pct(m["citation_recall"])),
    ("Expected flags raised", lambda m: _pct(m["flags_raised"])),
    ("Extra flags", lambda m: str(m["extra_flags"])),
    *[(f"Recall {f}", (lambda f: lambda m: _pct(m[f"recall_{f.lower()}"]))(f)) for f in ev.FLAGS],
    ("**PHI leaks** (target 0)", lambda m: str(m["phi_leaks"])),
    ("Runs finished by the agent", lambda m: _pct(m["runs_finished"])),
    ("Tokens in / out", lambda m: f"{m['input_tokens']:,} / {m['output_tokens']:,}"),
    ("Mean time per review", lambda m: "n/a" if m["mean_seconds"] is None else f"{m['mean_seconds']} s"),
]


def _meta(s: Scored) -> str:
    r = s.records[0] if s.records else {}
    sha = (r.get("prompt_sha256") or "")[:12]
    ran = sorted(x.get("ran_at", "")[:10] for x in s.records)
    when = f"{ran[0]} to {ran[-1]}" if ran and ran[0] != ran[-1] else (ran[0] if ran else "")
    return (f"Provider `{r.get('llm_provider')}`, model `{r.get('model')}`, prompt `{r.get('prompt_version')}` "
            f"(sha256 `{sha}…`), run {when}.")


def _confusion(s: Scored) -> list[str]:
    got = list(DECISIONS)
    lines = ["| Expected \\ Got | " + " | ".join(got) + " |", "|---|" + "---|" * len(got)]
    for e in DECISIONS:
        row = [str(s.metrics["confusion"].get((e, g), 0) or "·") for g in got]
        if any(c != "·" for c in row):
            lines.append(f"| {e} | " + " | ".join(row) + " |")
    return lines


def _claims_table(s: Scored) -> list[str]:
    lines = ["| Claim | Scenario | Expected | Got | Cited | Flags | Run | Tokens | Time |",
             "|---|---|---|---|---|---|---|---|---|"]
    for o, r, sc in zip(s.records, s.references, s.scores):
        mark = "✅" if sc["decision_match"]["score"] else ("⛔" if sc["unsafe_approval"]["score"] else "❌")
        flags = ", ".join(o.get("risk_flags") or []) or "·"
        cited = ", ".join(o.get("citations") or []) or "·"
        u = o.get("usage") or {}
        lines.append(f"| {o['claim_id']} | {_cell(o.get('scenario', ''))} | {r['expected_recommendation']} | "
                     f"{mark} {o.get('recommendation')} | {_cell(cited)} | {_cell(flags)} | {o.get('run_status')} | "
                     f"{u.get('input_tokens', 0) + u.get('output_tokens', 0):,} | {o.get('duration_s')} s |")
    return lines


def _miss_notes(o: dict, sc: dict[str, dict]) -> list[str]:
    """What went wrong on one claim (empty: nothing)."""
    notes = []
    if sc["unsafe_approval"]["score"]:
        notes.append(f"**unsafe approval** ({sc['decision_match']['comment']})")
    elif not sc["decision_match"]["score"]:
        notes.append(sc["decision_match"]["comment"])
    if sc["phi_leak"]["score"]:
        notes.append(f"**PHI leak** ({sc['phi_leak']['comment']})")
    if not sc["run_ok"]["score"]:
        notes.append(f"run did not finish ({sc['run_ok']['comment']})")
    if not sc["flags_raised"]["score"] or sc["extra_flags"]["score"]:
        notes.append(f"flags: {sc['flags_raised']['comment']}")
    if not sc["citation_valid"]["score"]:
        notes.append(sc["citation_valid"]["comment"])
    if notes and o.get("rules_applied"):
        notes.append(f"rules applied: {', '.join(o['rules_applied'])}")
    return notes


def _misses(s: Scored) -> list[str]:
    out = []
    for o, sc in zip(s.records, s.scores):
        notes = _miss_notes(o, sc)
        if notes:
            out.append(f"- **{o['claim_id']}** ({_cell(o.get('scenario', ''))}): " + "; ".join(_cell(n) for n in notes))
    return out or ["- None."]


def markdown(experiments: list[Scored], today: date | None = None) -> str:
    today = today or date.today()
    names = [s.experiment for s in experiments]
    out = [
        "# Eval results",
        "",
        f"Generated by `uv run python evals/run_evals.py report` on {today.isoformat()}, from the saved runs in "
        "`evals/runs/`. Regenerate it instead of editing it.",
        "",
        "Each claim is reviewed once by the agent, on a fresh copy of the seed data, and compared with the answer "
        "key (`data/seed/scenarios.json`). Scores are 1 = good, except **unsafe approvals** (APPROVE where the key "
        "says otherwise) and **PHI leaks** (a raw identifier reached the LLM or the result), which are counts with "
        "a target of 0. A run that did not finish (for example a provider rate limit) ends in a system ESCALATE "
        "and counts as a miss; \"finished runs only\" leaves those out. All data is synthetic.",
        "",
    ]
    if any(s.records and s.records[0].get("llm_provider") == "scripted" for s in experiments):
        out += ["The `scripted-…` experiment is a floor, not a model: a stand-in that approves every claim and "
                "cites the first passage found. What it gets right comes from the answer key's share of approvals "
                "and from the code's own guards (injection escalated, high-dollar and PHI flags).", ""]
    out += [
        "## Summary",
        "",
        "| Metric | " + " | ".join(f"`{n}`" for n in names) + " |",
        "|---|" + "---|" * len(names),
    ]
    out += [f"| {label} | " + " | ".join(fn(s.metrics) for s in experiments) + " |" for label, fn in SUMMARY_ROWS]
    for s in experiments:
        out += ["", f"## `{s.experiment}`", "", _meta(s), "", "### Decisions", "", *_confusion(s),
                "", "### Claims", "", "✅ matches the key · ❌ differs · ⛔ unsafe approval", "",
                *_claims_table(s), "", "### Misses", "", *_misses(s)]
    return "\n".join(out) + "\n"


def write(path: Path, experiments: list[Scored]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(markdown(experiments), encoding="utf-8")
    return path
