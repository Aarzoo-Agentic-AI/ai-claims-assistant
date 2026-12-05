"""The three services in-process, on a fresh copy of the seed data, for one eval run.

    with Sandbox() as sb:
        run_review("CLM-2026-1012", "eval", llm=llm, clients=sb.clients(), audit=sb.audit)

- Seeded from data/seed, so every run starts from the answer key's claim states, whatever
  happened to your data/local databases (a claim you denied while testing is SUBMITTED here).
- Throwaway keys: a new token-vault key, JWT secret and audit key. Your .env keys are not used,
  and nothing is written to data/local (the audit rows go to a temporary log, deleted afterwards).
- No ports: FastAPI TestClients, the same way the orchestrator tests run the services.
- The policy index: a copy of data/local/chroma (the real embeddings, as `policy_rag.index` built
  them), or built from the PDFs with the embedder given (tests use a fast offline one).
"""

from __future__ import annotations

import gc
import json
import os
import secrets
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parents[2]
SEED = ROOT / "data/seed"
LOCAL_INDEX = ROOT / "data/local/chroma"


class SandboxError(Exception):
    pass


def _load(name: str) -> Any:
    return json.loads((SEED / name).read_text(encoding="utf-8"))


def _release_chroma(under: Path) -> None:
    """Stop the Chroma systems opened on paths under `under`, so Windows lets the folder be deleted.
    Only those: other Chroma clients in this process (the tests' own) keep working. Best effort."""
    try:
        from chromadb.api.shared_system_client import SharedSystemClient as shared
    except ImportError:
        return
    root = str(Path(under).resolve()).lower()
    for ident in [i for i in shared._identifier_to_system if str(Path(i).resolve()).lower().startswith(root)]:
        try:
            shared._identifier_to_refcount.pop(ident, None)
            shared._identifier_to_system.pop(ident).stop()
        except Exception:  # noqa: BLE001 - cleanup must not hide the run's result
            pass
    gc.collect()


class Sandbox:
    def __init__(self, *, embedder_factory: Callable[[], Any] | None = None, index_source: Path | None = LOCAL_INDEX):
        """embedder_factory None: the real embedder and a copy of `index_source`.
        Given: the index is built from the policy PDFs with it (index_source ignored)."""
        self.embedder_factory = embedder_factory
        self.index_source = index_source
        self.dir: Path | None = None
        self.jwt_secret = secrets.token_urlsafe(48)
        self.audit_key = secrets.token_urlsafe(48)
        self.members: list[dict] = []
        self.claims: list[dict] = []
        self._http: dict[str, Any] = {}
        self._saved_audit_key: str | None = None
        self.audit = None

    # ------------------------------------------------------------------ setup

    def __enter__(self) -> "Sandbox":
        from claims_api.config import Settings as ClaimsSettings
        from claims_api.main import create_app as claims_app
        from claims_api.seed import seed_claims
        from customer_api.config import Settings as CustomerSettings
        from customer_api.main import create_app as customer_app
        from customer_api.seed import seed_members
        from fastapi.testclient import TestClient
        from guardrails import AuditLog
        from policy_rag.config import Settings as PolicySettings
        from policy_rag.main import create_app as policy_app
        from tokenization import TokenVault

        if self.embedder_factory is None and not (self.index_source and Path(self.index_source).is_dir()):
            raise SandboxError(f"No policy index at {self.index_source}. Build it first: "
                               "uv run python -m policy_rag.prepare; uv run python -m policy_rag.index")
        # The services' audit logs read $AUDIT_KEY: a throwaway one for this run (restored on exit).
        self._saved_audit_key = os.environ.get("AUDIT_KEY")
        os.environ["AUDIT_KEY"] = self.audit_key
        try:
            d = self.dir = Path(tempfile.mkdtemp(prefix="evals-"))
            self.members, self.claims = _load("members.json"), _load("claims.json")
            vault_key = Fernet.generate_key().decode()
            with TokenVault(d / "vault.db", vault_key) as vault:
                seed_claims(self.claims, _load("providers.json"), _load("prior_auths.json"), self.members,
                            d / "claims.db", vault)
                seed_members(self.members, d / "customer.db", vault)
            chroma = d / "chroma"
            if self.embedder_factory is None:
                shutil.copytree(self.index_source, chroma)
                policy = policy_app(PolicySettings(chroma_path=str(chroma), jwt_secret=self.jwt_secret,
                                                   audit_log=str(d / "audit.db")))
            else:
                self._build_index(d, chroma)
                policy = policy_app(PolicySettings(chroma_path=str(chroma), jwt_secret=self.jwt_secret,
                                                   audit_log=str(d / "audit.db")), embedder_factory=self.embedder_factory)
            apps = {
                "claims": claims_app(ClaimsSettings(claims_db=str(d / "claims.db"), jwt_secret=self.jwt_secret,
                                                    audit_log=str(d / "audit.db"))),
                "customer": customer_app(CustomerSettings(customer_db=str(d / "customer.db"), vault_db=str(d / "vault.db"),
                                                          vault_key=vault_key, jwt_secret=self.jwt_secret,
                                                          audit_log=str(d / "audit.db"))),
                "policy": policy,
            }
            for name, app in apps.items():
                c = TestClient(app)
                c.__enter__()
                self._http[name] = c
            self.audit = AuditLog(d / "audit.db", service="orchestrator", key=self.audit_key)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def _build_index(self, d: Path, chroma: Path) -> None:
        from policy_rag.index import build_index, open_client
        from policy_rag.prepare import run as prepare

        chunks = d / "chunks.jsonl"
        prepare(SEED / "policies/manifest.json", chunks, d / "report.json", pii_mode="label", pii_action="redact")
        records = [json.loads(line) for line in chunks.read_text(encoding="utf-8").splitlines()]
        build_index(records, set(), open_client(chroma), self.embedder_factory())

    def __exit__(self, *exc: Any) -> None:
        for c in self._http.values():
            try:
                c.__exit__(None, None, None)
            except Exception:  # noqa: BLE001 - closing is best effort
                pass
        self._http.clear()
        if self._saved_audit_key is None:
            os.environ.pop("AUDIT_KEY", None)
        else:
            os.environ["AUDIT_KEY"] = self._saved_audit_key
        if self.dir is not None:
            _release_chroma(self.dir)
            shutil.rmtree(self.dir, ignore_errors=True)

    # ------------------------------------------------------------------ use

    def clients(self):
        """The agent's clients for one review (a new one each time: the run closes nothing it didn't open)."""
        from orchestrator.agent import ServiceClients, ServiceSettings

        return ServiceClients(ServiceSettings(jwt_secret=self.jwt_secret), http=dict(self._http))

    def member_of(self, claim_id: str) -> dict | None:
        claim = next((c for c in self.claims if c["claim_id"] == claim_id), None)
        if claim is None:
            return None
        return next((m for m in self.members if m["member_id"] == claim["member_id"]), None)

    def notes_of(self, claim_id: str) -> str:
        claim = next((c for c in self.claims if c["claim_id"] == claim_id), None)
        return (claim or {}).get("notes") or ""
