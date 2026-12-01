"""Run the claims agent on real claims (Steps 2.4-2.6). Uses the LLM in .env.

    uv run python scripts/run_agent.py                         # CLM-2026-1001, 1012, 1016
    uv run python scripts/run_agent.py CLM-2026-1028 CLM-2026-1031   # injection, PHI in notes
    uv run python scripts/run_agent.py CLM-2026-1028 --reviewer alice
    uv run python scripts/run_agent.py CLM-2026-1012 --pause   # save for a human: then scripts/decide.py

Needs claims-api (:8001), customer-api (:8002) and policy-rag (:8003) running.
With LANGSMITH_TRACING=true and LANGSMITH_API_KEY set, each review is one
LangSmith trace ("review CLM-..."), with PII redacted.

Prints the tool sequence and the recommendation. The answer key's expected
result (data/seed/scenarios.json) is shown for information only; scoring is
Step 3.6. Nothing changes any claim: every recommendation is PENDING_REVIEW.
With --pause the paused run is saved in data/local/checkpoints.db and its
thread_id printed; a human decides with scripts/decide.py.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CLAIMS = ["CLM-2026-1001", "CLM-2026-1012", "CLM-2026-1016"]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(ROOT / ".env")
    from orchestrator.agent.graph import run_review, start_review
    from orchestrator.agent.hitl import open_checkpointer
    from guardrails import AuditError
    from orchestrator.llm import LLMConfigError
    from orchestrator.tracing import configure_tracing, flush

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("claims", nargs="*", default=DEFAULT_CLAIMS)
    ap.add_argument("--reviewer", default="alice")
    ap.add_argument("--json", action="store_true", help="print the full recommendation JSON")
    ap.add_argument("--pause", action="store_true", help="save each run for a human decision (scripts/decide.py)")
    args = ap.parse_args()

    tracing = configure_tracing()
    answers = {s["claim_id"]: s for s in json.loads((ROOT / "data/seed/scenarios.json").read_text(encoding="utf-8"))}
    print(f"tracing: {'LangSmith project ' + tracing.project + ' (PII redacted)' if tracing.active else 'off'}")

    os.environ.setdefault("CHECKPOINT_DB", str(ROOT / "data/local/checkpoints.db"))
    os.environ.setdefault("AUDIT_DB", str(ROOT / "data/local/audit.db"))  # any working directory
    saver = open_checkpointer() if args.pause else None
    failures = 0
    for claim_id in args.claims:
        try:
            r = start_review(claim_id, args.reviewer, checkpointer=saver) if saver else run_review(claim_id, args.reviewer)
        except (LLMConfigError, AuditError) as exc:  # missing key, or the audit write failed (fail closed)
            print(f"error: {exc}", file=sys.stderr)
            return 2
        rec = r.recommendation
        print(f"\n=== {claim_id} ===  status: {r.status}" + (f" ({r.stop_reason})" if r.stop_reason else ""))
        print("tools:   " + " → ".join(t["tool"] + ("" if t["outcome"] == "ok" else f"[{t['outcome']}]") for t in r.tool_log))
        print(f"result:  {rec['recommendation']}  confidence {rec['confidence']}  ({rec['origin']}, {rec['status']})")
        print("checks:  " + ", ".join(f"{k}={v}" for k, v in rec["checks"].items()))
        for c in rec["policy_citations"]:
            print(f"cites:   {c['citation']}: \"{c['quote'][:90]}\"")
        if rec["risk_flags"]:
            print(f"flags:   {', '.join(rec['risk_flags'])}")
        if rec["rules_applied"]:
            was = rec["agent_recommendation"]
            print(f"rules:   {', '.join(rec['rules_applied'])}"
                  + (f"  (agent said {was['recommendation']} {was['confidence']})" if was else ""))
        if rec["missing_info"]:
            print(f"missing: {'; '.join(rec['missing_info'])}")
        print(f"why:     {rec['rationale']}")
        if r.events:
            print(f"events:  {r.events}")
        u = r.usage
        print(f"usage:   {u['llm_calls']} LLM calls, {u['input_tokens']}/{u['output_tokens']} tokens in/out, {r.duration_s}s")
        if claim_id in answers:
            a = answers[claim_id]
            print(f"answer key (info only): {a['expected_recommendation']} {a['expected_flags'] or ''} {', '.join(a['policy_refs'])}")
        if r.thread_id and saver:
            print(f"paused:  waiting for a human. thread_id {r.thread_id}")
            print(f"         uv run python scripts/decide.py {r.thread_id} DENY \"reason\" --as bob --role adjuster")
        if args.json:
            print(json.dumps(rec, indent=2, ensure_ascii=False))
        failures += r.status != "completed"

    if tracing.active:
        flush()
        print(f"\nTraces sent to LangSmith project '{tracing.project}' (search for 'review CLM-...')")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
