"""Print each seed member's MBR- token, for calling the APIs locally.

    uv run python scripts/member_tokens.py
    uv run python scripts/member_tokens.py M-100008

Tokens depend on TOKEN_VAULT_KEY, so they differ per machine. Local dev
helper only: it reads synthetic seed data and prints no PII (member ID,
token and plan only).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from dotenv import load_dotenv

from tokenization import TokenKind, TokenVault, TokenVaultError

ROOT = Path(__file__).resolve().parents[1]


def main(argv: list[str] | None = None) -> int:
    load_dotenv(ROOT / ".env")
    wanted = set(sys.argv[1:] if argv is None else argv)
    members = json.loads((ROOT / "data/seed/members.json").read_text(encoding="utf-8"))
    try:
        vault = TokenVault.from_env()
    except TokenVaultError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    with vault:
        for m in members:
            if not wanted or m["member_id"] in wanted:
                token = vault.tokenize(m["member_id"], TokenKind.MEMBER_ID)
                print(f"{m['member_id']}  {token}  {m['plan_id']}  coverage ends {m['eligibility_end']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
