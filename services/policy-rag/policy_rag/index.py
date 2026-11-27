"""Index the guarded policy chunks into a local Chroma store, and search it.

    uv run python -m policy_rag.index

Only chunks that passed guarded ingestion (policy_rag.prepare) are indexed,
and each one is checked again first:

- its text still matches content_sha256 (nothing changed since ingestion)
- it has complete auth metadata (no access labels, no indexing)
- it comes from the current ingestion pipeline
- its document was not quarantined

The index is synced to the chunk file: new chunks are added, changed chunks
are replaced (text, embedding and metadata together), unchanged chunks are
left alone, and chunks no longer in the file are removed. Re-running is a
no-op. Chroma runs in-process with telemetry off; embeddings are computed
locally (all-MiniLM-L6-v2, ONNX).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Protocol

import chromadb
from chromadb.config import Settings

from .access import AccessContext, chroma_where
from .guard import RetrievedChunk, content_hash
from .prepare import PIPELINE_VERSION

DEFAULT_CHUNKS = "data/local/policy_chunks.jsonl"
DEFAULT_INGEST_REPORT = "data/local/policy_ingest_report.json"
DEFAULT_CHROMA = "data/local/chroma"
DEFAULT_INDEX_REPORT = "data/local/policy_index_report.json"
BATCH = 64

REQUIRED_METADATA = (
    "doc_id", "citation", "section", "content_sha256", "pipeline_version",
    "tenant_id", "allowed_roles", "classification", "classification_level", "plan_ids", "contains_phi",
)


class Embedder(Protocol):
    name: str

    def __call__(self, texts: list[str]) -> list[list[float]]: ...


class OnnxMiniLM:
    """all-MiniLM-L6-v2 via Chroma's ONNX runtime: local, no PyTorch.

    The model (~80 MB) is downloaded once to ~/.cache/chroma and checked
    against a pinned SHA-256 by Chroma; after that everything runs offline.
    """

    name = "all-MiniLM-L6-v2/onnx"

    def __init__(self) -> None:
        from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2

        self._fn = ONNXMiniLM_L6_V2()

    def __call__(self, texts: list[str]) -> list[list[float]]:
        return [list(map(float, v)) for v in self._fn(texts)]


def open_client(path: str | Path) -> chromadb.ClientAPI:
    """Local, in-process Chroma. Telemetry off: nothing leaves the machine."""
    Path(path).mkdir(parents=True, exist_ok=True)
    return chromadb.PersistentClient(
        path=str(path), settings=Settings(anonymized_telemetry=False, allow_reset=False)
    )


def collection_name(tenant_id: str) -> str:
    return f"policies__{tenant_id}"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _clean_metadata(meta: dict) -> dict:
    """Chroma takes str/int/float/bool only, and no nulls."""
    out = {}
    for k, v in meta.items():
        if v is None:
            continue
        if not isinstance(v, (str, int, float, bool)):
            raise ValueError(f"metadata {k!r} has unsupported type {type(v).__name__}")
        out[k] = v
    return out


def validate(record: dict, quarantined: set[str]) -> str | None:
    """Return a skip reason, or None if the chunk may be indexed."""
    meta = record.get("metadata") or {}
    if not record.get("id") or not record.get("text") or not record.get("embed_text"):
        return "incomplete_record"
    missing = [k for k in REQUIRED_METADATA if meta.get(k) in (None, "")]
    if missing:
        return "missing_auth_metadata"
    if meta["pipeline_version"] != PIPELINE_VERSION:
        return "pipeline_version_mismatch"
    if meta["doc_id"] in quarantined:
        return "document_quarantined"
    if content_hash(record["text"]) != meta["content_sha256"]:
        return "integrity_check_failed"
    return None


@dataclass
class IndexReport:
    embedding_model: str
    pipeline_version: str = PIPELINE_VERSION
    built_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    added: int = 0
    replaced: int = 0
    unchanged: int = 0
    removed: int = 0
    skipped: list[dict] = field(default_factory=list)   # [{"id", "reason"}], no text
    rebuilt: list[str] = field(default_factory=list)    # collections rebuilt (model changed)
    collections: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return self.__dict__.copy()


def build_index(
    records: Iterable[dict],
    quarantined: set[str],
    client: chromadb.ClientAPI,
    embedder: Embedder,
) -> IndexReport:
    report = IndexReport(embedding_model=embedder.name)
    by_tenant: dict[str, dict[str, dict]] = {}
    for r in records:
        reason = validate(r, quarantined)
        if reason:
            report.skipped.append({"id": r.get("id", "?"), "reason": reason})
            continue
        meta = _clean_metadata({**r["metadata"], "embed_sha256": _sha(r["embed_text"]), "embedding_model": embedder.name})
        by_tenant.setdefault(meta["tenant_id"], {})[r["id"]] = {**r, "metadata": meta}

    # Tenants that no longer have any valid chunks are emptied too.
    existing_names = {c.name for c in client.list_collections()}
    for name in sorted(existing_names):
        tenant = name.removeprefix("policies__")
        if name.startswith("policies__") and tenant not in by_tenant:
            by_tenant[tenant] = {}

    for tenant, wanted in by_tenant.items():
        name = collection_name(tenant)
        col = client.get_or_create_collection(
            name,
            embedding_function=None,
            configuration={"hnsw": {"space": "cosine"}},
            metadata={"embedding_model": embedder.name, "pipeline_version": PIPELINE_VERSION},
        )
        if (col.metadata or {}).get("embedding_model") != embedder.name:
            # Never mix vectors from two models in one collection.
            client.delete_collection(name)
            col = client.create_collection(
                name, embedding_function=None, configuration={"hnsw": {"space": "cosine"}},
                metadata={"embedding_model": embedder.name, "pipeline_version": PIPELINE_VERSION},
            )
            report.rebuilt.append(name)

        current = col.get(include=["metadatas", "documents"])
        have = {i: (m, d) for i, m, d in zip(current["ids"], current["metadatas"], current["documents"])}

        stale = [i for i in have if i not in wanted]
        changed = [i for i, r in wanted.items() if i in have and (have[i][0] != r["metadata"] or have[i][1] != r["text"])]
        new = [i for i in wanted if i not in have]
        report.unchanged += len(wanted) - len(changed) - len(new)

        # Replace, don't update: Chroma's update merges metadata, which could keep an old access flag.
        to_delete = stale + changed
        for start in range(0, len(to_delete), BATCH):
            col.delete(ids=to_delete[start : start + BATCH])
        to_add = changed + new
        for start in range(0, len(to_add), BATCH):
            ids = to_add[start : start + BATCH]
            col.add(
                ids=ids,
                embeddings=embedder([wanted[i]["embed_text"] for i in ids]),
                documents=[wanted[i]["text"] for i in ids],
                metadatas=[wanted[i]["metadata"] for i in ids],
            )
        report.removed += len(stale)
        report.replaced += len(changed)
        report.added += len(new)
        report.collections[name] = col.count()
    return report


class PolicyIndex:
    """Vector search with the access pre-filter. Results still go through RetrievalGuard (Step 1.7)."""

    def __init__(self, client: chromadb.ClientAPI, embedder: Embedder) -> None:
        self._client = client
        self._embedder = embedder

    def search(self, query: str, ctx: AccessContext, k: int = 5, fetch_k: int | None = None) -> list[RetrievedChunk]:
        if ctx.clearance() < 0:
            return []  # no role with any clearance: nothing to search
        try:
            col = self._client.get_collection(collection_name(ctx.tenant_id), embedding_function=None)
        except Exception:
            return []  # unknown tenant: fail closed, reveal nothing
        if (col.metadata or {}).get("embedding_model") != self._embedder.name:
            raise RuntimeError("index was built with a different embedding model; re-run policy_rag.index")
        # Fetch extra: the guard may still drop results (e.g. not in effect on the service date).
        n = min(fetch_k or k * 3, max(col.count(), 1))
        res = col.query(
            query_embeddings=self._embedder([query]),
            n_results=n,
            where=chroma_where(ctx),
            include=["documents", "metadatas", "distances"],
        )
        return [
            RetrievedChunk(id=i, text=d, metadata=m, score=round(1.0 - dist, 4))
            for i, d, m, dist in zip(res["ids"][0], res["documents"][0], res["metadatas"][0], res["distances"][0])
        ]

    def get(self, chunk_id: str, ctx: AccessContext) -> RetrievedChunk | None:
        """One chunk by ID (to show or verify a citation), with the same pre-filter as search."""
        if ctx.clearance() < 0:
            return None
        try:
            col = self._client.get_collection(collection_name(ctx.tenant_id), embedding_function=None)
        except Exception:
            return None
        res = col.get(ids=[chunk_id], where=chroma_where(ctx), include=["documents", "metadatas"])
        if not res["ids"]:
            return None
        return RetrievedChunk(id=res["ids"][0], text=res["documents"][0], metadata=res["metadatas"][0])

    def stats(self, tenant_id: str) -> dict:
        try:
            col = self._client.get_collection(collection_name(tenant_id), embedding_function=None)
        except Exception:
            return {"chunks": 0, "embedding_model": None}
        return {"chunks": col.count(), "embedding_model": (col.metadata or {}).get("embedding_model")}


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def load_inputs(chunks: Path, ingest_report: Path) -> tuple[list[dict], set[str]]:
    if not chunks.exists() or not ingest_report.exists():
        raise FileNotFoundError(f"{chunks} or {ingest_report} not found. Run: uv run python -m policy_rag.prepare")
    report = json.loads(ingest_report.read_text(encoding="utf-8"))
    quarantined = {d["doc_id"] for d in report.get("documents", []) if d.get("status") != "ok"}
    records = [json.loads(line) for line in chunks.read_text(encoding="utf-8").splitlines() if line.strip()]
    return records, quarantined


def run(chunks: Path, ingest_report: Path, chroma_path: Path, out: Path,
        embedder_factory: Callable[[], Embedder] = OnnxMiniLM) -> int:
    records, quarantined = load_inputs(chunks, ingest_report)
    report = build_index(records, quarantined, open_client(chroma_path), embedder_factory())
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
    total = sum(report.collections.values())
    print(
        f"indexed {total} chunks ({report.added} added, {report.replaced} replaced, "
        f"{report.unchanged} unchanged, {report.removed} removed, {len(report.skipped)} skipped) "
        f"with {report.embedding_model} -> {chroma_path}"
    )
    for s in report.skipped:
        print(f"  skipped {s['id']}: {s['reason']}")
    return 1 if report.skipped else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Index guarded policy chunks into local Chroma")
    ap.add_argument("--chunks", type=Path, default=Path(DEFAULT_CHUNKS))
    ap.add_argument("--ingest-report", type=Path, default=Path(DEFAULT_INGEST_REPORT))
    ap.add_argument("--chroma", type=Path, default=Path(DEFAULT_CHROMA))
    ap.add_argument("--report", type=Path, default=Path(DEFAULT_INDEX_REPORT))
    args = ap.parse_args(argv)
    try:
        return run(args.chunks, args.ingest_report, args.chroma, args.report)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
