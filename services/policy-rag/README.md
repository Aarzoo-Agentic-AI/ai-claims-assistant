# policy-rag

Guarded ingestion of policy PDFs into citable chunks, and guarded retrieval for the agent's `searchPolicy` tool. FastAPI on port 8003.

## Ingestion pipeline (guardrails first)

```
manifest.json + PDFs
   │
   ├─ 1. Source integrity   sha256 == manifest; PDF header (Document ID, Plan IDs) == manifest
   ├─ 2. Extract            PyMuPDF: headings by font, tables → Markdown, headers/footers dropped
   ├─ 3. GUARD document     prompt-injection scan of the whole text → flagged = QUARANTINED
   ├─ 4. Sections           structure only (one per numbered section)
   ├─ 5. GUARD sections     PII/PHI detected → tokenized (vault) or labelled; or quarantine
   ├─ 6. Chunk              one chunk per section; long sections split on paragraphs
   ├─ 7. Metadata           citation, pages, version, dates, content hash, lineage
   ├─ 8. Auth metadata      tenant, allowed roles, classification, plans, contains_phi
   ├─ 9. GUARD chunks       final re-scan: any PII or injection left → QUARANTINED
   └─ 10. Write             data/local/policy_chunks.jsonl + policy_ingest_report.json
```

A quarantined document produces **no chunks**. The report lists reasons and counts only, never the detected values.

```powershell
uv run python -m policy_rag.prepare                        # token mode (default)
uv run python -m policy_rag.prepare --pii-mode label       # [SSN] labels, no vault needed
uv run python -m policy_rag.prepare --pii-action quarantine  # reject any document with PII
```

Token mode only opens the token vault if PII is actually found. The current policy documents contain none, so `TOKEN_VAULT_KEY` isn't needed yet.

### Chunk record

```json
{
  "id": "BRONZE-EPO-EOC-2026::4.2::0",
  "text": "Bronze EPO 2026 does not cover services from out-of-network providers. ...",
  "embed_text": "Bronze EPO 2026 — Evidence of Coverage (Excerpt) (BRONZE-EPO-EOC-2026) | 4. Network Rules > 4.2 Out-of-Network Providers\n...",
  "metadata": {
    "doc_id": "BRONZE-EPO-EOC-2026", "doc_type": "EOC", "version": "1.0",
    "effective_date": "2026-01-01", "end_date": "2026-12-31",
    "section": "4.2", "section_title": "Out-of-Network Providers", "citation": "BRONZE-EPO-EOC-2026 §4.2",
    "page_start": 4, "page_end": 4, "content_sha256": "f4f7...", "source_sha256": "234f...",
    "pipeline_version": "policy-ingest/1.0", "pii_redacted_count": 0,

    "tenant_id": "mock-healthcare-test-co", "classification": "public", "classification_level": 0,
    "allowed_roles": "adjuster,auditor,clinical_reviewer,senior_adjuster",
    "plan_ids": "BRONZE-EPO-2026", "contains_phi": false,
    "role_adjuster": true, "plan_BRONZE_EPO_2026": true
  }
}
```

The first group of fields supports citations and lineage; the second is the **auth metadata**. The `role_*` and `plan_*` booleans exist because ChromaDB filters can't test list membership.

If a document contained PHI, its chunks would be raised to `restricted` with `contains_phi: true`. Then only roles cleared for PHI, with a PHI purpose of use, could retrieve them.

## Indexing into Chroma (Step 1.6)

```powershell
uv run python -m policy_rag.index    # data/local/policy_chunks.jsonl -> data/local/chroma
```

```
indexed 136 chunks (136 added, 0 replaced, 0 unchanged, 0 removed, 0 skipped) with all-MiniLM-L6-v2/onnx
```

- **Guarded again before indexing.** A chunk is skipped (reported, never indexed) if:
  - its text no longer matches `content_sha256` (`integrity_check_failed`)
  - auth metadata is missing (`missing_auth_metadata`)
  - it comes from another pipeline version (`pipeline_version_mismatch`)
  - its document was quarantined (`document_quarantined`)
