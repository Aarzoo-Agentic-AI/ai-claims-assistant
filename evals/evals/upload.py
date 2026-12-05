"""Uploads the answer key and a saved experiment to LangSmith.

- The dataset `ai-claims-assistant-scenarios` is created if missing, and kept in step with the answer
  key: examples are added or updated by claim ID (never deleted).
- `evaluate()` scores the **saved** results: its target returns a claim's saved result, so nothing is
  reviewed again and no LLM tokens are spent. The experiment is named after the saved experiment.
- The key: $LANGSMITH_EVAL_API_KEY (one that can create datasets and experiments), else
  $LANGSMITH_API_KEY. Keep the tracing key write-only and use a separate key here.
- Everything goes through the same redacting client as the traces (orchestrator.tracing).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from . import evaluators as ev
from .dataset import DATASET_DESCRIPTION, DATASET_NAME, examples

KEY_VARS = ("LANGSMITH_EVAL_API_KEY", "LANGSMITH_API_KEY")


class UploadError(Exception):
    pass


def api_key() -> str:
    for v in KEY_VARS:
        if os.environ.get(v):
            return os.environ[v]
    raise UploadError("No LangSmith key: set LANGSMITH_EVAL_API_KEY in .env (a key that can create datasets).")


def target_output(record: dict) -> dict:
    """What the experiment shows as the run's output: the saved result, without bookkeeping fields."""
    return {k: v for k, v in record.items() if k not in ("experiment", "ran_at")}


def sync_dataset(client: Any, scenarios: list[dict]) -> tuple[Any, int, int]:
    """(dataset, examples added, examples updated)."""
    if client.has_dataset(dataset_name=DATASET_NAME):
        ds = client.read_dataset(dataset_name=DATASET_NAME)
    else:
        ds = client.create_dataset(DATASET_NAME, description=DATASET_DESCRIPTION)
    have = {e.inputs.get("claim_id"): e for e in client.list_examples(dataset_id=ds.id)}
    new, updated = [], 0
    for ex in examples(scenarios):
        cur = have.get(ex["inputs"]["claim_id"])
        if cur is None:
            new.append(ex)
        elif dict(cur.outputs or {}) != ex["outputs"] or dict(cur.metadata or {}).get("scenario") != ex["metadata"]["scenario"]:
            client.update_example(cur.id, outputs=ex["outputs"], metadata=ex["metadata"])
            updated += 1
    if new:
        client.create_examples(dataset_id=ds.id, examples=new)
    return ds, len(new), updated


def upload(records: dict[str, dict], scenarios: list[dict], experiment: str, *, client: Any = None,
           evaluate_fn: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Sync the dataset, then score the saved records as a LangSmith experiment. Returns a summary."""
    from langsmith import utils as ls_utils

    if not records:
        raise UploadError(f"Nothing saved for experiment {experiment!r}: run it first.")
    if client is None:
        from orchestrator.tracing import redacting_client

        client = redacting_client(api_key=api_key())
    if evaluate_fn is None:
        from langsmith import evaluate as evaluate_fn
    try:
        ds, added, updated = sync_dataset(client, scenarios)
        data = [e for e in client.list_examples(dataset_id=ds.id) if e.inputs.get("claim_id") in records]

        def target(inputs: dict) -> dict:
            return target_output(records[inputs["claim_id"]])

        first = next(iter(records.values()))
        results = evaluate_fn(
            target,
            data=data,
            evaluators=ev.PER_EXAMPLE,
            summary_evaluators=ev.SUMMARY,
            experiment_prefix=experiment,
            description="Saved runs of the claims agent, scored against the answer key (Step 3.6).",
            metadata={"saved_experiment": experiment, "llm_provider": first.get("llm_provider"),
                      "model": first.get("model"), "prompt_version": first.get("prompt_version"),
                      "prompt_sha256": first.get("prompt_sha256"), "claims": len(data)},
            max_concurrency=0,
            client=client,
        )
        client.flush()
    except ls_utils.LangSmithError as exc:
        text = str(exc)
        if isinstance(exc, ls_utils.LangSmithAuthError) or "403" in text or "401" in text:
            raise UploadError(f"LangSmith refused the key ({type(exc).__name__}). It may be write-only (tracing): "
                              "set LANGSMITH_EVAL_API_KEY to a key that can create datasets.") from None
        raise UploadError(f"LangSmith error ({type(exc).__name__}): {text[:200]}") from None
    return {"dataset": DATASET_NAME, "added": added, "updated": updated, "examples": len(data),
            "experiment": getattr(results, "experiment_name", experiment)}
