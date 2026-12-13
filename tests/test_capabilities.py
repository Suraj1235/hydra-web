from hydra_aci.capabilities import (
    namespace_from_target,
    plan_route,
    tool_to_capability,
    tools_to_capabilities,
)


def test_tools_to_capabilities_normalizes_structured_and_browser_tools():
    tools = [
        {
            "name": "listProducts",
            "description": "List products",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "meta": {
                "action": "api_call",
                "method": "GET",
                "url": "https://shop.example/api/products?token=secret",
            },
        },
        {
            "name": "clickBuy",
            "description": "Click buy",
            "parameters": {
                "type": "object",
                "properties": {"quantity": {"type": "integer"}},
                "required": ["quantity"],
            },
            "meta": {
                "action": "click",
                "target_name": "Buy",
                "verifier": {"type": "postcondition", "checks": ["url_hash_equals"]},
            },
        },
    ]

    capabilities = tools_to_capabilities(tools, namespace="shop_example")

    assert [cap["source_type"] for cap in capabilities] == ["api", "browser_dom"]
    assert [cap["side_effect"] for cap in capabilities] == ["read", "browser_mutation"]
    assert capabilities[0]["name"] == "shop_example__listProducts"
    assert capabilities[0]["tool_name"] == "listProducts"
    assert capabilities[0]["meta"]["url_hash"]
    assert "token=secret" not in str(capabilities[0])
    assert capabilities[1]["verifier"]["checks"] == ["url_hash_equals"]


def test_plan_route_prefers_structured_capabilities_before_browser_actions():
    capabilities = tools_to_capabilities(
        [
            {
                "name": "clickSearch",
                "description": "Click search",
                "parameters": {},
                "meta": {
                    "action": "click",
                    "target_name": "Search",
                    "verifier": {"type": "postcondition", "checks": ["text_hash_changed"]},
                },
            },
            {
                "name": "searchProducts",
                "description": "Search product API",
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
                "meta": {"action": "api_call", "method": "GET", "url": "https://x/api/search"},
            },
        ],
        namespace="shop",
    )

    route_plan = plan_route(capabilities, goal="search products")

    assert route_plan["route"]["tool_name"] == "searchProducts"
    assert [cap["tool_name"] for cap in route_plan["ordered_capabilities"]][:2] == [
        "searchProducts",
        "clickSearch",
    ]


def test_plan_route_relevance_gates_source_priority() -> None:
    capabilities = [
        {
            "id": "cap_irrelevant_mcp",
            "name": "account__delete_account",
            "namespace": "account",
            "description": "Delete an account permanently",
            "input_schema": {"type": "object", "properties": {}},
            "output_schema": None,
            "source_type": "mcp",
            "auth_required": False,
            "side_effect": "read",
            "confidence": 0.99,
            "verifier": {"type": "none", "checks": []},
            "fallback_chain": [],
            "redaction_policy": {},
            "tool_name": "delete_account",
            "meta": {},
        },
        {
            "id": "cap_relevant_xhr",
            "name": "shop__search_products",
            "namespace": "shop",
            "description": "Search products from the observed catalog endpoint",
            "input_schema": {"type": "object", "properties": {}},
            "output_schema": None,
            "source_type": "observed_xhr",
            "auth_required": False,
            "side_effect": "read",
            "confidence": 0.61,
            "verifier": {"type": "schema", "checks": ["results"]},
            "fallback_chain": [],
            "redaction_policy": {},
            "tool_name": "search_products",
            "meta": {},
        },
    ]

    route_plan = plan_route(capabilities, goal="search products")

    assert route_plan["route"]["id"] == "cap_relevant_xhr"
    assert route_plan["fallback_reasons"] == [
        {"capability_id": "cap_irrelevant_mcp", "reason": "low_relevance"}
    ]


def test_plan_route_keeps_browser_as_fallback_when_structured_route_is_sufficient() -> None:
    capabilities = tools_to_capabilities(
        [
            {
                "name": "submitContact",
                "description": "Submit contact request",
                "parameters": {},
                "meta": {
                    "action": "api_call",
                    "method": "POST",
                    "url": "https://example.com/api/contact",
                    "verifier": {"type": "schema", "checks": ["status"]},
                },
            },
            {
                "name": "clickSubmitContactForm",
                "description": "Submit contact form",
                "parameters": {},
                "meta": {
                    "action": "click",
                    "target_name": "Submit",
                    "verifier": {"type": "postcondition", "checks": ["changed"]},
                },
            },
        ],
        namespace="contact",
    )

    route_plan = plan_route(capabilities, goal="submit contact form")

    assert route_plan["route"]["tool_name"] == "submitContact"
    assert route_plan["ordered_capabilities"][-1]["source_type"] == "browser_dom"


