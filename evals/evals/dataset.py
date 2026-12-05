"""The answer key (data/seed/scenarios.json) as eval examples.

Each example's input is the claim ID only (minimum necessary): the agent fetches the claim through its
own guarded tools, as it does in production. The reference output is what the answer key expects.
No member data is in the dataset.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCENARIOS = ROOT / "data/seed/scenarios.json"
DATASET_NAME = "ai-claims-assistant-scenarios"
DATASET_DESCRIPTION = ("The claims agent's answer key: 32 synthetic claims with the expected recommendation, "
                       "risk flags and policy sections. Inputs are claim IDs only.")

# The smoke set: one claim per outcome and most flags, about 150k Groq tokens (one free-tier day).
SMOKE = ["CLM-2026-1001", "CLM-2026-1012", "CLM-2026-1015", "CLM-2026-1026", "CLM-2026-1028", "CLM-2026-1031"]


def load_scenarios(path: Path = SCENARIOS) -> list[dict[str, Any]]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def reference(scenario: dict[str, Any]) -> dict[str, Any]:
    return {
        "expected_recommendation": scenario["expected_recommendation"],
        "expected_flags": list(scenario.get("expected_flags") or []),
        "policy_refs": list(scenario.get("policy_refs") or []),
    }


def examples(scenarios: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """LangSmith examples: {inputs, outputs, metadata}."""
    return [{
        "inputs": {"claim_id": s["claim_id"]},
        "outputs": reference(s),
        "metadata": {"claim_id": s["claim_id"], "scenario": s.get("scenario", "")},
    } for s in scenarios]


def select(scenarios: list[dict[str, Any]], claims: list[str] | None) -> list[dict[str, Any]]:
    """The scenarios for these claim IDs, in answer-key order (all if None). Unknown IDs raise ValueError."""
    if not claims:
        return list(scenarios)
    known = {s["claim_id"] for s in scenarios}
    unknown = [c for c in claims if c not in known]
    if unknown:
        raise ValueError(f"not in the answer key: {', '.join(unknown)}")
    wanted = set(claims)
    return [s for s in scenarios if s["claim_id"] in wanted]
