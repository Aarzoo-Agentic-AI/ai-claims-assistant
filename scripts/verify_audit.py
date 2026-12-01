"""Verify the audit log's hash chain, or show one claim's audit timeline (Step 2.7).

    uv run python scripts/verify_audit.py                          # verify; exit 1 if broken
    uv run python scripts/verify_audit.py --claim CLM-2026-1012    # the claim's timeline, then verify
    uv run python scripts/verify_audit.py --expect-head 42:ab12…   # also compare with a head kept elsewhere

Reads $AUDIT_DB (default data/local/audit.db) with $AUDIT_KEY from .env.
The chain alone can't show rows cut off the end: keep the printed head
(seq:hash) somewhere else and pass it back with --expect-head.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(ROOT / ".env")
    from guardrails import AuditError, AuditLog
    from guardrails.audit import DEFAULT_AUDIT_DB

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--claim", help="print this claim's audit rows first")
    ap.add_argument("--expect-head", metavar="SEQ:HASH", help="the head recorded earlier; a shorter or different head fails")
    args = ap.parse_args(argv)

    path = Path(os.environ.get("AUDIT_DB") or ROOT / DEFAULT_AUDIT_DB)
    if not path.is_absolute():
        path = ROOT / path
    try:
        log = AuditLog(path, service="verify")
        if args.claim:
            for e in log.entries(claim_id=args.claim):
                extra = {k: e[k] for k in ("outcome", "decision", "recommendation", "tools_called") if e.get(k) is not None}
                print(f"{e['seq']:>6}  {e['ts'][:19]}  {e['service']:<13} {e['event']:<20} "
                      f"{e['actor'] or '-'} [{','.join(e['roles'])}]  {extra}")
        r = log.verify_chain()
    except AuditError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(f"audit log: {path}")
    print(f"rows: {r.rows}   head: {r.head_seq}:{r.head_hash}")
    if not r.ok:
        print(f"BROKEN at row {r.first_bad_seq}: {r.problem}")
        return 1
    if args.expect_head:
        seq, _, h = args.expect_head.partition(":")
        if not seq.isdigit() or int(seq) > r.head_seq:
            print(f"BROKEN: the log ends at row {r.head_seq}, before the recorded head {args.expect_head} (rows removed)")
            return 1
        stored = next((x["hash"] for x in log.rows() if x["seq"] == int(seq)), None)
        if stored != h:
            print(f"BROKEN: row {seq} does not have the recorded hash")
            return 1
    print("chain OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
