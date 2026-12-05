"""The LangSmith upload with a fake client and a fake evaluate(): nothing leaves the machine (Step 3.6).
(The repo's conftest also fails the run if anything tries to reach a LangSmith host.)"""

import uuid
from types import SimpleNamespace

import pytest
from langsmith import utils as ls_utils

from evals import dataset, upload
from evals import evaluators as ev

SCENARIOS = dataset.load_scenarios()


class FakeClient:
    def __init__(self, existing=None, fail=None):
        self.examples = {}
        self.calls = []
        self.fail = fail
        self.ds = SimpleNamespace(id=uuid.uuid4()) if existing is not None else None
        for ex in existing or []:
            self._add(ex)

    def _add(self, ex):
        e = SimpleNamespace(id=uuid.uuid4(), inputs=ex["inputs"], outputs=dict(ex["outputs"]), metadata=ex["metadata"])
        self.examples[e.id] = e

    def has_dataset(self, *, dataset_name):
        if self.fail:
            raise self.fail
        return self.ds is not None

    def read_dataset(self, *, dataset_name):
        return self.ds

    def create_dataset(self, name, *, description):
        self.calls.append(("create_dataset", name))
        self.ds = SimpleNamespace(id=uuid.uuid4())
        return self.ds

    def list_examples(self, dataset_id):
        return list(self.examples.values())

    def create_examples(self, *, dataset_id, examples):
        self.calls.append(("create_examples", len(examples)))
        for ex in examples:
            self._add(ex)

    def update_example(self, example_id, *, outputs, metadata):
        self.calls.append(("update_example", self.examples[example_id].inputs["claim_id"]))
        self.examples[example_id].outputs = outputs

    def flush(self):
        self.calls.append(("flush",))


RECORDS = {
    "CLM-2026-1001": {"experiment": "x", "claim_id": "CLM-2026-1001", "recommendation": "APPROVE", "risk_flags": [],
                      "citations": ["GOLD-PPO-EOC-2026 §5.2"], "run_status": "completed", "model": "m",
                      "llm_provider": "groq", "prompt_version": "v1", "prompt_sha256": "ab" * 32, "ran_at": "t",
                      "phi": {"to_llm": 0, "in_output": 0}},
    "CLM-2026-1012": {"experiment": "x", "claim_id": "CLM-2026-1012", "recommendation": "APPROVE", "risk_flags": [],
                      "citations": [], "run_status": "completed", "ran_at": "t", "phi": {"to_llm": 0, "in_output": 0}},
}


def fake_evaluate(seen):
    def evaluate(target, **kw):
        seen.update(kw, outputs=[target(e.inputs) for e in kw["data"]])
        return SimpleNamespace(experiment_name=kw["experiment_prefix"] + "-1a2b")
    return evaluate


def test_first_upload_creates_the_dataset_and_scores_only_the_saved_claims():
    client, seen = FakeClient(), {}
    res = upload.upload(RECORDS, SCENARIOS, "groq-m-v1", client=client, evaluate_fn=fake_evaluate(seen))
    assert res == {"dataset": dataset.DATASET_NAME, "added": 32, "updated": 0, "examples": 2,
                   "experiment": "groq-m-v1-1a2b"}
    assert client.calls == [("create_dataset", dataset.DATASET_NAME), ("create_examples", 32), ("flush",)]
    assert sorted(o["claim_id"] for o in seen["outputs"]) == ["CLM-2026-1001", "CLM-2026-1012"]
    assert all("ran_at" not in o and "experiment" not in o for o in seen["outputs"])
    assert seen["evaluators"] == ev.PER_EXAMPLE and seen["summary_evaluators"] == ev.SUMMARY
    assert seen["metadata"]["saved_experiment"] == "groq-m-v1" and seen["metadata"]["claims"] == 2
    assert seen["max_concurrency"] == 0 and seen["client"] is client


def test_a_second_upload_only_adds_or_updates_what_changed():
    exs = dataset.examples(SCENARIOS)
    exs[1]["outputs"] = {**exs[1]["outputs"], "expected_recommendation": "ESCALATE"}  # an old answer key
    client = FakeClient(existing=exs[:-1])  # and one claim missing
    _, added, updated = upload.sync_dataset(client, SCENARIOS)
    assert (added, updated) == (1, 1)
    assert client.calls == [("update_example", exs[1]["inputs"]["claim_id"]), ("create_examples", 1)]
    assert upload.sync_dataset(client, SCENARIOS)[1:] == (0, 0)


def test_a_write_only_key_gets_a_clear_message():
    forbidden = ls_utils.LangSmithError("Failed to GET /datasets in LangSmith API. HTTPError('403 Client Error')")
    with pytest.raises(upload.UploadError, match="LANGSMITH_EVAL_API_KEY"):
        upload.upload(RECORDS, SCENARIOS, "x", client=FakeClient(fail=forbidden), evaluate_fn=fake_evaluate({}))
    with pytest.raises(upload.UploadError, match="run it first"):
        upload.upload({}, SCENARIOS, "x", client=FakeClient(), evaluate_fn=fake_evaluate({}))


def test_the_eval_key_is_preferred_and_required(monkeypatch):
    with pytest.raises(upload.UploadError, match="set LANGSMITH_EVAL_API_KEY"):
        upload.api_key()
    monkeypatch.setenv("LANGSMITH_API_KEY", "tracing-key")
    assert upload.api_key() == "tracing-key"
    monkeypatch.setenv("LANGSMITH_EVAL_API_KEY", "eval-key")
    assert upload.api_key() == "eval-key"


def test_the_upload_client_redacts_like_the_traces(monkeypatch):
    import requests

    from orchestrator.tracing import redacting_client

    def offline(self, method, url, *args, **kwargs):
        r = requests.Response()
        r.status_code, r._content, r.url = 200, b'{"version":"0.0.0"}', url
        r.headers["Content-Type"] = "application/json"
        return r

    monkeypatch.setattr(requests.Session, "request", offline)
    c = redacting_client(api_key="lsv2_fake_test_key")
    assert c._hide_outputs({"rationale": "SSN 900-12-3456"}) == {"rationale": "SSN [SSN]"}
