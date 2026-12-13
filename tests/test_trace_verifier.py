from hydra_aci.verifier import TraceVerifier


def test_verifier_coverage_reports_supported_sources_heads_and_operations():
    coverage = TraceVerifier().coverage()

    assert coverage["target_ratio"] == 0.9
    assert coverage["coverage_ratio"] >= 0.9
    assert coverage["meets_target"] is True
    assert {"H1", "H2", "H3", "H4", "H5", "H8"}.issubset(set(coverage["covered_heads"]))
    assert {
        "openapi",
        "mcp",
        "embedded_app_data",
        "observed_xhr",
        "browser_action",
        "replay_trace",
    }.issubset(set(coverage["covered_sources"]))
    assert {
        "extract_content",
        "semantic_extract",
        "static_data_query",
        "api_call",
        "mcp_call",
        "screenshot",
        "pdf",
        "browser_action.postconditions",
    }.issubset(set(coverage["covered_operations"]))
    assert "browser_action.unannotated" in coverage["uncovered_operations"]


def test_verifier_passes_extract_content_with_non_empty_content():
    result = TraceVerifier().verify([{
        "tool": "extract",
        "action": "extract_content",
        "status": "success",
        "result": {"success": True, "content": "Hydra can read this page."},
    }])

    assert result.status == "passed"
    assert result.passed is True
    assert result.evidence == ["extract_content.content"]


def test_verifier_leaves_action_only_trace_unverified():
    result = TraceVerifier().verify([{
        "tool": "click_submit",
        "action": "click",
        "status": "success",
        "result": {"success": True, "details": "Clicked Submit"},
    }])

    assert result.status == "unverified"
    assert result.passed is None
    assert "no deterministic evidence" in result.reason


def test_verifier_passes_browser_action_with_url_change_evidence():
    result = TraceVerifier().verify([{
        "tool": "click_checkout",
        "action": "click",
        "status": "success",
        "result": {
            "success": True,
            "details": "Clicked Checkout",
            "post_action_evidence": {
                "url_changed": True,
                "before_url": "https://shop.example.com/cart",
                "after_url": "https://shop.example.com/checkout",
            },
        },
    }])

    assert result.status == "passed"
    assert result.passed is True
    assert result.evidence == ["browser_action.url_changed"]


def test_verifier_rejects_browser_action_with_false_url_change_evidence():
    result = TraceVerifier().verify([{
        "tool": "click_submit",
        "action": "click",
        "status": "success",
        "result": {
            "success": True,
            "details": "Clicked Submit",
            "post_action_evidence": {
                "url_changed": False,
                "before_url": "https://app.example.com/form",
                "after_url": "https://app.example.com/form",
            },
        },
    }])

    assert result.status == "unverified"
    assert result.passed is None


def test_verifier_passes_browser_action_with_visible_text_change_evidence():
    result = TraceVerifier().verify([{
        "tool": "click_submit",
        "action": "click",
        "status": "success",
        "result": {
            "success": True,
            "details": "Clicked Submit",
            "post_action_evidence": {
                "visible_text_changed": True,
                "before_text_hash": "a" * 64,
                "after_text_hash": "b" * 64,
                "before_text_length": 24,
                "after_text_length": 48,
            },
        },
    }])

    assert result.status == "passed"
    assert result.passed is True
    assert result.evidence == ["browser_action.visible_text_changed"]


def test_verifier_rejects_visible_text_change_evidence_when_hashes_match():
    result = TraceVerifier().verify([{
        "tool": "click_submit",
        "action": "click",
        "status": "success",
        "result": {
            "success": True,
            "details": "Clicked Submit",
            "post_action_evidence": {
                "visible_text_changed": True,
                "before_text_hash": "a" * 64,
                "after_text_hash": "a" * 64,
                "before_text_length": 24,
                "after_text_length": 24,
            },
        },
    }])

    assert result.status == "unverified"
    assert result.passed is None


def test_verifier_passes_browser_action_with_postcondition_evidence():
    result = TraceVerifier().verify([{
        "tool": "scroll_page",
        "action": "scroll",
        "status": "success",
        "result": {
            "success": True,
            "details": "Viewport scrolled",
            "post_action_evidence": {
                "postconditions": {
                    "status": "passed",
                    "checks": [{
                        "type": "selector_exists",
                        "passed": True,
                        "selector_hash": "c" * 64,
                        "selector_length": 7,
                    }],
                },
            },
        },
    }])

    assert result.status == "passed"
    assert result.passed is True
    assert result.evidence == ["browser_action.postconditions"]


def test_verifier_rejects_failed_postcondition_evidence():
    result = TraceVerifier().verify([{
        "tool": "scroll_page",
        "action": "scroll",
        "status": "success",
        "result": {
            "success": True,
            "details": "Viewport scrolled",
            "post_action_evidence": {
                "postconditions": {
                    "status": "failed",
                    "checks": [{
                        "type": "selector_exists",
                        "passed": False,
                        "selector_hash": "c" * 64,
                        "selector_length": 7,
                    }],
                },
            },
        },
    }])

    assert result.status == "unverified"
    assert result.passed is None


def test_verifier_fails_when_trace_entry_failed():
    result = TraceVerifier().verify([{
        "tool": "click_submit",
        "action": "click",
        "status": "failed",
        "result": {"success": False, "error": "missing"},
    }])

    assert result.status == "failed"
    assert result.passed is False
    assert "failed" in result.reason


def test_verifier_passes_static_data_path_lookup():
    result = TraceVerifier().verify([{
        "tool": "app_data_product",
        "action": "static_data_query",
        "status": "success",
        "result": {
            "success": True,
            "details": "Static app data path resolved",
            "path": "props.pageProps.product.name",
            "data": "Hydra Stand",
        },
    }])

    assert result.status == "passed"
    assert result.passed is True
    assert result.evidence == ["static_data_query.path"]


def test_verifier_rejects_semantic_extract_when_every_value_not_found():
    result = TraceVerifier().verify([{
        "tool": "semantic_extract",
        "action": "semantic_extract",
        "status": "success",
        "result": {
            "success": True,
            "extracted_data": {"price": "Not found", "title": ""},
        },
    }])

    assert result.status == "unverified"
    assert result.passed is None


def test_verifier_honors_explicit_failed_verification_marker():
    result = TraceVerifier().verify([{
        "tool": "api_update",
        "action": "api_call",
        "status": "success",
        "result": {
            "success": True,
            "status_code": 200,
            "verification": {"status": "failed", "reason": "order not created"},
        },
    }])

    assert result.status == "failed"
    assert result.passed is False
    assert result.reason == "order not created"
