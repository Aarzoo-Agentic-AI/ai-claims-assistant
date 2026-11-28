"""Smoke test for the agent's tools (Step 2.2), against the running services. No LLM.

    uv run python scripts/tools_smoke.py CLM-2026-1012 [--reviewer alice]

Needs claims-api (:8001), customer-api (:8002) and policy-rag (:8003) running
with the same JWT_SECRET as .env. Calls the four data tools in the order the
agent would, then prints each result. Exit code 0 only if no tool returned an error.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles: show § correctly
    load_dotenv(ROOT / ".env")
    from orchestrator.agent import ClaimContext, ServiceClients, run_config
    from orchestrator.agent.tools import get_claim, get_claim_history, get_customer, search_policy

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("claim_id")
    ap.add_argument("--reviewer", default="smoke-test")
    ap.add_argument("--query", help="policy search query (default: built from the claim's CPT code)")
    args = ap.parse_args()

    errors = 0
    with ServiceClients() as clients:
        ctx = ClaimContext(claim_id=args.claim_id, reviewer=args.reviewer, clients=clients)
        cfg = run_config(ctx)

        def show(name: str, raw: str) -> dict:
            nonlocal errors
            data = json.loads(raw)
            errors += "error" in data
            print(f"\n=== {name} ===")
            print(json.dumps(data, indent=2, ensure_ascii=False))
            return data

        claim = show("getClaim", get_claim.invoke({"claim_id": args.claim_id}, config=cfg))
        if "error" in claim:
            return 1
        token, dos = claim["member_token"], claim["service_date"]
        member = show("getCustomer", get_customer.invoke({"member_token": token, "service_date": dos}, config=cfg))
        show("getClaimHistory", get_claim_history.invoke({"member_token": token, "as_of": dos}, config=cfg))
        if "plan_id" in member:
            query = args.query or f"prior authorization coverage CPT {claim['cpt_code']}"
            show("searchPolicy", search_policy.invoke(
                {"query": query, "plan_id": member["plan_id"], "service_date": dos}, config=cfg))

        print("\n=== run context ===")
        print(f"member_token={ctx.member_token} plan_id={ctx.plan_id} service_date={ctx.service_date}")
        print(f"searches={[s['search_id'] for s in ctx.searches]} events={ctx.events}")
    print(f"\n{'OK' if not errors else f'{errors} tool error(s)'}")
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