- **What's stored:** the embedding is computed from `embed_text`, but the stored document is the plain `text`, so the retrieval guard's hash check holds. All metadata is stored, including auth metadata, `embed_sha256` and `embedding_model`.
- **Synced and idempotent:**
  - new chunks are added
  - changed chunks are replaced (delete + add, never `update`, which merges metadata and could keep a removed `role_*` flag)
  - unchanged chunks are skipped
  - chunks no longer in the file are removed
- **One collection per tenant** (`policies__<tenant_id>`), cosine distance. It records the embedding model, and a model change rebuilds the collection.
- **Local only:**
  - Chroma runs in-process from a folder with **telemetry off**.
  - Embeddings come from `all-MiniLM-L6-v2` through Chroma's ONNX runtime (no PyTorch). The model is downloaded once to `~/.cache/chroma` and verified by SHA-256; after that it runs offline.
- **Report:** `data/local/policy_index_report.json` holds counts and skip reasons only.

`PolicyIndex.search(query, ctx, k)` embeds the query, applies `chroma_where(ctx)` as a pre-filter, fetches `3 × k` (the guard may drop more) and returns `RetrievedChunk`s with `score = 1 − cosine distance`. It returns nothing for a caller with no clearance or an unknown tenant. The `/search` API (Step 1.7) passes these results through `RetrievalGuard`.

## Search API (port 8003)

```powershell
uv run uvicorn policy_rag.main:app --port 8003 --reload    # needs the index (prepare + index) and JWT_SECRET
uv run python scripts/dev_token.py agent claims_agent      # paste into Swagger "Authorize": http://localhost:8003/docs
```

| Endpoint | Roles | Returns |
|---|---|---|
| `GET /health` | none | status, chunk count, embedding model |
| `POST /search` | `claims_agent`, `adjuster`, `senior_adjuster`, `clinical_reviewer`, `auditor` | guarded results + `search_id` + `blocked` count |
| `GET /chunks/{chunk_id}?plan_id=&service_date=` | same | one cited section through the same filter and guard; 404 if not found **or** not allowed |

```json
POST /search   (headers: Authorization: Bearer <claims_agent JWT>, X-On-Behalf-Of: alice)
{"query": "prior authorization advanced imaging MRI", "plan_id": "BRONZE-EPO-2026", "service_date": "2026-10-20", "k": 5}

{"search_id": "6f1c…", "blocked": 0, "query_pii_redacted": 0,
 "results": [{"citation": "PRIOR-AUTH-LIST-2026 §2.1", "chunk_id": "PRIOR-AUTH-LIST-2026::2.1::0",
              "doc_id": "PRIOR-AUTH-LIST-2026", "doc_type": "PA_LIST", "section": "2.1",
              "section_title": "Advanced Imaging",
              "quote": "All non-emergency outpatient advanced imaging requires PA. …",
              "page_start": 2, "page_end": 2, "effective_date": "2026-01-01", "end_date": "2026-12-31",
              "score": 0.63}, …]}
```

**Who may see what:**
- **From the login token and config:** user, roles, clearance and tenant. The body can't set them; extra fields are rejected.
- **From the body, which the LLM writes:** `plan_id` and `service_date`. They can only narrow the results.

| Role | Clearance | Can read |
|---|---|---|
| `claims_agent` (the AI agent) | `internal` | public and internal policy text, **never** confidential, restricted or PHI chunks |
| `adjuster`, `senior_adjuster` | `confidential` | up to confidential |
| `clinical_reviewer`, `auditor` | `restricted` | everything, PHI chunks with a PHI purpose |

**Request guardrails:**
- **Query limits:** 2–500 characters, and `k` at most 10.
- **PII in the query** is redacted before it's embedded or logged (`query_pii_redacted` in the response).
- **Injection** in the query is detected and recorded in the audit log. A query can't change what's accessible, so it isn't blocked.
- **`X-On-Behalf-Of`:** the reviewer the agent works for. It's audited only and grants nothing.

**Audit** (the shared, hash-chained log, `AUDIT_DB`, default `data/local/audit.db`), fail closed:
- each search records the search ID, actor, roles, on-behalf-of, query SHA-256 and length (never the text), plan, date, returned IDs, and blocked IDs with reasons
- if the record can't be written, nothing is returned (503)

