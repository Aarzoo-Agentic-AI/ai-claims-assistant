"""Evals for the claims agent (Step 3.6). See evals/README.md.

    uv run python evals/run_evals.py run --scripted           # dry run: no LLM, no tokens (approve-all baseline)
    uv run python evals/run_evals.py run                      # smoke set (6 claims) with the LLM in .env
    uv run python evals/run_evals.py run --all                # all 32 claims; run again to continue after a limit
    uv run python evals/run_evals.py run --claims CLM-2026-1012 CLM-2026-1029
    uv run python evals/run_evals.py report                   # score saved runs -> docs/results.md (no LLM)
    uv run python evals/run_evals.py upload --experiment NAME # dataset + experiment in LangSmith (no LLM)

`run` reviews each claim on a fresh, temporary copy of the seed data (nothing in data/local changes)
and saves each result to evals/runs/<experiment>.jsonl as soon as it is done. Claims already saved are
skipped (except provider errors), so a run stopped by a rate or daily limit continues where it stopped.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "docs/results.md"


def _line(r: dict) -> str:
    u = r.get("usage") or {}
    flags = f"  flags {','.join(r['risk_flags'])}" if r.get("risk_flags") else ""
    return (f"  {r['claim_id']}  {r['recommendation']:<13} {r['run_status']:<18} "
            f"{u.get('input_tokens', 0) + u.get('output_tokens', 0):>7,} tokens  {r['duration_s']:>6}s{flags}")


def cmd_run(args) -> int:
    from orchestrator.llm import LLMConfigError, LLMSettings, get_llm
    from orchestrator.agent.prompts import get_prompt
    from orchestrator.tracing import configure_tracing, flush

    from evals import dataset, runner, scripted
    from evals.report import score_experiment
    from evals.sandbox import Sandbox, SandboxError

    scenarios = dataset.load_scenarios()
    chosen = dataset.select(scenarios, args.claims or (None if args.all else dataset.SMOKE))
    if args.scripted:
        def make_llm(guard):
            return scripted.ApproveAll(callbacks=[guard]), scripted.PROVIDER, scripted.MODEL
        provider, model = scripted.PROVIDER, scripted.MODEL
    else:
        try:
            s = LLMSettings.from_env()
            provider, model = s.provider, s.resolved_model()
            get_llm(s)  # fails now, not mid-run, if the key is missing
        except LLMConfigError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

        def make_llm(guard):
            return get_llm(s, guard=guard), provider, model
    experiment = args.experiment or runner.experiment_name(provider, model, get_prompt().version)
    store = runner.RunStore(experiment)
    tracing = configure_tracing()
    print(f"experiment {experiment}: {len(chosen)} claims, model {provider}/{model}, "
          f"tracing {'on (redacted)' if tracing.active else 'off'}")
    print(f"saving to {store.path.relative_to(ROOT)}")
    try:
        with Sandbox() as sb:
            summary = runner.run(chosen, store, make_llm, sb, rerun=args.rerun, max_errors=args.max_errors,
                                 on_result=lambda r: print(_line(r), flush=True))
    except SandboxError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        flush()
    if summary.skipped:
        print(f"skipped {len(summary.skipped)} already saved (use --rerun to review them again)")
    if summary.stopped:
        print(f"stopped: {summary.stopped}")
    scored = score_experiment(experiment, store.load(), dataset.select(scenarios, [s["claim_id"] for s in chosen]))
    m = scored.metrics
    print(f"\n{experiment} on these {m['claims']} claims: decision accuracy {_pct(m['decision_accuracy'])}, "
          f"unsafe approvals {m['unsafe_approvals']}, escalation recall {_pct(m['escalation_recall'])}, "
          f"citation valid {_pct(m['citation_valid'])}, PHI leaks {m['phi_leaks']}")
    print("Write docs/results.md with: uv run python evals/run_evals.py report")
    return 1 if summary.stopped else 0


def _pct(v) -> str:
    return "n/a" if v is None else f"{v * 100:.0f}%"


def cmd_report(args) -> int:
    from evals import dataset, report, runner

    names = args.experiment or runner.RunStore.experiments()
    if not names:
        print("No saved runs in evals/runs/. Run: uv run python evals/run_evals.py run --scripted", file=sys.stderr)
        return 2
    scenarios = dataset.load_scenarios()
    scored = []
    for n in names:
        records = runner.RunStore(n).load()
        if not records:
            print(f"error: no saved runs for {n!r}", file=sys.stderr)
            return 2
        scored.append(report.score_experiment(n, records, scenarios))
        print(f"{n}: {len(records)} of {len(scenarios)} claims")
    out = report.write(Path(args.out), scored)
    print(f"wrote {out}")
    return 0


def cmd_upload(args) -> int:
    from evals import dataset, runner
    from evals.upload import UploadError, upload

    try:
        res = upload(runner.RunStore(args.experiment).load(), dataset.load_scenarios(), args.experiment)
    except UploadError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"dataset {res['dataset']}: {res['added']} added, {res['updated']} updated")
    print(f"experiment {res['experiment']}: {res['examples']} claims scored. Open it in LangSmith under Datasets.")
    return 0


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(ROOT / ".env")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="review claims and save the results")
    which = r.add_mutually_exclusive_group()
    which.add_argument("--claims", nargs="+", metavar="CLAIM_ID")
    which.add_argument("--all", action="store_true", help="all 32 claims (default: the 6-claim smoke set)")
    r.add_argument("--scripted", action="store_true", help="no LLM: the approve-all baseline (dry run)")
    r.add_argument("--experiment", help="name (default: provider-model-prompt version)")
    r.add_argument("--rerun", action="store_true", help="review claims again even if saved")
    r.add_argument("--max-errors", type=int, default=2, help="stop after this many provider errors in a row (0: never)")
    r.set_defaults(fn=cmd_run)
    rep = sub.add_parser("report", help="score saved runs and write docs/results.md")
    rep.add_argument("--experiment", nargs="+", help="which (default: every saved experiment)")
    rep.add_argument("--out", default=str(RESULTS))
    rep.set_defaults(fn=cmd_report)
    up = sub.add_parser("upload", help="upload the dataset and a saved experiment to LangSmith")
    up.add_argument("--experiment", required=True)
    up.set_defaults(fn=cmd_upload)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
