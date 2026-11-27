"""Guarded ingestion: policy PDFs -> chunks with metadata and auth metadata.

Order (each document):
    1. Source integrity   sha256 matches the manifest; header matches manifest
    2. Extract            PDF -> lines with heading structure
    3. GUARD (document)   prompt-injection scan; flagged -> quarantined
    4. Sections           structure only (no chunking yet)
    5. GUARD (sections)   PII/PHI detected and tokenized/redacted
    6. Chunk              section-aware split
    7. Metadata           citation fields, hashes, lineage
    8. Auth metadata      tenant, roles, classification, plans, PHI flag
    9. GUARD (chunks)     final re-scan; any problem -> document quarantined
   10. Write              chunks JSONL + report (counts only, no values)

Step 1.6 embeds the JSONL into ChromaDB; retrieval applies RetrievalGuard.

Usage:
    uv run python -m policy_rag.prepare
    uv run python -m policy_rag.prepare --pii-mode label --out data/local/policy_chunks.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from sanitization import EntityType, RedactionMode, Sanitizer

from .access import build_auth_metadata
from .chunking import build_sections, chunk_sections, with_text
from .extract import extract_pdf, parse_plan_ids, sha256_file
from .guard import DocumentGuardResult, IngestGuard, content_hash

PIPELINE_VERSION = "policy-ingest/1.0"
ROOT = Path(__file__).resolve().parents[3]


def _lazy_vault_tokenizer() -> Callable[[str, EntityType], str]:
    """Open the vault only if PII is actually found (policy docs normally have none)."""
    state: dict = {}

    def tokenize(value: str, entity_type: EntityType) -> str:
        if "vault" not in state:
            from tokenization import TokenKind, TokenVault

            state["vault"] = TokenVault.from_env()
            state["kind"] = TokenKind
        return state["vault"].tokenize(value, state["kind"].from_entity(entity_type))

    return tokenize


def make_sanitizer(pii_mode: str) -> Sanitizer:
    if pii_mode == "token":
        return Sanitizer(mode=RedactionMode.TOKEN, tokenizer=_lazy_vault_tokenizer())
    return Sanitizer(mode=RedactionMode.LABEL)


def prepare_document(entry: dict, policies_dir: Path, tenant_id: str, guard: IngestGuard) -> tuple[list[dict], DocumentGuardResult]:
    doc_id = entry["doc_id"]
    path = policies_dir / entry["file"]
    result = DocumentGuardResult(doc_id)

    # 1. Source integrity
    if not path.exists():
        result.quarantine("file_missing")
        return [], result
    if entry.get("sha256") and sha256_file(path) != entry["sha256"]:
        result.quarantine("sha256_mismatch")
        return [], result

    # 2. Extract
    doc = extract_pdf(path)
    if doc.header.get("Document ID") != doc_id:
        result.quarantine("doc_id_mismatch")
    if sorted(parse_plan_ids(doc.header)) != sorted(entry.get("plan_ids", [])):
        result.quarantine("plan_ids_mismatch")
    if result.status != "ok":
        return [], result

    # 3. Guard: whole document
    doc_check = guard.check_document(doc_id, doc.full_text())
    if doc_check.status != "ok":
        return [], doc_check
    result = doc_check

    # 4-5. Sections, then guard each section (before chunking)
    sections = [with_text(s, guard.clean_section(s.text, result)) for s in build_sections(doc.lines)]
    title = guard.clean_section(doc.title, result)
    if result.status != "ok":
        return [], result

    # 6. Chunk
    chunks = chunk_sections(sections)
    contains_phi = bool(result.pii_summary)
    auth = build_auth_metadata(entry, tenant_id, contains_phi=contains_phi)
    ingested_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    records: list[dict] = []
    for i, chunk in enumerate(chunks):
        s = chunk.section
        section_path = f"{s.parent_number}. {s.parent_title} > {s.number} {s.title}" if s.number != s.parent_number else f"{s.number}. {s.title}"
        embed_text = f"{title} ({doc_id}) | {section_path}\n{chunk.text}"

        # 9. Guard: final chunk check
        problems = guard.verify_chunk(embed_text)
        if problems:
            for p in problems:
                result.quarantine(p)
            return [], result

        # 7. Metadata  + 8. Auth metadata
        metadata = {
            "doc_id": doc_id,
            "doc_type": entry.get("doc_type") or doc.header.get("Document type", ""),
            "doc_title": title,
            "version": doc.header.get("Version", ""),
            "effective_date": doc.header.get("Effective date", ""),
            "end_date": doc.header.get("End date", ""),
            "section": s.number,
            "section_title": s.title,
            "parent_section": s.parent_number,
            "parent_title": s.parent_title,
            "citation": f"{doc_id} §{s.number}",
            "page_start": s.page_start,
            "page_end": s.page_end,
            "chunk_index": chunk.index,
            "char_count": len(chunk.text),
            "content_sha256": content_hash(chunk.text),
            "source_file": doc.source_file,
            "source_sha256": doc.source_sha256,
            "pipeline_version": PIPELINE_VERSION,
            "ingested_at": ingested_at,
            "pii_redacted_count": sum(result.pii_summary.values()),
            **auth,
        }
        chunk_id = f"{doc_id}::{s.number}::{chunk.index}"
        records.append({"id": chunk_id, "text": chunk.text, "embed_text": embed_text, "metadata": metadata})
        assert i == len(records) - 1

    return records, result


def run(manifest_path: Path, out_path: Path, report_path: Path, pii_mode: str, pii_action: str) -> int:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tenant_id = manifest["tenant_id"]
    guard = IngestGuard(make_sanitizer(pii_mode), pii_action=pii_action)

    all_records: list[dict] = []
    report = {"pipeline_version": PIPELINE_VERSION, "pii_mode": pii_mode, "pii_action": pii_action, "documents": []}
    for entry in manifest["documents"]:
        records, result = prepare_document(entry, manifest_path.parent, tenant_id, guard)
        all_records.extend(records)
        report["documents"].append(
            {
                "doc_id": result.doc_id,
                "status": result.status,
                "chunks": len(records),
                "reasons": result.reasons,
                "injection_rules": result.injection_rules,
                "pii_summary": result.pii_summary,
            }
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        for r in all_records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    report["total_chunks"] = len(all_records)
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    for d in report["documents"]:
        extra = f" reasons={d['reasons']}" if d["reasons"] else ""
        pii = f" pii={d['pii_summary']}" if d["pii_summary"] else ""
        print(f"{d['status']:<12} {d['doc_id']:<22} chunks={d['chunks']}{pii}{extra}")
    print(f"wrote {len(all_records)} chunks -> {out_path}")
    print(f"report -> {report_path}")
    return 1 if any(d["status"] != "ok" for d in report["documents"]) else 0


def main(argv: list[str] | None = None) -> int:
    try:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env", override=False)
    except ImportError:
        pass

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--manifest", type=Path, default=ROOT / "data/seed/policies/manifest.json")
    parser.add_argument("--out", type=Path, default=ROOT / "data/local/policy_chunks.jsonl")
    parser.add_argument("--report", type=Path, default=ROOT / "data/local/policy_ingest_report.json")
    parser.add_argument("--pii-mode", choices=["token", "label"], default="token",
                        help="token: replace PII with vault tokens (needs TOKEN_VAULT_KEY if PII is found); label: [SSN]")
    parser.add_argument("--pii-action", choices=["redact", "quarantine"], default="redact",
                        help="redact: keep the document with PII replaced; quarantine: reject documents with PII")
    args = parser.parse_args(argv)
    return run(args.manifest, args.out, args.report, args.pii_mode, args.pii_action)


if __name__ == "__main__":
    sys.exit(main())
