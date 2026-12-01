"""Decide a paused claim review as a human reviewer (Step 2.6). No LLM is called.

    uv run python scripts/decide.py THREAD_ID                       # show what is waiting
    uv run python scripts/decide.py THREAD_ID DENY "No PA on file." --as bob --role adjuster
    uv run python scripts/decide.py THREAD_ID APPROVE "Reviewed." --as sam --role senior_adjuster

THREAD_ID comes from `scripts/run_agent.py CLAIM --pause`. Actions: APPROVE,
DENY, PEND. The decision is sent to claims-api with a dev token for --as/--role
(signed with JWT_SECRET, 5 minutes), the way the workbench will send the
logged-in reviewer's token. claims-api decides whether that reviewer may: a
refusal is printed and the review stays paused. Needs claims-api (:8001).
Local POC only; production tokens come from the identity provider.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(ROOT / ".env")
    os.environ.setdefault("CHECKPOINT_DB", str(ROOT / "data/local/checkpoints.db"))
    os.environ.setdefault("AUDIT_DB", str(ROOT / "data/local/audit.db"))
    from guardrails import AuditError, AuthError, create_token
    from orchestrator.agent.graph import build_graph, resume_review
    from orchestrator.agent.hitl import ACTIONS, open_checkpointer

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("thread_id")
    ap.add_argument("action", nargs="?", choices=ACTIONS)
    ap.add_argument("reason", nargs="?")
    ap.add_argument("--as", dest="subject", default="bob", help="reviewer (default bob)")
    ap.add_argument("--role", default="adjuster", help="adjuster (default) or senior_adjuster; others are refused")
    args = ap.parse_args(argv)

    saver = open_checkpointer()
    try:
        if args.action is None:
            snap = build_graph(None, saver).get_state({"configurable": {"thread_id": args.thread_id}})
            if not snap.values:
                print("no review with this thread_id", file=sys.stderr)
                return 2
            v = snap.values
            if "human_review" not in snap.next:
                print(json.dumps({"waiting": False, "decision": v.get("decision")}, indent=2, ensure_ascii=False))
                return 0
            print(json.dumps({"waiting": True, **snap.tasks[0].interrupts[0].value}, indent=2, ensure_ascii=False))
            return 0
        if not args.reason:
            ap.error("a reason is required with an action")
        try:
            token = create_token(args.subject, [args.role], ttl_minutes=5)
        except (AuthError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        try:
            d = resume_review(args.thread_id, {"action": args.action, "reason": args.reason}, token, checkpointer=saver)
        except AuditError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    finally:
        saver.conn.close()

    if d.decided:
        x = d.decision
        agent = x["agent_recommendation"]
        agree = {True: f"agrees with the agent's {agent}", False: f"overrides the agent's {agent}",
                 None: "the agent had escalated"}[x["agrees_with_agent"]]
        print(f"{x['claim_id']}: {x['from_status']} → {x['status']} by {x['decided_by']} {x['roles']}"
              f" ({x['outcome']}); {agree}")
        return 0
    r = d.refusal or {}
    print(f"not applied: {r.get('outcome')}: {r.get('detail')}"
          + ("  (still waiting for a decision)" if d.awaiting_decision else ""), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
