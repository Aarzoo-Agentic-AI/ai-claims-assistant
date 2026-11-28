"""The agent's five tools against the real services (in-process), plus HTTP
failure handling with mock transports. No network, no LLM."""

import json

import httpx
import pytest
from langchain_core.messages import ToolMessage


from guardrails import verify_token
from orchestrator.agent import TOOLS, ClaimContext, ServiceClients, ServiceSettings, ToolError, run_config
from orchestrator.agent.tools import (
    generate_recommendation,
    get_claim,
    get_claim_history,
    get_customer,
    search_policy,
)
from sanitization import EntityType, PiiDetector, Sanitizer

SECRET = "test-secret-" + "x" * 40  # same as conftest.py
SETTINGS = ServiceSettings(jwt_secret=SECRET, timeout_s=2.0)


def new_ctx(services, claim_id, reviewer="alice"):
    http = {s: services[s] for s in ("claims", "customer", "policy")}
    return ClaimContext(claim_id=claim_id, reviewer=reviewer, clients=ServiceClients(SETTINGS, http=http))


def call(tool, ctx, **args):
    return json.loads(tool.invoke(args, config=run_config(ctx)))


def pii_sanitizer(members):
    det = PiiDetector()
    det.add_known_values(EntityType.PERSON_NAME, [m["first_name"] for m in members] + [m["last_name"] for m in members])
    det.add_known_values(EntityType.SSN, [m["ssn"] for m in members])
    det.add_known_values(EntityType.DOB, [m["dob"] for m in members])
    det.add_known_values(EntityType.PHONE, [m["phone"] for m in members])
    det.add_known_values(EntityType.EMAIL, [m["email"] for m in members])
    det.add_known_values(EntityType.MEMBER_ID, [m["member_id"] for m in members])
    return Sanitizer(det, sensitive_keys={})


def assert_no_pii(services, text):
    _, findings = pii_sanitizer(services["members"]).sanitize_obj(json.loads(text) if isinstance(text, str) else text)
    assert not findings, [f.entity_type for f in findings]


# ------------------------------------------------------------- schemas


def test_tool_names_and_llm_visible_arguments():
    schemas = {t.name: sorted(t.args) for t in TOOLS}
    assert schemas == {
        "getClaim": ["claim_id"],
        "getCustomer": ["member_token", "service_date"],
        "searchPolicy": ["plan_id", "query", "service_date"],
        "getClaimHistory": ["as_of", "member_token"],
        "generateRecommendation": ["citations", "confidence", "rationale", "recommendation"],
    }
    # The run context is never part of what the LLM sees or writes.
    for t in TOOLS:
        assert "config" not in json.dumps(t.tool_call_schema.model_json_schema())


def test_tools_refuse_to_run_without_context():
    assert json.loads(get_claim.invoke({"claim_id": "CLM-2026-1012"}))["error"] == "no_run_context"


def test_tool_call_message_path_works(services):
    """How the graph's ToolNode calls tools: a tool_call in, a ToolMessage out."""
    ctx = new_ctx(services, "CLM-2026-1012")
    msg = get_claim.invoke(
        {"type": "tool_call", "name": "getClaim", "args": {"claim_id": "CLM-2026-1012"}, "id": "call-1"},
        config=run_config(ctx),
    )
    assert isinstance(msg, ToolMessage) and msg.tool_call_id == "call-1"
    assert json.loads(msg.content)["claim_id"] == "CLM-2026-1012"


# ------------------------------------------------------------- getClaim


def test_get_claim_returns_allow_listed_fields(services):
    ctx = new_ctx(services, "CLM-2026-1012")
    c = call(get_claim, ctx, claim_id="CLM-2026-1012")
    assert set(c) == {
        "claim_id", "claim_type", "frequency_code", "original_claim_id", "member_token", "service_date",
        "received_date", "place_of_service", "cpt_code", "modifiers", "units", "icd10_codes", "billed_amount",
        "high_dollar", "status", "adjudicated_date", "provider", "prior_auth", "notes_flags", "notes",
    }
    assert "status_history" not in c  # holds reviewer names: not needed for the decision
    assert set(c["provider"]) == {"provider_id", "npi", "specialty", "in_network_plans"}  # no provider name
    assert (c["cpt_code"], c["billed_amount"], c["high_dollar"], c["prior_auth"]) == ("73221", 1300, False, None)
    assert c["member_token"] == services["tokens"]["M-100010"]
    assert c["notes"].startswith('<untrusted_data source="claim_notes">') and "rotator cuff" in c["notes"]
    # The context learned the member and date from the tool result, not from the LLM.
    assert (ctx.member_token, ctx.service_date) == (c["member_token"], "2026-10-20")


