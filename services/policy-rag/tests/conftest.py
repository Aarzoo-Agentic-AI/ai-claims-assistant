import json
from pathlib import Path

import pytest

from policy_rag.prepare import run

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = ROOT / "data/seed/policies/manifest.json"


@pytest.fixture(scope="session")
def ingested(tmp_path_factory):
    """Guarded ingestion of the real policy PDFs, once per test session.

    Returns (exit code, {chunk_id: record}, ingest report).
    """
    out_dir = tmp_path_factory.mktemp("ingest")
    out, report = out_dir / "chunks.jsonl", out_dir / "report.json"
    code = run(MANIFEST, out, report, pii_mode="label", pii_action="redact")
    records = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    return code, {r["id"]: r for r in records}, json.loads(report.read_text(encoding="utf-8"))
