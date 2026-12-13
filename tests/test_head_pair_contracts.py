import pytest

from hydra_aci.capabilities import tools_to_capabilities
from hydra_aci.contracts import ContractViolation, validate_head_pair_contract
from hydra_aci.heads.head4_schema import SchemaEngine
from hydra_aci.heads.head6_vault import SecurityVault, SecretScopeError
from hydra_aci.kernel import OrchestrationKernel, SessionState


CANARY = "HYDRA_CONTRACT_CANARY_SECRET"


def _capability_from_tool(tool, namespace="example.com"):
    return tools_to_capabilities([tool], namespace=namespace)[0]


def test_head_pair_contract_h1_to_h4_structured_shape_and_redaction():
    tool = {
        "name": "api_get_user",
        "description": "Fetch user",
        "parameters": {
            "type": "object",
            "properties": {"authorization": {"type": "string"}},
            "required": ["authorization"],
        },
        "meta": {
            "action": "api_call",
            "source_head": "H1",
            "source_type": "openapi",
            "method": "GET",
            "url": "https://example.com/api/user?token=" + CANARY,
            "header_params": ["authorization"],
        },
    }

    SchemaEngine._stamp_structured_tool_metadata(tool)
    capability = _capability_from_tool(tool)
    report = validate_head_pair_contract("H1", "H4", capability)

    assert report["pair"] == "H1->H4"
    assert report["outcome"] == "passed"
    assert capability["source_type"] == "openapi"
    assert capability["redaction_policy"]["sensitive_input_fields"] == ["authorization"]
    assert CANARY not in str(report)
    assert CANARY not in str(capability)


def test_head_pair_contract_h2_to_h4_dom_identity_without_selector_leak():
    tool = {
        "name": "input_email",
        "description": "Fill email",
        "parameters": {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
        },
        "meta": {
            "action": "type",
            "source_head": "H2",
            "source_type": "html_form",
            "selector": f"input[name='{CANARY}']",
            "identity": {"selector_hash": "abc123", "selector_length": 24},
        },
    }

    capability = _capability_from_tool(tool)
    report = validate_head_pair_contract("H2", "H4", capability)

    assert report["outcome"] == "passed"
    assert capability["source_type"] == "html_form"
    assert capability["meta"]["identity"]["selector_hash"] == "abc123"
    assert "selector" not in capability["meta"]
    assert CANARY not in str(report)
    assert CANARY not in str(capability)


def test_head_pair_contract_h3_to_h4_observed_xhr_redacts_query_secret():
    tool = {
        "name": "api_get_search",
        "description": "Observed endpoint",
        "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
        "meta": {
            "action": "api_call",
            "source_head": "H3",
            "source_type": "observed_xhr",
            "method": "GET",
            "url": "https://example.com/search?api_key=" + CANARY,
            "query_params": ["q"],
            "response_schema": {"type": "object"},
        },
    }

    SchemaEngine._stamp_structured_tool_metadata(tool)
    capability = _capability_from_tool(tool)
    report = validate_head_pair_contract("H3", "H4", capability)

    assert report["outcome"] == "passed"
    assert capability["source_type"] == "observed_xhr"
    assert capability["meta"]["identity"]["endpoint_hash"]
    assert "url" not in capability["meta"]
    assert CANARY not in str(report)
    assert CANARY not in str(capability)


def test_head_pair_contract_h5_to_h3_rejects_raw_headers_and_accepts_summary():
    raw_event = {
        "runtime": "chromium",
        "url": "https://example.com/api",
        "headers": {"Cookie": "session=" + CANARY},
    }

    with pytest.raises(ContractViolation):
        validate_head_pair_contract("H5", "H3", raw_event)

    summary = {
        "runtime": "chromium",
        "method": "GET",
        "path_hash": "pathhash",
        "header_names": ["Cookie"],
        "redacted": True,
    }
    report = validate_head_pair_contract("H5", "H3", summary)

    assert report["outcome"] == "passed"
    assert CANARY not in str(report)


@pytest.mark.asyncio
async def test_head_pair_contract_h7_to_kernel_challenge_uses_fsm_transition():
    kernel = OrchestrationKernel()
    session_id = "session-123"
    kernel.sessions[session_id] = {"state": SessionState.DISCOVERING, "history": []}
    event = {"challenge": "turnstile", "outcome": "blocked", "redacted": True}

    await kernel.transition_state(session_id, SessionState.TEARDOWN)
    report = validate_head_pair_contract(
        "H7",
        "kernel",
        event,
        kernel_state=kernel.sessions[session_id]["state"].value,
    )

    assert report["outcome"] == "passed"
    assert report["kernel_state"] == "teardown"


def test_head_pair_contract_h8_to_sdk_memory_summary_is_bounded_and_redacted():
    memory_summary = {
        "auth_patterns": 1,
        "verified_workflows": 1,
        "crawl_maps": 1,
        "drift_fingerprints": 1,
        "id_maps": 1,
        "secret": CANARY,
    }

    with pytest.raises(ContractViolation):
        validate_head_pair_contract("H8", "SDK", memory_summary)

    safe_summary = {
        "auth_patterns": 1,
        "verified_workflows": 1,
        "crawl_maps": 1,
        "drift_fingerprints": 1,
        "id_maps": 1,
        "redacted": True,
    }
    report = validate_head_pair_contract("H8", "SDK", safe_summary)

    assert report["outcome"] == "passed"


def test_head_pair_contract_h6_to_executor_signer_is_domain_locked_and_redacted(tmp_path):
    vault = SecurityVault(storage_path=str(tmp_path / "vault.json"))
    vault.set_secret(
        "session_cookie",
        "session=" + CANARY,
        domain="example.com",
        scope={"placement": "cookie"},
    )

    def callback(signer):
        headers = signer.sign_headers("https://example.com/api")
        with pytest.raises(SecretScopeError):
            signer.sign_headers("https://evil.example.net/api")
        return {
            "headers": signer.redact(headers),
            "signer": signer.redacted_metadata(),
            "redacted": True,
        }

    artifact = vault.use_credentials({"url": "https://example.com/api"}, callback)
    report = validate_head_pair_contract("H6", "executor", artifact)

    assert artifact["headers"]["Cookie"] == "[REDACTED]"
    assert report["outcome"] == "passed"
    assert CANARY not in str(artifact)
    assert CANARY not in str(report)
