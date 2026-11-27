"""Load the seed data into the local SQLite databases for the mock APIs.

    uv run python scripts/seed_db.py

Needs TOKEN_VAULT_KEY in .env: every member identifier is stored as a vault
token, and the plain values live only (encrypted) in the token vault.
Safe to re-run; tokens are deterministic, so the same member keeps the same
MBR- token in customer.db and claims.db, and the two services join on it.

    customer.db  members (customer-api, Step 1.4)
    claims.db    claims, providers, prior authorizations (claims-api, Step 1.5)

The answer key (scenarios.json) is never loaded.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from dotenv import load_dotenv

from claims_api.config import Settings as ClaimsSettings
from claims_api.seed import seed_claims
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
    ap.add_argument("--claims-db", type=Path, default=Path(ClaimsSettings.from_env().claims_db))
    args = ap.parse_args(argv)

    try:
        vault = TokenVault.from_env()
    except TokenVaultError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    load = lambda name: json.loads((args.seed_dir / name).read_text(encoding="utf-8"))  # noqa: E731
    with vault:
        members = load("members.json")
        n = seed_members(members, args.customer_db, vault)
        counts = seed_claims(load("claims.json"), load("providers.json"), load("prior_auths.json"), members, args.claims_db, vault)
    # Counts only: never print identifiers or tokens here.
    print(f"customer.db: {n} members -> {args.customer_db}")
    print(f"claims.db:   " + ", ".join(f"{v} {k}" for k, v in counts.items()) + f" -> {args.claims_db}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
