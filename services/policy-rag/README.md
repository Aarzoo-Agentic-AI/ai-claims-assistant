# policy-rag

Guarded ingestion of policy PDFs into citable chunks, and guarded retrieval for the agent's `searchPolicy` tool. FastAPI on port 8003 (Step 1.7).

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
| **Storage** | Local JSONL + Chroma | Encrypted at rest (KMS), private networking, backups; embedding API under a BAA, or self-hosted embeddings |
