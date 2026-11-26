# tokenization

Replaces sensitive identifiers (member ID, SSN, name...) with opaque tokens such as `MBR-7f3a9c2e1b4d`. The LLM, LangSmith and logs see only tokens; authorized users can turn a token back into the value, and every such lookup is audited.

> **POC status:** a local SQLite vault with keys from `.env`. Suitable for synthetic data only. See [Production](#production) below.

## How the POC vault works

```
tokenize("M-100001", MEMBER_ID)
   │ normalize  → "M-100001"
   │ HMAC-SHA256(subkey, "MBR:M-100001") → 7f3a9c2e1b4d...
   ▼
token  "MBR-7f3a9c2e1b4d"   ──► SQLite: token | kind | full HMAC | Fernet(ciphertext) | created_at

detokenize(token, actor="adjuster-1", purpose="claim-review")
   │ on_detokenize(event)   ← audit hook runs first; if it fails, nothing is returned
   ▼
"M-100001"
```

| Property | Why |
|---|---|
| **Deterministic** | The same value always gets the same token, so claims and history for one member still join, and the agent can do duplicate checks on tokens. |
| **Normalized first** | `900-12-3456` and `900123456`, or `Jane@X.com` and `jane@x.com`, share one token. |
| **Keyed HMAC** (not a plain hash) | Without the key, nobody can recompute tokens by hashing guessed SSNs or names. |
| **Encrypted at rest** | Values are stored Fernet-encrypted; the database never contains plaintext (tested). |
| **Separate subkeys** | The HMAC key is derived from the vault key with HKDF, so tokens never use the encryption key directly. |
| **Purpose-bound detokenize** | `actor` and `purpose` are required; the audit hook gets an event without the value; a failing hook blocks the lookup (fail closed). |
| **Collision-safe** | 48-bit tokens; if two values ever produce the same token, the vault raises an error rather than mixing them up. |

## Usage

```python
from tokenization import TokenVault, TokenKind

vault = TokenVault.from_env()          # $TOKEN_VAULT_KEY, $TOKEN_VAULT_DB
token = vault.tokenize("M-100001", TokenKind.MEMBER_ID)    # 'MBR-...'
vault.tokenize("900-12-3456", "SSN")                       # name or prefix both work

vault.detokenize(token, actor="adjuster-1", purpose="claim-review")   # 'M-100001'
TokenVault.is_token(token)                                            # True
```

With an audit hook (Step 2.7 connects it to the audit log):

```python
vault = TokenVault.from_env(on_detokenize=lambda e: audit.append("DETOKENIZE", e))
```

With the sanitizer (redact *and* tokenize in one pass):

```python
from sanitization import Sanitizer, RedactionMode
sanitizer = Sanitizer(mode=RedactionMode.TOKEN,
                      tokenizer=lambda v, et: vault.tokenize(v, TokenKind.from_entity(et)))
```

**Setup:** generate a key and put it in `.env` as `TOKEN_VAULT_KEY`:

```powershell
uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Losing the key makes the stored values unrecoverable; changing it changes every token.

## Token kinds

| Kind | Prefix | Normalization |
|---|---|---|
| `MEMBER_ID` | `MBR` | Remove spaces, upper-case |
| `SSN` | `SSN` | Digits only |
| `NAME` | `NAM` | Collapse spaces, case-fold |
| `DOB` | `DOB` | Trim / collapse spaces |
| `EMAIL` | `EML` | Lower-case |
| `PHONE` | `PHN` | Digits only, drop leading US `1` |
| `ADDRESS` | `ADR` | Collapse spaces, case-fold |
| `MRN` | `MRN` | Remove spaces, upper-case |
| `MBI` | `MBI` | Remove dashes, upper-case |
| `GENERIC` | `TOK` | Collapse spaces, case-fold |

---

## Production

### 1. Run the vault as its own service

- A separate, small service (its own network segment, database and deploy pipeline) with a narrow API: `tokenize`, `detokenize`, `delete`. The agent and LLM path should **only ever be able to tokenize**; detokenize is reachable only from the UI back end for authorized roles.
- mTLS plus service identity between callers and the vault; per-caller allow-lists of kinds they may tokenize or detokenize.
- Rate limits and anomaly alerts on detokenize (bulk lookups are a breach signal).

### 2. Key management

| POC | Production |
|---|---|
| Fernet key in `.env` | Keys in **AWS KMS / Azure Key Vault / GCP KMS** or an **HSM** (FIPS 140-2/140-3 validated) |
| One key, HKDF subkeys | Separate, independently managed keys for the HMAC and for encryption |
| Encrypt with the key directly | **Envelope encryption**: per-record data keys wrapped by a KMS key |
| No rotation | Scheduled rotation of encryption keys (re-wrap data keys). Keep the HMAC key stable or version tokens (`MBR2-...`) and run a migration, since rotating it changes every token |
| Anyone with `.env` | Separation of duties: key admins can't read data; app operators can't manage keys |

### 3. Pick the tokenization method

| Method | Pros | Cons | Good for |
|---|---|---|---|
| **Vaulted, deterministic** (this POC) | Joins work; values recoverable; easy to delete | Vault is a critical dependency | Member IDs, SSNs, names across services |
| **Vaulted, random** | Tokens reveal nothing, even equality | No joins without the vault | One-off values, free text |
| **Format-preserving encryption** (NIST SP 800-38G FF1) | No vault; token keeps the format (9-digit SSN) for legacy systems | Key compromise exposes everything; limited formats | Legacy schemas that validate formats |
| **Commercial vault** | Managed, audited, compliance-certified | Cost, vendor dependency | Most production programs: e.g. Skyflow, Protegrity, Thales CipherTrust, VGS, Google Cloud DLP |

### 4. Access, audit and lifecycle

- **Purpose of use:** require a purpose from an approved list (treatment, payment, operations, audit), tied to the user's role and the claim they're assigned to.
- **Audit every detokenize:** who, when, which token, purpose, result. Write it to tamper-evident (WORM) storage; retain for at least 6 years (HIPAA documentation requirement).
- **Scope tokens** per tenant (separate keys per customer/payer) so tokens can't be correlated across tenants.
- **Retention and deletion:** delete or crypto-shred records when the retention period ends; support amendment and accounting-of-disclosures requests (HIPAA individual rights).
- **Backups** of the vault are PHI: encrypt them with separate keys and test restores.
- **Availability:** the vault sits on the critical path; plan HA, latency budgets, and a fail-closed behaviour (no vault → no PHI processing).

### 5. Compliance mapping

| Requirement | How tokenization supports it |
|---|---|
| HIPAA Security Rule: encryption at rest (45 CFR 164.312(a)(2)(iv)) | Values encrypted; KMS/HSM keys in production |
| HIPAA Security Rule: audit controls (164.312(b)) | Every detokenize is audited with actor and purpose |
| HIPAA Security Rule: access control (164.312(a)(1)) | Detokenize limited to authorized roles and services |
| HIPAA Privacy Rule: minimum necessary | LLM, traces and logs only see tokens |
| HIPAA Breach Notification safe harbor | PHI encrypted per HHS guidance (NIST-approved methods) is not "unsecured PHI" |
| NIST SP 800-53: SC-12/SC-13 (keys, crypto), SC-28 (data at rest), AU-2/AU-12 (audit), AC-6 (least privilege) | Key management, encryption, audit and narrow API |
| NIST SP 800-57 (key management) | Key lifecycle, rotation, separation of duties |
| NIST SP 800-38G (FPE) | If format-preserving tokens are needed |
| PCI DSS tokenization guidance | Same pattern if payment card data is ever in scope |
