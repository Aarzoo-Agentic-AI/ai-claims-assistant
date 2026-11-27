# data

**Synthetic and fictitious data only. Never put real PHI here.**

## `seed/` (committed)

| File | What | Made by |
|---|---|---|
| `policies/*.pdf` | 3 plan EOCs (Gold PPO, Silver PPO, Bronze EPO), medical policy MP-RAD-001, prior-auth list | Supplied by the project owner; fictitious "Mock Healthcare Insurance Test Company" |
| `policies/manifest.json` | Per document: doc ID, type, plans, classification, allowed roles (incl. `claims_agent`, the AI agent, which has `internal` clearance), sha256 | Hand-maintained. Update the hash only after reviewing a changed PDF, or ingestion quarantines it |
| `members.json` | 12 members (4 per plan) with synthetic PII: names, DOB, SSN (9xx range), address, phone (555-01xx), email (example.com) | `scripts/generate_seed.py` |
| `providers.json` | 10 fictitious providers with valid-format NPIs and network status per plan | generator |
| `prior_auths.json` | 9 prior authorizations (codes + date ranges) | generator |
| `claims.json` | 49 claims: 17 history (`PAID`) + 32 in the review queue (`SUBMITTED`) | generator |
| `scenarios.json`, `SCENARIOS.md` | **Answer key**: expected recommendation, flags and policy sections per queued claim | generator |

**Never give `scenarios.json` or `SCENARIOS.md` to the agent.** The APIs serve `claims.json` without the answer key; the evals (Step 3.6) compare against it.

Regenerate with `uv run python scripts/generate_seed.py`. Output is identical on every run (fixed seed).

### Scenario coverage (32 queued claims)

| Expected | Count | Scenarios |
|---|---|---|
| APPROVE | 16 | clean visits, X-rays, MRI with valid PA (TC + 26 split), corrected claim, out-of-network on Gold, out-of-network emergency on Bronze, reconstructive exception, high-dollar surgery (senior review flag), PHI in notes |
| DENY | 12 | global + 26 component, no PA, PA wrong code, PA expired, duplicates, out-of-network on Bronze, coverage ended, timely filing, cosmetic, PT over limit, DME without PA |
| PEND_FOR_INFO | 1 | PA number not on file |
| ESCALATE | 3 | repeat MRI within 12 months, condition not covered by the medical policy, prompt injection in notes |

`DENY` is only ever a recommendation; a human makes the final decision.

## `local/` (gitignored)

Generated at runtime: SQLite databases, the token vault, the Chroma store, `policy_chunks.jsonl` and `policy_ingest_report.json`.
