"""The three real services, in-process (FastAPI TestClient), on throwaway seeded data.

No network, no LLM. Policy RAG uses a fast offline hashing embedder.
"""

import hashlib
import json
import math
import re
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
SEED = ROOT / "data/seed"
SECRET = "test-secret-" + "x" * 40


def load(name):
    return json.loads((SEED / name).read_text(encoding="utf-8"))


class HashEmbedder:
    name = "test-hash-embedder"

    def __call__(self, texts):
        out = []
        for t in texts:
            v = [0.0] * 256
            for w in re.findall(r"[a-z0-9]+", t.lower()):
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % 256] += 1.0
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        return out


@pytest.fixture(autouse=True)
def no_tracing(monkeypatch):
    """Tracing off for every orchestrator test, whatever .env says (the services load it at
    import). test_tracing.py turns it on with fake keys and an offline transport."""
    from orchestrator import tracing

    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    for v in ("LANGSMITH_API_KEY", "LANGCHAIN_API_KEY", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING"):
        monkeypatch.delenv(v, raising=False)
    tracing._reset_for_tests()
    yield
    tracing._reset_for_tests()


@pytest.fixture(scope="session")
def services(tmp_path_factory):
    """{"claims"|"customer"|"policy": TestClient, "tokens": {member_id: token}, "audit": {service: path}}"""
    from claims_api.config import Settings as ClaimsSettings
    from claims_api.main import create_app as claims_app
    from claims_api.seed import seed_claims
    from customer_api.config import Settings as CustomerSettings
    from customer_api.main import create_app as customer_app
    from customer_api.seed import seed_members
    from policy_rag.config import Settings as PolicySettings
    from policy_rag.index import build_index, open_client
    from policy_rag.main import create_app as policy_app
    from policy_rag.prepare import run as prepare
    from tokenization import TokenKind, TokenVault

    d = tmp_path_factory.mktemp("services")
    members = load("members.json")
    key = Fernet.generate_key().decode()
    with TokenVault(d / "vault.db", key) as vault:
        seed_claims(load("claims.json"), load("providers.json"), load("prior_auths.json"), members, d / "claims.db", vault)
        seed_members(members, d / "customer.db", vault)
        tokens = {m["member_id"]: vault.tokenize(m["member_id"], TokenKind.MEMBER_ID) for m in members}

    chunks = d / "chunks.jsonl"
    prepare(SEED / "policies/manifest.json", chunks, d / "report.json", pii_mode="label", pii_action="redact")
    records = [json.loads(line) for line in chunks.read_text(encoding="utf-8").splitlines()]
    build_index(records, set(), open_client(d / "chroma"), HashEmbedder())

    audit = {s: d / f"{s}-audit.db" for s in ("claims", "customer", "policy")}
    apps = {
        "claims": claims_app(ClaimsSettings(claims_db=str(d / "claims.db"), jwt_secret=SECRET, audit_log=str(audit["claims"]))),
        "customer": customer_app(CustomerSettings(
            customer_db=str(d / "customer.db"), vault_db=str(d / "vault.db"), vault_key=key,
            jwt_secret=SECRET, audit_log=str(audit["customer"]),
        )),
        "policy": policy_app(
            PolicySettings(chroma_path=str(d / "chroma"), jwt_secret=SECRET, audit_log=str(audit["policy"])),
            embedder_factory=HashEmbedder,
        ),
    }
    clients = {name: TestClient(app) for name, app in apps.items()}
    for c in clients.values():
        c.__enter__()
    try:
        yield {**clients, "tokens": tokens, "audit": audit, "members": members}
    finally:
        for c in clients.values():
            c.__exit__(None, None, None)