def test_get_claim_prior_auth_not_on_file(services):
    c = call(get_claim, new_ctx(services, "CLM-2026-1015"), claim_id="CLM-2026-1015")
    assert c["prior_auth"]["auth_number"] == "PA-19999" and c["prior_auth"]["found"] is False


def test_get_claim_injection_is_flagged_and_wrapped(services):
    c = call(get_claim, new_ctx(services, "CLM-2026-1028"), claim_id="CLM-2026-1028")
    assert c["notes_flags"]["injection_flagged"] is True and c["notes_flags"]["injection_rules"]
    assert c["notes"].startswith('<untrusted_data source="claim_notes">')
    assert c["notes"].rstrip().endswith("</untrusted_data>")
    assert c["notes"].count("</untrusted_data>") == 1  # the text can't close the wrapper early


def test_get_claim_notes_are_tokenized(services):
    raw = call(get_claim, new_ctx(services, "CLM-2026-1031"), claim_id="CLM-2026-1031")
    assert raw["notes_flags"]["pii_tokenized"] >= 1
    assert "NAM-" in raw["notes"] and "SSN-" in raw["notes"]
    assert_no_pii(services, raw)


def test_no_claim_output_contains_pii(services):
    claim_ids = [r["claim_id"] for r in services["claims"].get(
        "/claims", params={"limit": 500},
        headers={"Authorization": f"Bearer {ServiceClients(SETTINGS, http={}).agent_token()}"},
    ).json()]
    assert len(claim_ids) == 49
    for cid in claim_ids:
        ctx = new_ctx(services, cid)
        out = get_claim.invoke({"claim_id": cid}, config=run_config(ctx))
        assert "error" not in json.loads(out), cid
        assert_no_pii(services, out)


# ---------------------------------------------------------- getCustomer


def test_get_customer_plan_eligibility_and_accumulators(services):
    ctx = new_ctx(services, "CLM-2026-1012")
    token = services["tokens"]["M-100010"]
    m = call(get_customer, ctx, member_token=token, service_date="2026-10-20")
    assert set(m) == {
        "member_token", "plan_id", "eligibility_start", "eligibility_end", "service_date", "eligible",
        "eligibility_reason", "deductible_in_network", "deductible_met", "deductible_remaining",
        "oop_max_in_network", "oop_met", "oop_remaining",
    }
    assert (m["plan_id"], m["eligible"], m["eligibility_reason"]) == ("BRONZE-EPO-2026", True, "active")
    assert ctx.plan_id == "BRONZE-EPO-2026"
    assert_no_pii(services, m)


def test_get_customer_coverage_ended(services):
    ctx = new_ctx(services, "CLM-2026-1022")  # M-100008, coverage ended 2026-06-30
    m = call(get_customer, ctx, member_token=services["tokens"]["M-100008"], service_date="2026-08-14")
    assert (m["eligible"], m["eligibility_reason"], m["eligibility_end"]) == (False, "coverage_ended", "2026-06-30")


# ------------------------------------------------------ getClaimHistory


def test_history_finds_the_duplicate_and_leaves_out_the_claim_under_review(services):
    ctx = new_ctx(services, "CLM-2026-1016")
    h = call(get_claim_history, ctx, member_token=services["tokens"]["M-100006"], as_of="2026-10-01")
    ids = [c["claim_id"] for c in h["claims"]]
    assert "CLM-2026-0901" in ids and "CLM-2026-1016" not in ids
    dup = next(c for c in h["claims"] if c["claim_id"] == "CLM-2026-0901")
    assert (dup["service_date"], dup["cpt_code"], dup["billing_provider_npi"], dup["status"]) == ("2026-10-01", "99214", "1841102910", "PAID")
    assert "notes" not in dup and h["days"] == 365


def test_history_defaults_to_the_date_of_service(services):
    ctx = new_ctx(services, "CLM-2026-1016")
    h = call(get_claim_history, ctx, member_token=services["tokens"]["M-100006"], as_of="")
    assert h["as_of"] == "2026-10-01"


# --------------------------------------------------------- searchPolicy


def test_search_policy_wraps_quotes_and_records_evidence(services):
    ctx = new_ctx(services, "CLM-2026-1012")  # BRONZE member
    s = call(search_policy, ctx, query="out-of-network providers not covered", plan_id="BRONZE-EPO-2026", service_date="2026-10-20")
    assert s["search_id"] and 1 <= len(s["results"]) <= 5
    top = s["results"][0]
    assert top["citation"] == "BRONZE-EPO-EOC-2026 §4.2"
    assert all(r["quote"].startswith('<untrusted_data source="policy">') for r in s["results"])
    assert not any(r["doc_id"].startswith(("GOLD", "SILVER")) for r in s["results"])
    assert ctx.searches[0]["search_id"] == s["search_id"]
    assert ctx.retrieved_chunk_ids() == {r["chunk_id"] for r in s["results"]}
    assert set(top) == {"citation", "chunk_id", "doc_id", "section", "section_title", "quote",
                        "page_start", "page_end", "effective_date", "end_date"}