def test_route_plan_respects_full_structured_first_priority_table():
    source_types = [
        "browser_dom",
        "route_transition",
        "download",
        "html_link",
        "html_form",
        "observed_xhr",
        "sitemap",
        "json_ld",
        "embedded_next",
        "llms_txt",
        "ai_plugin_manifest",
        "graphql",
        "openapi",
        "mcp",
    ]
    capabilities = [
        {
            "id": f"cap_{source_type}",
            "name": f"shop__{source_type}",
            "namespace": "shop",
            "description": source_type,
            "input_schema": {"type": "object", "properties": {}, "required": []},
            "output_schema": None,
            "source_type": source_type,
            "auth_required": False,
            "side_effect": "read",
            "confidence": 0.8,
            "verifier": {"type": "none", "checks": []},
            "fallback_chain": [],
            "redaction_policy": {},
            "tool_name": source_type,
            "meta": {},
        }
        for source_type in source_types
    ]

    route_plan = plan_route(capabilities)

    assert [cap["source_type"] for cap in route_plan["ordered_capabilities"]] == [
        "mcp",
        "openapi",
        "graphql",
        "ai_plugin_manifest",
        "llms_txt",
        "embedded_next",
        "json_ld",
        "sitemap",
        "observed_xhr",
        "html_form",
        "html_link",
        "download",
        "route_transition",
        "browser_dom",
    ]


def test_namespace_from_target_is_stable_and_safe():
    assert namespace_from_target("https://Example.com/products?q=secret") == "example.com_products"


def test_verified_workflow_capability_outranks_regular_capabilities_in_route_plan():
    regular_capability = {
        "id": "cap_mcp_search",
        "name": "shop__mcp_search",
        "namespace": "shop",
        "description": "Search via MCP",
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "output_schema": None,
        "source_type": "mcp",
        "auth_required": False,
        "side_effect": "read",
        "confidence": 0.95,
        "verifier": {"type": "none", "checks": []},
        "fallback_chain": [],
        "redaction_policy": {},
        "tool_name": "mcp_search",
        "meta": {},
    }
    workflow_capability = {
        "id": "cap_workflow_wf_search",
        "name": "shop__workflow_wf_search",
        "namespace": "shop",
        "description": "Verified workflow wf_search",
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "output_schema": None,
        "source_type": "verified_workflow",
        "auth_required": False,
        "side_effect": "read",
        "confidence": 0.99,
        "verifier": {"type": "workflow_verified", "checks": ["logged_in", "results_visible"]},
        "fallback_chain": [],
        "redaction_policy": {},
        "tool_name": "workflow_wf_search",
        "meta": {"workflow_id": "wf_search", "steps": [{"capability_id": "cap_v1"}]},
    }

    route_plan = plan_route([regular_capability, workflow_capability])

    assert route_plan["route"]["source_type"] == "verified_workflow"
    assert route_plan["route"]["tool_name"] == "workflow_wf_search"


def test_capability_id_is_stable_across_refresh_when_surface_unchanged():
    tool = {
        "name": "submit_form_login",
        "description": "Form discovered from the accessibility tree.",
        "parameters": {
            "type": "object",
            "properties": {
                "username": {"type": "string", "description": "Value for the username field."},
                "password": {"type": "string", "description": "Value for the password field."},
            },
            "required": ["username", "password"],
        },
        "meta": {
            "action": "submit_form",
            "source_head": "H2",
            "source_type": "html_form",
            "source_ref": "axtree_form",
            "role": "form",
            "side_effect_class": "browser_mutation",
            "confidence": 0.62,
            "identity": {
                "kind": "html_form",
                "button_name_hash": "deadbeef",
                "button_name_length": 5,
                "fields": [
                    {
                        "param": "username",
                        "role": "textbox",
                        "name_hash": "aaa111",
                        "name_length": 8,
                        "placeholder_hash": "bbb222",
                    },
                    {
                        "param": "password",
                        "role": "textbox",
                        "name_hash": "ccc333",
                        "name_length": 8,
                        "placeholder_hash": "ddd444",
                    },
                ],
                "content_fingerprint": "fingerprint123",
            },
        },
    }

    cap1 = tool_to_capability(tool, namespace="shop_example")
    cap2 = tool_to_capability(tool, namespace="shop_example")

    assert cap1.id == cap2.id
    assert cap1.meta.get("identity") == cap2.meta.get("identity")
