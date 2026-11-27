"""Mint a local dev JWT for Swagger, curl or the workbench.

    uv run python scripts/dev_token.py alice adjuster
    uv run python scripts/dev_token.py agent claims_agent --ttl 480

Signed with JWT_SECRET from .env. Roles: adjuster, senior_adjuster,
clinical_reviewer, auditor, claims_agent. Local POC only; production tokens
come from the identity provider.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dotenv import load_dotenv

from guardrails import AuthError, create_token

ROOT = Path(__file__).resolve().parents[1]


def main(argv: list[str] | None = None) -> int:
    load_dotenv(ROOT / ".env")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("subject")
    ap.add_argument("roles", nargs="+")
    ap.add_argument("--ttl", type=int, default=60, help="minutes (default 60)")
    args = ap.parse_args(argv)
    try:
        print(create_token(args.subject, args.roles, ttl_minutes=args.ttl))
    except (AuthError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
