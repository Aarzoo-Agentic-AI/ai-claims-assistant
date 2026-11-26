# sanitization

Finds PII/PHI in text and JSON, then redacts it before data reaches the LLM, LangSmith traces, logs or the UI.

> **POC status:** pattern-based (regular expressions + checksum validators). Good enough to prove the pipeline with synthetic data. **Not sufficient for real PHI.** See [Production](#production) below.

## Where it is used in the POC

| Point in the flow | What runs | Mode |
|---|---|---|
| Tool outputs before the LLM (`getClaim`, `getCustomer`, ...) | `sanitize_obj()` | `token` (with the vault) |
| Claim notes / free text before the LLM | `sanitize_text()` | `token` |
| LLM output before saving or showing (`validate_output`) | `contains_pii()` → block or escalate | — |
| LangSmith traces, app logs | `sanitize_text()` / `sanitize_obj()` | `label` |
| UI for roles without PII access | `sanitize_text()` | `mask` |

## Usage

```python
from sanitization import Sanitizer, PiiDetector, EntityType, RedactionMode

s = Sanitizer()                                  # default mode: label
s.sanitize_text("SSN 900-12-3456").text           # 'SSN [SSN]'

Sanitizer(mode="mask").sanitize_text("SSN 900-12-3456").text   # 'SSN ***-**-3456'

clean, findings = s.sanitize_obj({"first_name": "Jane", "notes": "call 555-123-4567"})
# {'first_name': '[PERSON_NAME]', 'notes': 'call [PHONE]'}

# Tokenize instead of label (reversible for authorized users):
from tokenization import TokenVault, TokenKind
vault = TokenVault.from_env()
s = Sanitizer(mode=RedactionMode.TOKEN,
              tokenizer=lambda v, et: vault.tokenize(v, TokenKind.from_entity(et)))

# Catch names that patterns can't: register the member's own known values.
d = PiiDetector()
d.add_known_values(EntityType.PERSON_NAME, ["Jane Doe", "Doe"])
Sanitizer(detector=d).sanitize_text("note from jane doe").text  # 'note from [PERSON_NAME]'
```

`Finding` objects hide `value` from `repr()`, and `SanitizeResult.summary()` returns counts only, so both are safe to log. Never log `finding.value`.

## What the POC detects

| Entity | Rule | Validation | Notes |
|---|---|---|---|
| `SSN` | `###-##-####`, or 9 digits after "SSN" | Rejects area 000/666, group 00, serial 0000 | Accepts 900–999 (ITINs, synthetic data) |
| `MBI` | Medicare Beneficiary Identifier format | Character classes per CMS spec | |
| `MRN` | Value after "MRN" / "medical record number" | — | Context only |
| `MEMBER_ID` | POC format `M-######`, or value after "member/subscriber ID" | — | Vault tokens are ignored |
| `EMAIL` | Standard email shape | — | |
| `PHONE` | US formats with separators | — | Bare 10-digit numbers are not phones (avoids NPIs) |
| `STREET_ADDRESS` | Number + capitalised words + street suffix | — | Misses many real formats |
| `ZIP_CODE` | After a state code, or ZIP+4 | — | Bare 5-digit numbers are not flagged (CPT codes) |
| `DOB` | Date after "DOB" / "date of birth" / "born" | — | Service dates are **not** redacted (see below) |
| `PERSON_NAME` | After "Patient:", "Name:", "Mr./Ms./Mrs./Mx." | — | Free-text names need NER or known values |
| `CREDIT_CARD` | 4-4-4-n digit groups | Luhn | |
| `IP_ADDRESS` | IPv4 | Octets ≤ 255 | |
| `URL` | `http(s)://...` | — | |
| `NPI` | 10 digits | NPI check digit (Luhn with 80840 prefix) | **Off by default**: provider NPIs are public and the agent needs them |

**Never flagged** (tested): CPT codes, ICD-10 codes, amounts, plan IDs, service dates, vault tokens (`MBR-7f3a9c2e1b4d`).

**Known gaps:** names and addresses in free text, non-US formats, misspellings or obfuscation ("nine hundred dash..."), identifiers inside images or PDFs, and quasi-identifiers that identify someone only in combination (rare diagnosis + ZIP + age).

### Why service dates are kept

HIPAA's *minimum necessary* standard allows what is needed for payment. The agent needs service and eligibility dates for duplicate, eligibility and timely-filing checks, so the POC tokenizes **direct identifiers** and keeps the dates. That is **not de-identification**. Data exported for analytics, evals or model training must be fully de-identified (all 18 Safe Harbor identifiers, including dates more specific than the year, or an Expert Determination).

---

## Production

### 1. Use a layered detector, not regex alone

| Layer | Purpose | Options |
|---|---|---|
| Structured fields | Redact by schema: you know which columns are PII | Field allow-lists per API/tool (**do this first; it beats any detector**) |
| Patterns + checksums | High-precision identifiers | This package, or Presidio recognizers |
| NER / ML | Names, addresses, free-text clinical PHI | **Microsoft Presidio** (spaCy/transformers), **AWS Comprehend Medical** (`DetectPHI`), **Azure AI Language** (PII + Text Analytics for Health), **Google Cloud DLP / Healthcare API de-identify**, John Snow Labs Healthcare NLP |
| Known values | The member's own PII from the source system | `add_known_values()`, or a lookup service |
| Documents and images | Scanned claims, attachments | OCR (Textract, Azure Document Intelligence) then the layers above; DICOM de-identification for imaging |

Use a cloud service only under a **BAA**, in a HIPAA-eligible region, with logging of request content turned off.

### 2. Measure it

- Keep a labelled PHI test corpus (synthetic plus de-identified real samples) and track **recall per entity type**. In healthcare, a missed SSN costs far more than an over-redacted word, so tune for recall.
- Set confidence thresholds per entity and per destination. For example, the LLM prompt blocks at ≥ 0.5 and the UI masks at ≥ 0.8.
- Run the corpus in CI so a pattern or model change can't silently lower recall.
- Periodically sample production outputs for missed PHI (human review), and treat each miss as an incident.

### 3. Apply it at every boundary

- **Inbound:** sanitize tool and API responses before the LLM; treat attachments and free text as untrusted.
- **Outbound:** scan LLM output; block or escalate if it contains PHI that wasn't in the authorized context.
- **Telemetry:** sanitize before traces, logs, metrics, error reports and analytics. This is the most common real-world leak. Configure LangSmith/OpenTelemetry masking hooks, and never log raw prompts in production.
- **Fail closed:** if the detector errors or times out, don't send the text.

### 4. Choose the transform per use

| Transform | Reversible | Use for |
|---|---|---|
| Label (`[SSN]`) | No | LLM prompts where the value isn't needed, logs |
| Mask (`***-**-3456`) | No | UI for limited roles, support screens |
| Token (vault) | Yes, with authorization | Joining across systems, re-hydrating in the UI |
| Generalize (age band, 3-digit ZIP, year only) | No | Analytics, evals, model training (Safe Harbor) |
| Date shifting (consistent per patient) | No | Research datasets that need intervals |
| Synthetic replacement | No | Demos, test environments |

### 5. Compliance mapping

| Requirement | How sanitization supports it |
|---|---|
| HIPAA Privacy Rule: minimum necessary (45 CFR 164.502(b)) | Field allow-lists + redaction before the LLM |
| HIPAA de-identification (45 CFR 164.514(b)) | Safe Harbor's 18 identifiers, or Expert Determination, for exports |
| HIPAA Security Rule: integrity and transmission (164.312) | PHI kept out of third-party services and logs |
| NIST SP 800-122 (protecting PII) | Identify PII, minimise it, apply safeguards by impact level |
| NIST AI 600-1 (GenAI profile): data privacy | Prevent PHI in prompts, outputs and training data |
| OWASP LLM02: sensitive information disclosure | Inbound and outbound scanning |
| NIST SP 800-188 (de-identifying government datasets) | Guidance for analytics and research exports |