**Startup checks:** the service won't start if the tenant's index is missing or was built with a different embedding model.

## Retrieval guard (after the vector search)

`RetrievalGuard.apply(results, AccessContext)` runs on every search result before anything reaches the LLM:

| Check | Blocks when | Reason code |
|---|---|---|
| Access | wrong tenant, role not allowed, classification above the user's clearance, PHI without a PHI purpose, wrong plan, policy not in effect on the service date | `tenant_mismatch`, `role_not_allowed`, `classification_above_clearance`, `phi_purpose_not_allowed`, `plan_mismatch`, `not_in_effect_on_service_date` |
| Integrity | text no longer matches `content_sha256` (tampered vector store) | `integrity_check_failed` |
| Injection | the chunk contains instructions aimed at the model | `prompt_injection_detected` |
| PII/PHI | any detected value is redacted (label mode) | — (counted in `pii_redacted`) |

The access rules are applied twice:
1. `chroma_where(ctx)` builds the same rules as a vector-store **pre-filter**, so the search never sees other users' chunks.
2. `check_access` runs again on the results as **defense in depth**, so a missing or wrong filter can't leak a chunk.

`AccessContext` is built from the user's JWT and the claim being reviewed, never from LLM output. `GuardedRetrieval.audit_record()` gives returned and blocked IDs with reasons, which is safe to write to the audit log.

## Tests

`uv run pytest services/policy-rag` covers:
- the search API: PLAN.md done-when with the real model; planted injected, confidential and PHI chunks; a chunk tampered inside Chroma; service date outside the policy year; request limits; audit without query text or PII; fail closed; startup checks
- indexing: re-run is a no-op; tampered, unlabelled, outdated or quarantined chunks are skipped; removed chunks leave the index; changed access metadata fully replaces the old; a model change rebuilds; telemetry is off
- search: Bronze never returns Gold/Silver EOC chunks, every result passes `check_access`, and fail-closed contexts return nothing. A real-model test checks that the expected sections rank first (skipped if the model isn't downloaded)
- ingestion of the real PDFs, including table quality and citation chunks
- every citation in `data/seed/scenarios.json` existing as a chunk
- quarantine of tampered sources and injected documents
- PII tokenization before chunking
- all retrieval-guard block reasons
- the access rules and the Chroma pre-filter

---

## Production

| Area | POC | Production |
|---|---|---|
| **Extraction** | PyMuPDF with font-size heuristics tuned to these PDFs | Layout-aware parsing (Azure AI Document Intelligence, AWS Textract, Unstructured, Docling); OCR for scans; table structure models |
| **Source trust** | sha256 in a manifest file | Documents come only from the policy-management system of record, with a signed manifest, approval workflow (author + reviewer), and malware scanning of uploads |
| **Injection screening** | Regex heuristics | Heuristics plus a trained classifier (e.g. Prompt Guard / Azure Prompt Shields / Lakera); human review of quarantined documents |
| **PII/PHI** | Pattern detector, tokenized | Layered detection (see `shared/sanitization`), with policy documents expected to contain **no** PHI, so detection quarantines by default (`--pii-action quarantine`) |
| **Versioning** | Re-ingest everything | Incremental re-index by `source_sha256`; keep superseded versions searchable by `effective_date`/`end_date` so claims are judged by the policy in force on the date of service |
| **Access control** | Metadata filters + post-check | Same, plus vector-store native RBAC/row-level security (e.g. pgvector + Postgres RLS, OpenSearch document-level security), per-tenant collections or indexes |
| **Integrity** | Content hash per chunk | Same, plus signed chunk records or a hash chain per index build; alerts on mismatches |
| **Monitoring** | Report file | Metrics on quarantines and blocked retrievals by reason; alert on spikes (possible attack or misconfiguration); retrieval quality evals in CI |
| **Embeddings and search** | all-MiniLM-L6-v2 (384-dim), dense only | A domain-tuned or larger embedding model, hosted under a BAA or self-hosted; hybrid BM25 + vector search with a reranker; retrieval recall/precision evals per release |
| **Storage** | Local JSONL + Chroma | Encrypted at rest (KMS), private networking, backups; embedding API under a BAA, or self-hosted embeddings |