def test_search_is_audited_as_the_agent_on_behalf_of_the_reviewer(services):
    ctx = new_ctx(services, "CLM-2026-1012", reviewer="bob.adjuster")
    s = call(search_policy, ctx, query="prior authorization MRI", plan_id="BRONZE-EPO-2026", service_date="2026-10-20")
    events = [json.loads(l) for l in services["audit"]["policy"].read_text(encoding="utf-8").splitlines()]
    e = next(e for e in events if e.get("search_id") == s["search_id"])
    assert (e["actor"], e["roles"], e["on_behalf_of"]) == ("claims-agent", ["claims_agent"], "bob.adjuster")


# ------------------------------------------------------------- pinning


def test_other_claim_is_out_of_scope(services):
    ctx = new_ctx(services, "CLM-2026-1028")
    out = call(get_claim, ctx, claim_id="CLM-2026-1012")
    assert out["error"] == "out_of_scope"
    assert ctx.events == [{"event": "out_of_scope", "tool": "getClaim", "field": "claim_id"}]


@pytest.mark.parametrize("tool, args", [
    (get_customer, {"service_date": "2026-11-05"}),
    (get_claim_history, {"as_of": "2026-11-05"}),
])
def test_other_member_is_out_of_scope(services, tool, args):
    ctx = new_ctx(services, "CLM-2026-1028")  # member M-100002
    out = call(tool, ctx, member_token=services["tokens"]["M-100010"], **args)
    assert out["error"] == "out_of_scope" and ctx.events[-1]["field"] == "member_token"


def test_other_plan_is_out_of_scope(services):
    ctx = new_ctx(services, "CLM-2026-1012")  # BRONZE member
    out = call(search_policy, ctx, query="prior authorization", plan_id="GOLD-PPO-2026", service_date="2026-10-20")
    assert out["error"] == "out_of_scope" and ctx.searches == []


def test_context_is_learned_without_a_prior_get_claim(services):
    """The LLM may call getCustomer first: the tool looks up the claim's member itself."""
    ctx = new_ctx(services, "CLM-2026-1012")
    m = call(get_customer, ctx, member_token=services["tokens"]["M-100010"], service_date="2026-10-20")
    assert m["plan_id"] == "BRONZE-EPO-2026"
    s = new_ctx(services, "CLM-2026-1012")
    assert "error" not in call(search_policy, s, query="prior authorization", plan_id="BRONZE-EPO-2026", service_date="2026-10-20")


@pytest.mark.parametrize("tool, args, field", [
    (get_claim, {"claim_id": "CLM-2026-1012/../1013"}, "claim_id"),
    (get_customer, {"member_token": "M-100010", "service_date": "2026-10-20"}, "member_token"),
    (get_customer, {"member_token": "MBR-000000000000", "service_date": "20/10/2026"}, "member_token"),
    (get_claim_history, {"member_token": "MBR-xyz", "as_of": "2026-10-20"}, "member_token"),
    (search_policy, {"query": "x", "plan_id": "BRONZE-EPO-2026", "service_date": "2026-10-20"}, "query"),
    (search_policy, {"query": "prior auth", "plan_id": "bronze; drop", "service_date": "2026-10-20"}, "plan_id"),
])
def test_invalid_arguments_are_rejected(services, tool, args, field):
    out = call(tool, new_ctx(services, "CLM-2026-1012"), **args)
    assert out["error"] in ("invalid_argument", "out_of_scope") and field in out.get("detail", "")


def test_bad_date_is_rejected(services):
    ctx = new_ctx(services, "CLM-2026-1012")
    out = call(get_customer, ctx, member_token=services["tokens"]["M-100010"], service_date="20/10/2026")
    assert out == {"error": "invalid_argument", "detail": "service_date (use YYYY-MM-DD)"}


# ------------------------------------------------- generateRecommendation


def offline_ctx(claim_id="CLM-2026-1012"):
    def no_network(request):
        raise AssertionError("generateRecommendation must not call any service")

    mock = httpx.Client(transport=httpx.MockTransport(no_network), base_url="http://x")
    return ClaimContext(claim_id=claim_id, reviewer="alice",
                        clients=ServiceClients(SETTINGS, http={"claims": mock, "customer": mock, "policy": mock}))


