"""Load the seed data into the local SQLite databases for the mock APIs.

    uv run python scripts/seed_db.py

Needs TOKEN_VAULT_KEY in .env: every member identifier is stored as a vault
token, and the plain values live only (encrypted) in the token vault.
Safe to re-run; tokens are deterministic, so the same member keeps its token.
Step 1.5 adds the claims database here, reusing the same member tokens.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from dotenv import load_dotenv

from customer_api.config import Settings
from customer_api.seed import seed_members
from tokenization import TokenVault, TokenVaultError

ROOT = Path(__file__).resolve().parents[1]


def main(argv: list[str] | None = None) -> int:
    load_dotenv(ROOT / ".env")
    settings = Settings.from_env()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seed-dir", type=Path, default=ROOT / "data/seed")
    ap.add_argument("--customer-db", type=Path, default=Path(settings.customer_db))
    args = ap.parse_args(argv)

    try:
        vault = TokenVault.from_env()
    except TokenVaultError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    with vault:
        members = json.loads((args.seed_dir / "members.json").read_text(encoding="utf-8"))
        n = seed_members(members, args.customer_db, vault)
    # Counts only: never print identifiers or tokens here.
    print(f"customer.db: {n} members -> {args.customer_db}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
