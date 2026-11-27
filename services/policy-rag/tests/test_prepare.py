"""End-to-end ingestion on the real policy PDFs in data/seed/policies."""

import json
from pathlib import Path

import pytest

from policy_rag.extract import _table_markdown
from policy_rag.prepare import run

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = ROOT / "data/seed/policies/manifest.json"


@pytest.fixture(scope="module")
def ingested(tmp_path_factory):
    out_dir = tmp_path_factory.mktemp("ingest")
    out, report = out_dir / "chunks.jsonl", out_dir / "report.json"
    code = run(MANIFEST, out, report, pii_mode="label", pii_action="redact")
    records = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    return code, {r["id"]: r for r in records}, json.loads(report.read_text(encoding="utf-8"))


def test_all_documents_pass_guards(ingested):
    code, _, report = ingested
    assert code == 0
    assert {d["doc_id"]: d["status"] for d in report["documents"]} == {
        "GOLD-PPO-EOC-2026": "ok",
        "SILVER-PPO-EOC-2026": "ok",
        "BRONZE-EPO-EOC-2026": "ok",
        "MP-RAD-001": "ok",
        "PRIOR-AUTH-LIST-2026": "ok",
    }
    assert all(not d["pii_summary"] for d in report["documents"])


@pytest.mark.parametrize(
    "chunk_id, must_contain",
    [
        ("BRONZE-EPO-EOC-2026::4.2::0", "does not cover services from out-of-network providers"),
        ("GOLD-PPO-EOC-2026::7.2::0", "within 90 days of the date of service"),
        ("SILVER-PPO-EOC-2026::7.3::0", "same billing provider NPI"),
        ("MP-RAD-001::4.1::0", "one study per 12 rolling months"),
        ("MP-RAD-001::5.1::0", "case-by-case basis"),
        ("PRIOR-AUTH-LIST-2026::2.1::0", "| MRI lumbar spine | 72148, 72149, 72158 |"),
        ("BRONZE-EPO-EOC-2026::3.1::0", "| Specialist office visit | 40% coinsurance after deductible | Not covered |"),
    ],
)
def test_sections_become_citable_chunks(ingested, chunk_id, must_contain):
    _, chunks, _ = ingested
    assert must_contain in chunks[chunk_id]["text"]


def test_chunk_metadata_and_auth_metadata(ingested):
    _, chunks, _ = ingested
    m = chunks["MP-RAD-001::2.2::0"]["metadata"]
    assert m["citation"] == "MP-RAD-001 §2.2"
    assert m["plan_ids"] == "BRONZE-EPO-2026,GOLD-PPO-2026,SILVER-PPO-2026"
    assert m["classification"] == "internal" and m["contains_phi"] is False
    assert m["tenant_id"] == "mock-healthcare-test-co"
    assert m["role_adjuster"] is True and m["plan_GOLD_PPO_2026"] is True
    assert m["effective_date"] == "2026-01-01"
    assert len(m["content_sha256"]) == 64


def test_every_scenario_citation_exists_as_a_chunk(ingested):
    """The eval answer key (Step 1.2) may only cite sections that retrieval can return."""
    _, chunks, _ = ingested
    citations = {c["metadata"]["citation"] for c in chunks.values()}
    scenarios = json.loads((ROOT / "data/seed/scenarios.json").read_text(encoding="utf-8"))
    missing = [(s["claim_id"], ref) for s in scenarios for ref in s["policy_refs"] if ref not in citations]
    assert missing == []


def test_tampered_source_is_quarantined(tmp_path):
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    for d in manifest["documents"]:
        d["file"] = str((MANIFEST.parent / d["file"]).resolve())
    manifest["documents"][0]["sha256"] = "0" * 64
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    code = run(path, tmp_path / "c.jsonl", tmp_path / "r.json", "label", "redact")
    report = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
    assert code == 1
    assert report["documents"][0]["reasons"] == ["sha256_mismatch"]


def test_table_rows_wrapped_in_cells_are_merged():
    rows = [
        ["Item", "In-Network"],
        ["Annual deductible", "$1,500"],
        ["(individual)", ""],
        ["Bronze EPO", "Exception must be"],
        ["2026", "approved in advance"],
        ["Hospital bed", "E0250–E0270"],
        ["Any DME item", "various"],  # lower case, but the cell above ends with a code
    ]
    assert _table_markdown(rows).splitlines()[2:] == [
        "| Annual deductible (individual) | $1,500 |",
        "| Bronze EPO 2026 | Exception must be approved in advance |",
        "| Hospital bed | E0250–E0270 |",
        "| Any DME item | various |",
    ]