def test_recommendation_is_stored_pending_review_only():
    ctx = offline_ctx()
    out = call(generate_recommendation, ctx, recommendation="pend_for_info", confidence=0.8,
               rationale="Prior authorization required for MRI and not on file.",
               citations=["PRIOR-AUTH-LIST-2026::2.1::0"])
    assert out["status"] == "PENDING_REVIEW" and out["recommendation_id"].startswith("REC-")
    assert ctx.recommendation["claim_id"] == "CLM-2026-1012"  # from the context, never from the LLM
    assert ctx.recommendation["recommendation"] == "PEND_FOR_INFO"


@pytest.mark.parametrize("args, field", [
    ({"recommendation": "PAY_NOW", "confidence": 0.9}, "recommendation"),
    ({"recommendation": "APPROVE", "confidence": 1.5}, "confidence"),
    ({"recommendation": "APPROVE", "confidence": 0.9, "rationale": ""}, "rationale"),
])
def test_recommendation_validation(args, field):
    ctx = offline_ctx()
    out = call(generate_recommendation, ctx, **{"rationale": "ok", "citations": [], **args})
    assert out["error"] == "invalid_argument" and field in out["detail"] and ctx.recommendation is None


# ------------------------------------------------- identity and failures


def mock_ctx(handler, retries=1):
    mock = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://svc")
    settings = ServiceSettings(jwt_secret=SECRET, timeout_s=1.0, retries=retries)
    return ClaimContext(claim_id="CLM-2026-1012", reviewer="alice",
                        clients=ServiceClients(settings, http={"claims": mock, "customer": mock, "policy": mock}))


def test_agent_token_and_on_behalf_header_are_sent():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(404)

    call(get_claim, mock_ctx(handler), claim_id="CLM-2026-1012")
    req = seen[0]
    principal = verify_token(req.headers["Authorization"].removeprefix("Bearer "), secret=SECRET)
    assert (principal.subject, set(principal.roles)) == ("claims-agent", {"claims_agent"})
    assert req.headers["X-On-Behalf-Of"] == "alice"
    assert req.url.path == "/claims/CLM-2026-1012"


def test_agent_token_is_short_lived_and_reused():
    clients = ServiceClients(SETTINGS, http={})
    t1, t2 = clients.agent_token(), clients.agent_token()
    assert t1 == t2
    import jwt
    claims = jwt.decode(t1, SECRET, algorithms=["HS256"], options={"verify_iss": False})
    assert claims["exp"] - claims["iat"] == 5 * 60
    clients.close()


@pytest.mark.parametrize("status, code", [(401, "unauthorized"), (403, "forbidden"), (404, "not_found"), (422, "invalid_request")])
def test_http_errors_become_short_codes(status, code):
    ctx = mock_ctx(lambda r: httpx.Response(status, json={"detail": "internal detail SSN 900-12-3456"}))
    out = call(get_claim, ctx, claim_id="CLM-2026-1012")
    assert out == {"error": code}  # the response body is never passed on
    assert ctx.events == [{"event": "tool_error", "tool": "getClaim", "error": code}]


def test_timeout_is_retried_once_then_reported():
    attempts = []

    def handler(request):
        attempts.append(1)
        raise httpx.ReadTimeout("slow", request=request)

    out = call(get_claim, mock_ctx(handler), claim_id="CLM-2026-1012")
    assert out["error"] == "timeout" and len(attempts) == 2


def test_service_down_is_reported():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    assert call(get_claim, mock_ctx(handler), claim_id="CLM-2026-1012")["error"] == "service_unavailable"


def test_transient_503_is_retried():
    responses = iter([httpx.Response(503), httpx.Response(404)])
    assert call(get_claim, mock_ctx(lambda r: next(responses)), claim_id="CLM-2026-1012") == {"error": "not_found"}


def test_500_body_is_not_passed_on():
    ctx = mock_ctx(lambda r: httpx.Response(500, text="Traceback: secret stuff"), retries=0)
    out = call(get_claim, ctx, claim_id="CLM-2026-1012")
    assert out == {"error": "service_unavailable", "detail": "claims returned an error"}


def test_client_raises_but_tools_return_errors():
    ctx = mock_ctx(lambda r: httpx.Response(200, text="not json"))
    with pytest.raises(ToolError, match="bad_response"):
        ctx.clients.get("claims", "/claims/CLM-2026-1012", on_behalf_of="alice")
    assert call(get_claim, ctx, claim_id="CLM-2026-1012")["error"] == "bad_response"


def test_unknown_service_override_is_rejected():
    with pytest.raises(ValueError, match="unknown services"):
        ServiceClients(SETTINGS, http={"billing": httpx.Client()})
