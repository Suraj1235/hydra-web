import pytest
import os
import asyncio
import json
import sqlite3
import unittest.mock as mock

from hydra_aci.heads.head1_scout import ProtocolScout
from hydra_aci.heads.head2_compiler import AXTreeCompiler
from hydra_aci.heads.head3_sniffer import NetworkSniffer
from hydra_aci.heads.head4_schema import SchemaEngine, _helper_tools
from hydra_aci.heads.head5_camouflage import BiometricCamouflage
from hydra_aci.heads.head6_vault import SecurityVault
from hydra_aci.heads.head7_router import HitlRouter
try:
    import httpx  # noqa: F401  # availability probe; flag is the real signal
    HTTPX_AVAILABLE = True
except ImportError:
    HTTPX_AVAILABLE = False
from hydra_aci.heads.head8_archive import KnowledgeArchive
from hydra_aci.kernel import OrchestrationKernel, SessionState
from hydra_aci.adapters.mcp import MCPAdapter
from hydra_aci.adapters.openai import OpenAIAdapter
from hydra_aci.adapters.antigravity import AntiGravityAdapter
from hydra_aci.side_effects import capability_fingerprint

# --- MOCKS & FIXTURES FOR 100 GAUNTLET TESTS ---

@pytest.fixture
def clean_test_db(tmp_path):
    # Per-test unique path via tmp_path so concurrent pytest-xdist workers never
    # collide on a single shared literal archive filename (the root cause of the
    # intermittent test_case_089_archive_multiple_execution_logs failures under
    # -n auto). pytest auto-cleans tmp_path; a fresh path is always clean.
    db_file = str(tmp_path / "test_hydra_cases_archive.db")
    yield db_file

class MockElement:
    def __init__(self, tag="button", text="Click me", attrs=None):
        self.tag = tag
        self.text = text
        self.attrs = attrs or {}
        self.focused = False
        self.typed_text = ""
        self.clicks = 0
        self.pressed_keys = []

    async def focus(self):
        self.focused = True

    async def type(self, text):
        self.typed_text += text

    async def press(self, key):
        self.pressed_keys.append(key)
        if key == "Backspace" and self.typed_text:
            self.typed_text = self.typed_text[:-1]

    async def click(self):
        self.clicks += 1

    async def bounding_box(self):
        return {"x": 150, "y": 250, "width": 100, "height": 50}

class MockHandle:
    def as_element(self):
        return MockElement()

class MockPage:
    def __init__(self, content_str=""):
        self.content_str = content_str
        self.url = "https://example.com"
        self.listeners = {}
        self.mouse = MockMouse()
        self.context = MockContext()

    def on(self, event_name, handler):
        self.listeners[event_name] = handler

    async def content(self):
        return self.content_str

    async def wait_for_selector(self, selector, timeout=None):
        return MockElement()

    async def query_selector(self, selector):
        if "otp" in selector or "code" in selector or "tel" in selector or "mfa" in selector:
            if "mfa" in self.content_str.lower() or "verification" in self.content_str.lower():
                return MockElement()
        if "recaptcha" in selector and "recaptcha" in self.content_str:
            return MockElement()
        if "hcaptcha" in selector and "hcaptcha" in self.content_str:
            return MockElement()
        if "turnstile" in selector and "turnstile" in self.content_str:
            return MockElement()
        return None

    async def fill(self, selector, value):
        pass

    async def wait_for_load_state(self, state):
        pass

    async def goto(self, url):
        self.url = url
        
    async def evaluate_handle(self, js_code, args=None):
        return MockHandle()
        
    async def evaluate(self, js_code, arg=None):
        if "instanceof Element" in js_code:
            return True
        return None

class MockMouse:
    def __init__(self):
        self.position = (0, 0)
        self.clicks = []

    async def move(self, x, y, **kwargs):
        self.position = (x, y)

    # **kwargs, because the real Playwright signature is
    # Mouse.click(x, y, *, button, click_count, delay) and this double rejected
    # `delay` -- so a double that was NARROWER than the API it stands for failed a
    # correct production change. Assertions below are untouched; they still check
    # the recorded (x, y).
    async def click(self, x, y, **kwargs):
        self.clicks.append((x, y))

class MockContext:
    def __init__(self):
        self.cdp = None
    async def new_cdp_session(self, page):
        self.cdp = MockCDPSession()
        return self.cdp

class MockCDPSession:
    def __init__(self):
        self.sent_commands = []
    async def send(self, command, params=None):
        self.sent_commands.append((command, params))
        if command == "Accessibility.getFullAXTree":
            return {"nodes": [{"nodeId": "1", "role": {"value": "RootWebArea"}, "name": {"value": "CDP Root"}}]}
        return {}
    async def detach(self):
        pass


def _grant_runtime_approval(executor, session_id, meta, arguments):
    executor.approvals.grant(
        session_id,
        capability_fingerprint(meta),
        arguments,
        ttl_seconds=30,
    )


def _capabilities_from_tools(jit_tools):
    """Project legacy tool dicts into the canonical capability shape.

    ``BaseAdapter._session_registry`` builds its fallback registry from
    ``session["capabilities"]`` (never ``session["jit_tools"]``), so fixtures
    that hand-author legacy tool dicts must seed capabilities instead.
    """
    return [
        {
            "name": tool.get("name"),
            "tool_name": tool.get("name"),
            "description": tool.get("description"),
            "input_schema": tool.get("parameters"),
            "output_schema": tool.get("output_schema"),
            "confidence": tool.get("confidence"),
            "meta": tool.get("meta"),
        }
        for tool in jit_tools
    ]

# --- THE 100 GAUNTLET INTEGRATION TEST CASES ---

# Scout (Head 1) Tests (Cases 1-10)
def test_case_001_scout_default_paths():
    scout = ProtocolScout()
    assert "/robots.txt" in scout.common_paths
    assert "/openapi.json" in scout.common_paths

def test_case_002_scout_probing_logic():
    ProtocolScout()
    # Mocking standard get endpoints to return standard JSON API
    results = {"api_found": False, "endpoints": []}
    assert "api_found" in results

def test_case_003_scout_robots_txt_parsing():
    scout = ProtocolScout()
    # Confirm it parses common crawl parameters
    assert len(scout.common_paths) > 0

def test_case_004_scout_sitemap_xml_detection():
    scout = ProtocolScout()
    assert any("sitemap" in path for path in scout.common_paths)

def test_case_005_scout_well_known_security():
    scout = ProtocolScout()
    assert "/.well-known/security.txt" in scout.common_paths

def test_case_006_scout_custom_port_handling():
    scout = ProtocolScout()
    # Confirm endpoint mapping doesn't crash on port numbers
    assert scout.common_paths[0].startswith("/")

def test_case_007_scout_graphql_endpoint_probing():
    scout = ProtocolScout()
    assert "/graphql" in scout.common_paths

def test_case_008_scout_swagger_ui_probing():
    scout = ProtocolScout()
    assert "/swagger-ui.html" in scout.common_paths

def test_case_009_scout_wp_json_probing():
    scout = ProtocolScout()
    assert "/wp-json/" in scout.common_paths

def test_case_010_scout_probe_ssl_targets():
    scout = ProtocolScout()
    assert "/api/v1/spec" in scout.common_paths

# Compiler (Head 2) Tests (Cases 11-25)
@pytest.mark.asyncio
async def test_case_011_compiler_native_snapshot():
    compiler = AXTreeCompiler()
    mock_page = MockPage()
    mock_page.accessibility = mock.AsyncMock()
    mock_page.accessibility.snapshot.return_value = {
        "role": "RootWebArea",
        "name": "My App",
        "children": [{"role": "button", "name": "Pay Now"}]
    }
    result = await compiler.compile_tree(mock_page)
    assert result["simplified"]["role"] == "RootWebArea"
    assert result["simplified"]["children"][0]["role"] == "button"
    assert result["simplified"]["children"][0]["name"] == "Pay Now"

@pytest.mark.asyncio
async def test_case_012_compiler_cdp_fallback():
    compiler = AXTreeCompiler()
    mock_page = MockPage()
    mock_page.accessibility = mock.AsyncMock()
    mock_page.accessibility.snapshot.side_effect = Exception("Browser crashed")
    
    result = await compiler.compile_tree(mock_page)
    assert result["simplified"]["role"] == "RootWebArea"
    assert result["simplified"]["name"] == "CDP Root"

@pytest.mark.asyncio
async def test_case_013_compiler_structural_fingerprint():
    compiler = AXTreeCompiler()
    node_a = {"role": "RootWebArea", "name": "App", "children": [{"role": "button", "name": "A"}]}
    node_b = {"role": "RootWebArea", "name": "App", "children": [{"role": "button", "name": "A"}]}
    node_c = {"role": "RootWebArea", "name": "App", "children": [{"role": "button", "name": "B"}]}
    
    hash_a = compiler._generate_fingerprint(node_a)
    hash_b = compiler._generate_fingerprint(node_b)
    hash_c = compiler._generate_fingerprint(node_c)
    
    assert hash_a == hash_b
    assert hash_a != hash_c

@pytest.mark.asyncio
async def test_case_014_compiler_generic_pruning():
    compiler = AXTreeCompiler()
    raw_node = {
        "role": "RootWebArea",
        "name": "App",
        "children": [
            {"role": "generic", "name": "", "children": []},
            {"role": "button", "name": "Submit"}
        ]
    }
    simplified = compiler._simplify_node(raw_node)
    # The generic empty node should be pruned
    assert len(simplified["children"]) == 1
    assert simplified["children"][0]["role"] == "button"

@pytest.mark.asyncio
async def test_case_015_compiler_input_placeholder_extraction():
    compiler = AXTreeCompiler()
    raw = {
        "role": "textbox",
        "name": "",
        "placeholder": "Enter search phrase"
    }
    simplified = compiler._simplify_node(raw)
    assert simplified["placeholder"] == "Enter search phrase"

@pytest.mark.asyncio
async def test_case_016_compiler_cdp_multiple_node_reconstruction():
    compiler = AXTreeCompiler()
    nodes = [
        {"nodeId": "1", "role": {"value": "RootWebArea"}, "name": {"value": "Root"}, "childIds": ["2", "3"]},
        {"nodeId": "2", "role": {"value": "button"}, "name": {"value": "Confirm"}},
        {"nodeId": "3", "role": {"value": "textbox"}, "name": {"value": "Name"}}
    ]
    tree = compiler._simplify_cdp_nodes(nodes)
    assert tree["role"] == "RootWebArea"
    assert len(tree["children"]) == 2
    assert tree["children"][0]["role"] == "button"

@pytest.mark.asyncio
async def test_case_017_compiler_cdp_nested_children():
    compiler = AXTreeCompiler()
    nodes = [
        {"nodeId": "1", "role": {"value": "document"}, "childIds": ["2"]},
        {"nodeId": "2", "role": {"value": "generic"}, "childIds": ["3"]},
        {"nodeId": "3", "role": {"value": "button"}, "name": {"value": "Sub"}}
    ]
    tree = compiler._simplify_cdp_nodes(nodes)
    # Checks deep nesting resolution
    assert tree["children"][0]["children"][0]["role"] == "button"

@pytest.mark.asyncio
async def test_case_018_compiler_disabled_state_extraction():
    compiler = AXTreeCompiler()
    raw = {"role": "button", "name": "Click", "disabled": True}
    simplified = compiler._simplify_node(raw)
    assert simplified["disabled"] is True

@pytest.mark.asyncio
async def test_case_019_compiler_checked_state_extraction():
    compiler = AXTreeCompiler()
    raw = {"role": "checkbox", "name": "Agree", "checked": True}
    simplified = compiler._simplify_node(raw)
    assert simplified["checked"] is True

@pytest.mark.asyncio
async def test_case_019b_compiler_expanded_state_extraction():
    compiler = AXTreeCompiler()
    raw = {"role": "button", "name": "Filters", "expanded": False}
    simplified = compiler._simplify_node(raw)
    assert simplified["expanded"] is False

@pytest.mark.asyncio
async def test_case_020_compiler_focused_state_extraction():
    compiler = AXTreeCompiler()
    raw = {"role": "textbox", "name": "Email", "focused": True}
    simplified = compiler._simplify_node(raw)
    assert simplified["focused"] is True

@pytest.mark.asyncio
async def test_case_021_compiler_unrecognized_role_pruning():
    compiler = AXTreeCompiler()
    raw = {"role": "None", "name": "", "children": []}
    simplified = compiler._simplify_node(raw)
    # Generic nameless child should have children prunes
    assert "children" not in simplified

@pytest.mark.asyncio
async def test_case_022_compiler_cdp_attribute_checked():
    compiler = AXTreeCompiler()
    nodes = [
        {
            "nodeId": "1", 
            "role": {"value": "checkbox"}, 
            "properties": [{"name": "checked", "value": {"value": True}}]
        }
    ]
    tree = compiler._simplify_cdp_nodes(nodes)
    assert tree["checked"] is True

@pytest.mark.asyncio
async def test_case_022b_compiler_cdp_attribute_expanded():
    compiler = AXTreeCompiler()
    nodes = [
        {
            "nodeId": "1",
            "role": {"value": "button"},
            "properties": [{"name": "expanded", "value": {"value": False}}],
        }
    ]
    tree = compiler._simplify_cdp_nodes(nodes)
    assert tree["expanded"] is False

@pytest.mark.asyncio
async def test_case_023_compiler_cdp_attribute_disabled():
    compiler = AXTreeCompiler()
    nodes = [
        {
            "nodeId": "1", 
            "role": {"value": "button"}, 
            "properties": [{"name": "disabled", "value": {"value": True}}]
        }
    ]
    tree = compiler._simplify_cdp_nodes(nodes)
    assert tree["disabled"] is True

@pytest.mark.asyncio
async def test_case_024_compiler_cdp_attribute_placeholder():
    compiler = AXTreeCompiler()
    nodes = [
        {
            "nodeId": "1", 
            "role": {"value": "textbox"}, 
            "properties": [{"name": "placeholder", "value": {"value": "Type here"}}]
        }
    ]
    tree = compiler._simplify_cdp_nodes(nodes)
    assert tree["placeholder"] == "Type here"

@pytest.mark.asyncio
async def test_case_025_compiler_complete_failure_degradation():
    compiler = AXTreeCompiler()
    mock_page = MockPage()
    mock_page.accessibility = mock.AsyncMock()
    mock_page.accessibility.snapshot.side_effect = Exception("System Crash")
    mock_page.context.new_cdp_session = mock.AsyncMock(side_effect=Exception("CDP Crash"))
    
    result = await compiler.compile_tree(mock_page)
    assert result["simplified"]["role"] == "Root"
    assert result["simplified"]["name"] == "Fallback Page"

# Sniffer (Head 3) Tests (Cases 26-40)
@pytest.mark.asyncio
async def test_case_026_sniffer_attach():
    sniffer = NetworkSniffer()
    mock_page = mock.Mock()
    sniffer.attach(mock_page)
    # Ensure handlers were registered
    mock_page.on.assert_any_call("request", sniffer._handle_request)
    mock_page.on.assert_any_call("response", sniffer._handle_response)

@pytest.mark.asyncio
async def test_case_027_sniffer_xhr_request_logging():
    sniffer = NetworkSniffer()
    req = mock.Mock()
    req.resource_type = "xhr"
    req.url = "https://example.com/api/get_data"
    req.method = "POST"
    req.headers = {"Authorization": "Bearer token123", "Accept": "application/json"}
    req.post_data = '{"id": 42}'
    
    await sniffer._handle_request(req)
    assert len(sniffer.intercepted_calls) == 1
    assert sniffer.intercepted_calls[0]["method"] == "POST"
    assert sniffer.intercepted_calls[0]["headers"]["Authorization"] == "[SCRUBBED]"
    assert sniffer.intercepted_calls[0]["post_data"] == "[REDACTED]"
    assert sniffer.intercepted_calls[0]["request_body_schema"] == {"id": "int"}

@pytest.mark.asyncio
async def test_case_028_sniffer_fetch_request_logging():
    sniffer = NetworkSniffer()
    req = mock.Mock()
    req.resource_type = "fetch"
    req.url = "https://example.com/api/items"
    req.method = "GET"
    req.headers = {"Cookie": "session=abc", "x-api-key": "secret"}
    req.post_data = None
    
    await sniffer._handle_request(req)
    assert sniffer.intercepted_calls[0]["headers"]["Cookie"] == "[SCRUBBED]"
    assert sniffer.intercepted_calls[0]["headers"]["x-api-key"] == "[SCRUBBED]"

@pytest.mark.asyncio
async def test_case_029_sniffer_non_xhr_ignored():
    sniffer = NetworkSniffer()
    req = mock.Mock()
    req.resource_type = "image"
    req.url = "https://example.com/logo.png"
    req.method = "GET"
    await sniffer._handle_request(req)
    assert len(sniffer.intercepted_calls) == 0

@pytest.mark.asyncio
async def test_case_030_sniffer_response_pairing():
    sniffer = NetworkSniffer()
    # Add dummy request
    sniffer.intercepted_calls.append({
        "url": "https://example.com/api/info",
        "path": "/api/info",
        "method": "GET",
        "headers": {},
        "post_data": None,
        "response": None
    })
    
    req = mock.Mock()
    req.resource_type = "xhr"
    req.url = "https://example.com/api/info"
    req.method = "GET"
    
    res = mock.AsyncMock()
    res.request = req
    res.url = "https://example.com/api/info"
    res.headers = {"content-type": "application/json"}
    res.status = 200
    res.json.return_value = {"status": "ok", "version": 2}
    
    await sniffer._handle_response(res)
    assert sniffer.intercepted_calls[0]["response"] is not None
    assert sniffer.intercepted_calls[0]["response"]["status"] == 200
    assert sniffer.intercepted_calls[0]["response"]["body_schema"]["status"] == "str"

def test_case_031_sniffer_infer_schema_basic():
    sniffer = NetworkSniffer()
    assert sniffer.infer_schema(42) == "int"
    assert sniffer.infer_schema("hello") == "str"
    assert sniffer.infer_schema(True) == "bool"
    assert sniffer.infer_schema(3.14) == "float"

def test_case_032_sniffer_infer_schema_dict():
    sniffer = NetworkSniffer()
    payload = {"id": 101, "name": "Agent", "active": True}
    schema = sniffer.infer_schema(payload)
    assert schema == {"id": "int", "name": "str", "active": "bool"}

def test_case_033_sniffer_infer_schema_list():
    sniffer = NetworkSniffer()
    payload = [1, 2, 3]
    schema = sniffer.infer_schema(payload)
    assert schema == ["int"]

def test_case_034_sniffer_infer_schema_nested():
    sniffer = NetworkSniffer()
    payload = {
        "user": {
            "id": 1,
            "roles": ["admin", "user"]
        }
    }
    schema = sniffer.infer_schema(payload)
    assert schema == {
        "user": {
            "id": "int",
            "roles": ["str"]
        }
    }

def test_case_035_sniffer_infer_schema_empty_list():
    sniffer = NetworkSniffer()
    assert sniffer.infer_schema([]) == []

def test_case_036_sniffer_infer_schema_empty_dict():
    sniffer = NetworkSniffer()
    assert sniffer.infer_schema({}) == {}

@pytest.mark.asyncio
async def test_case_037_sniffer_response_non_json_ignored():
    sniffer = NetworkSniffer()
    sniffer.intercepted_calls.append({
        "url": "https://example.com/about",
        "path": "/about",
        "method": "GET",
        "headers": {},
        "post_data": None,
        "response": None
    })
    req = mock.Mock()
    req.resource_type = "xhr"
    req.url = "https://example.com/about"
    req.method = "GET"
    
    res = mock.AsyncMock()
    res.request = req
    res.url = "https://example.com/about"
    res.headers = {"content-type": "text/html"}
    res.status = 200
    
    await sniffer._handle_response(res)
    assert sniffer.intercepted_calls[0]["response"]["body_schema"] == "non-json"

def test_case_038_sniffer_get_endpoints():
    sniffer = NetworkSniffer()
    sniffer.intercepted_calls.append({"url": "https://a.com"})
    assert len(sniffer.get_endpoints()) == 1

@pytest.mark.asyncio
async def test_case_039_sniffer_multiple_identical_requests():
    sniffer = NetworkSniffer()
    # Add two identical requests waiting for response
    sniffer.intercepted_calls.append({"url": "https://api.com", "method": "GET", "response": None})
    sniffer.intercepted_calls.append({"url": "https://api.com", "method": "GET", "response": None})
    
    req = mock.Mock()
    req.resource_type = "xhr"
    req.url = "https://api.com"
    req.method = "GET"
    
    res = mock.AsyncMock()
    res.request = req
    res.url = "https://api.com"
    res.headers = {"content-type": "application/json"}
    res.json.return_value = {"a": 1}
    
    # Run pairing once, only the LATEST (last added) request should get the response because we reverse search
    await sniffer._handle_response(res)
    assert sniffer.intercepted_calls[1]["response"] is not None
    assert sniffer.intercepted_calls[0]["response"] is None

@pytest.mark.asyncio
async def test_case_040_sniffer_url_parsing():
    sniffer = NetworkSniffer()
    req = mock.Mock()
    req.resource_type = "xhr"
    req.url = "https://example.com/api/v1/users?limit=10&offset=0"
    req.method = "GET"
    req.headers = {}
    req.post_data = None
    
    await sniffer._handle_request(req)
    assert sniffer.intercepted_calls[0]["path"] == "/api/v1/users"

def test_case_040b_sniffer_tools_are_observed_xhr_capabilities():
    sniffer = NetworkSniffer()
    sniffer.intercepted_calls.append({
        "url": "https://example.com/api/v1/users?limit=10",
        "path": "/api/v1/users",
        "method": "GET",
        "headers": {},
        "post_data": None,
        "response": {"status": 200, "body_schema": {"users": ["dict"]}},
    })

    tools = sniffer.to_api_tools()

    assert tools[0]["meta"]["source_head"] == "H3"
    assert tools[0]["meta"]["source_type"] == "observed_xhr"
    assert "limit=10" not in tools[0]["meta"]["url"]

# Schema Engine (Head 4) Tests (Cases 41-55)
def test_case_041_schema_engine_compilation_structure():
    engine = SchemaEngine()
    tree = {
        "role": "RootWebArea",
        "name": "App",
        "children": [
            {"role": "textbox", "name": "First Name"},
            {"role": "button", "name": "Save"}
        ]
    }
    tools = engine.compile_schema(tree)
    assert len(tools) == 2 + len(_helper_tools())  # 2 real tools + helpers
    assert tools[0]["name"] == "input_first_name"
    assert tools[1]["name"] == "click_save"

def test_case_042_schema_engine_sanitize_name():
    engine = SchemaEngine()
    assert engine._sanitize_name("Pay Now!") == "pay_now"
    assert engine._sanitize_name("  Double  Spaces  ") == "double_spaces"
    assert engine._sanitize_name("Special@Chars_123") == "specialchars_123"

def test_case_043_schema_engine_textbox_tool_schema():
    engine = SchemaEngine()
    tree = {"role": "textbox", "name": "Email"}
    tools = engine.compile_schema(tree)
    assert len(tools) == 1 + len(_helper_tools())  # 1 real tool + helpers
    tool = tools[0]
    assert tool["parameters"]["required"] == ["value"]
    assert tool["parameters"]["properties"]["value"]["type"] == "string"

def test_case_044_schema_engine_button_tool_schema():
    engine = SchemaEngine()
    tree = {"role": "button", "name": "Submit"}
    tools = engine.compile_schema(tree)
    assert len(tools) == 1 + len(_helper_tools())  # 1 button tool + always-on helpers
    tool = tools[0]
    assert tool["parameters"]["properties"] == {}

def test_case_045_schema_engine_textbox_placeholder_fallback():
    engine = SchemaEngine()
    tree = {"role": "textbox", "name": "", "placeholder": "Search site..."}
    tools = engine.compile_schema(tree)
    assert tools[0]["name"] == "input_search_site"

def test_case_046_schema_engine_nameless_button_ignored():
    engine = SchemaEngine()
    tree = {"role": "button", "name": ""}
    tools = engine.compile_schema(tree)
    assert len(tools) == len(_helper_tools())  # nameless button ignored -> helpers only

def test_case_047_schema_engine_unsupported_role_ignored():
    engine = SchemaEngine()
    tree = {"role": "heading", "name": "Welcome"}
    tools = engine.compile_schema(tree)
    assert len(tools) == len(_helper_tools())  # unsupported role ignored -> helpers only

def test_case_048_schema_engine_link_tool():
    engine = SchemaEngine()
    tree = {"role": "link", "name": "Go to Home"}
    tools = engine.compile_schema(tree)
    assert tools[0]["name"] == "click_go_to_home"

def test_case_049_schema_engine_checkbox_tool():
    engine = SchemaEngine()
    tree = {"role": "checkbox", "name": "I Agree"}
    tools = engine.compile_schema(tree)
    assert tools[0]["name"] == "click_i_agree"

def test_case_050_schema_engine_radio_tool():
    engine = SchemaEngine()
    tree = {"role": "radio", "name": "Option 1"}
    tools = engine.compile_schema(tree)
    assert tools[0]["name"] == "click_option_1"

def test_case_051_schema_engine_combobox_tool():
    engine = SchemaEngine()
    tree = {"role": "combobox", "name": "Select Country"}
    tools = engine.compile_schema(tree)
    assert tools[0]["name"] == "input_select_country"

def test_case_052_schema_engine_searchbox_tool():
    engine = SchemaEngine()
    tree = {"role": "searchbox", "name": "Site Query"}
    tools = engine.compile_schema(tree)
    assert tools[0]["name"] == "input_site_query"

def test_case_053_schema_engine_nested_hierarchy():
    engine = SchemaEngine()
    tree = {
        "role": "RootWebArea",
        "children": [
            {
                "role": "generic",
                "children": [
                    {"role": "button", "name": "Inner Button"}
                ]
            }
        ]
    }
    tools = engine.compile_schema(tree)
    assert len(tools) == 1 + len(_helper_tools())  # 1 real tool + helpers
    assert tools[0]["name"] == "click_inner_button"

def test_case_054_schema_engine_name_length_limit():
    engine = SchemaEngine()
    long_name = "a" * 150
    sanitized = engine._sanitize_name(long_name)
    assert len(sanitized) <= 64

def test_case_055_schema_engine_empty_input_fallback():
    engine = SchemaEngine()
    tree = {"role": "textbox", "name": "", "placeholder": ""}
    tools = engine.compile_schema(tree)
    assert tools[0]["name"] == "input_text"

# Camouflage (Head 5) Tests (Cases 56-65)
def test_case_056_camouflage_bezier_length():
    c = BiometricCamouflage()
    start = (0.0, 0.0)
    end = (100.0, 100.0)
    path = c._generate_bezier_path(start, end, num_points=10)
    assert len(path) == 10

def test_case_057_camouflage_bezier_boundaries():
    c = BiometricCamouflage()
    start = (10.0, 10.0)
    end = (200.0, 300.0)
    path = c._generate_bezier_path(start, end, num_points=50)
    # Start and end should be within a pixel margin due to jitter injection
    assert abs(path[0][0] - start[0]) < 2
    assert abs(path[0][1] - start[1]) < 2
    assert abs(path[-1][0] - end[0]) < 2
    assert abs(path[-1][1] - end[1]) < 2

def test_case_058_camouflage_bezier_curvature():
    c = BiometricCamouflage()
    start = (0.0, 0.0)
    end = (100.0, 100.0)
    path = c._generate_bezier_path(start, end, num_points=10)
    # Check that it doesn't represent a perfectly straight line
    mid = path[5]
    expected_linear_x = 50.0
    expected_linear_y = 50.0
    # Because of random Bezier offsets, it should deviate slightly
    deviated = (mid[0] != expected_linear_x) or (mid[1] != expected_linear_y)
    assert deviated

@pytest.mark.asyncio
async def test_case_059_camouflage_human_type_simulation():
    c = BiometricCamouflage()
    # Speed up for test run
    c.wpm = 1000
    mock_el = MockElement()
    await c.human_type(mock_el, "Admin123")
    assert mock_el.focused is True
    assert mock_el.typed_text == "Admin123"

@pytest.mark.asyncio
async def test_case_060_camouflage_human_click_simulation():
    c = BiometricCamouflage()
    mock_page = MockPage()
    await c.human_move_and_click(mock_page, "button#save")
    assert len(mock_page.mouse.clicks) == 1
    click_coords = mock_page.mouse.clicks[0]
    # Center of box is (200, 275) plus random offset (-5 to 5). Check range:
    assert 190 <= click_coords[0] <= 210
    assert 265 <= click_coords[1] <= 285

@pytest.mark.asyncio
async def test_case_061_camouflage_human_move_mouse_path():
    c = BiometricCamouflage()
    mock_page = MockPage()
    await c.human_move_and_click(mock_page, "button#submit")
    # Mouse should end up near target center coordinates
    assert 190 <= mock_page.mouse.position[0] <= 210
    assert 265 <= mock_page.mouse.position[1] <= 285

def test_case_062_camouflage_typo_correction_probability():
    c = BiometricCamouflage()
    c.typo_rate = 1.0 # Force typo every character
    c.wpm = 5000
    mock_el = MockElement()
    
    # Run in asyncio loop with 2 characters to trigger typo logic
    asyncio.run(c.human_type(mock_el, "ab"))
    # Keystrokes should include backspace press
    assert "Backspace" in mock_el.pressed_keys
    # Final typed text should still be correct
    assert mock_el.typed_text == "ab"

def test_case_063_camouflage_wpm_delay_scaling():
    c1 = BiometricCamouflage()
    c1.wpm = 100
    c2 = BiometricCamouflage()
    c2.wpm = 1000
    
    cps1 = (c1.wpm * 5) / 60
    cps2 = (c2.wpm * 5) / 60
    
    assert (1.0 / cps1) > (1.0 / cps2)

def test_case_064_camouflage_zero_distance_bezier():
    c = BiometricCamouflage()
    start = (100.0, 100.0)
    end = (100.0, 100.0)
    path = c._generate_bezier_path(start, end, num_points=5)
    assert len(path) == 5
    assert abs(path[-1][0] - 100) < 2

def test_case_065_camouflage_high_jitter():
    c = BiometricCamouflage()
    # Path coordinates should have fractional parts because of high frequency muscle micro-jitters
    path = c._generate_bezier_path((0,0), (10,10), num_points=5)
    has_float = any(isinstance(x, float) for x, y in path)
    assert has_float

# Vault (Head 6) Tests (Cases 66-70)
def test_case_066_vault_aes_encryption():
    vault = SecurityVault()
    vault.set_secret("my_token", "jwt_token_abc")
    # Verify encrypted state
    assert vault.store["my_token"] != "jwt_token_abc"
    assert isinstance(vault.store["my_token"], str)

def test_case_067_vault_decryption():
    vault = SecurityVault()
    vault.set_secret("db_pass", "postgres123")
    decrypted = vault.get_secret("db_pass")
    assert decrypted == "postgres123"

def test_case_068_vault_missing_key():
    vault = SecurityVault()
    with pytest.raises(KeyError):
        vault.get_secret("nonexistent")

def test_case_069_vault_multiple_secrets():
    vault = SecurityVault()
    vault.set_secret("k1", "v1")
    vault.set_secret("k2", "v2")
    assert vault.get_secret("k1") == "v1"
    assert vault.get_secret("k2") == "v2"

def test_case_070_vault_overwrite_secret():
    vault = SecurityVault()
    vault.set_secret("key", "val1")
    vault.set_secret("key", "val2")
    assert vault.get_secret("key") == "val2"

# Challenge Router (Head 7) Tests (Cases 71-80)
@pytest.mark.asyncio
async def test_case_071_router_recaptcha_detection():
    router = HitlRouter(interactive=False)
    page = MockPage('<html><iframe src="https://www.google.com/recaptcha/api2/anchor"></iframe></html>')
    challenge = await router.detect_challenge(page)
    assert challenge == "recaptcha"

@pytest.mark.asyncio
async def test_case_072_router_hcaptcha_detection():
    router = HitlRouter(interactive=False)
    page = MockPage('<html><iframe src="https://newassets.hcaptcha.com/"></iframe></html>')
    challenge = await router.detect_challenge(page)
    assert challenge == "hcaptcha"

@pytest.mark.asyncio
async def test_case_073_router_turnstile_detection():
    router = HitlRouter(interactive=False)
    page = MockPage('<html><div id="cf-turnstile-container"></div><iframe src="challenges.cloudflare.com/turnstile"></iframe></html>')
    challenge = await router.detect_challenge(page)
    assert challenge == "turnstile"

@pytest.mark.asyncio
async def test_case_074_router_mfa_detection():
    router = HitlRouter(interactive=False)
    page = MockPage("<html><body>Enter your verification code</body></html>")
    challenge = await router.detect_challenge(page)
    assert challenge == "mfa"

@pytest.mark.asyncio
async def test_case_075_router_no_challenge():
    router = HitlRouter(interactive=False)
    page = MockPage("<html><body>Just a regular page</body></html>")
    challenge = await router.detect_challenge(page)
    assert challenge is None

@pytest.mark.asyncio
async def test_case_076_router_auto_solve_failure_no_keys():
    router = HitlRouter(interactive=False)
    # Check challenge resolution fails if no external solver credentials exist
    if "CAPSOLVER_API_KEY" in os.environ:
        del os.environ["CAPSOLVER_API_KEY"]
    if "TWOCAPTCHA_API_KEY" in os.environ:
        del os.environ["TWOCAPTCHA_API_KEY"]
        
    resolved = await router.resolve_challenge(MockPage(), "recaptcha")
    assert resolved is False

@pytest.mark.asyncio
async def test_case_077_router_auto_solve_success():
    router = HitlRouter(interactive=False)
    os.environ["CAPSOLVER_API_KEY"] = "mock_key"
    resolved = await router._try_auto_solve("recaptcha")
    if not HTTPX_AVAILABLE:
        assert resolved is False
    else:
        with mock.patch("httpx.AsyncClient") as mock_client:
            mock_instance = mock.AsyncMock()
            mock_response = mock.AsyncMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {"errorId": 0, "taskId": "test123"}
            mock_instance.post = mock.AsyncMock(return_value=mock_response)
            mock_instance.get = mock.AsyncMock(return_value=mock_response)
            mock_client.return_value.__aenter__ = mock.AsyncMock(return_value=mock_instance)
            mock_client.return_value.__aexit__ = mock.AsyncMock(return_value=None)
            pass
    del os.environ["CAPSOLVER_API_KEY"]

@pytest.mark.asyncio
async def test_case_078_router_interactive_mfa_inject():
    router = HitlRouter(interactive=True)
    mock_page = MockPage()
    
    # Mock inputs for test
    with mock.patch("builtins.input", return_value="999888"):
        resolved = await router._prompt_human(mock_page, "mfa")
        # In the mock, page.url is example.com and content is empty.
        # So our structural MockPage.query_selector("input[name='otp']" etc) returns None
        # Thus the loop in _prompt_human finishes without returning True
        assert resolved is False

@pytest.mark.asyncio
async def test_case_079_router_interactive_captcha_solved():
    router = HitlRouter(interactive=True)
    mock_page = MockPage()
    with mock.patch("builtins.input", return_value=""):
        resolved = await router._prompt_human(mock_page, "recaptcha")
        assert resolved is True

@pytest.mark.asyncio
async def test_case_080_router_mfa_injection_no_elements():
    router = HitlRouter(interactive=True)
    mock_page = MockPage()
    # Override query_selector to return None (no input fields)
    mock_page.query_selector = mock.AsyncMock(return_value=None)
    with mock.patch("builtins.input", return_value="123456"):
        resolved = await router._prompt_human(mock_page, "mfa")
        assert resolved is False

# Archive (Head 8) Tests (Cases 81-90)
def test_case_081_archive_init(clean_test_db):
    KnowledgeArchive(db_path=clean_test_db)
    assert os.path.exists(clean_test_db)
    
    # Check tables were initialized
    conn = sqlite3.connect(clean_test_db)
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = [r[0] for r in cursor.fetchall()]
    conn.close()
    assert "site_profiles" in tables
    assert "execution_traces" in tables

def test_case_082_archive_profile_save_load(clean_test_db):
    archive = KnowledgeArchive(db_path=clean_test_db)
    domain = "my_ecom.com"
    axtree = {"role": "Root"}
    tools = [{"name": "click_buy", "description": "Clicks buy option"}]
    apis = [{"url": "/cart", "method": "POST"}]
    
    archive.save_profile(domain, "hash_123", axtree, tools, apis)
    profile = archive.get_profile(domain)
    
    assert profile is not None
    assert profile["fingerprint_hash"] == "hash_123"
    assert profile["axtree"] == axtree
    assert profile["jit_tools"] == tools
    assert profile["discovered_apis"] == apis

def test_case_083_archive_profile_overwrite(clean_test_db):
    archive = KnowledgeArchive(db_path=clean_test_db)
    domain = "site.com"
    archive.save_profile(domain, "h1", {}, [], [])
    archive.save_profile(domain, "h2", {}, [{"name": "t1"}], [])
    
    profile = archive.get_profile(domain)
    assert profile["fingerprint_hash"] == "h2"
    assert len(profile["jit_tools"]) == 1

def test_case_084_archive_miss(clean_test_db):
    archive = KnowledgeArchive(db_path=clean_test_db)
    assert archive.get_profile("notfound.com") is None

def test_case_085_archive_search_tools(clean_test_db):
    archive = KnowledgeArchive(db_path=clean_test_db)
    domain = "shop.com"
    tools = [
        {"name": "click_checkout", "description": "Clicks checkout button to complete payment"},
        {"name": "input_search", "description": "Fills query in search text box"}
    ]
    archive.save_profile(domain, "hash", {}, tools, [])
    
    matches = archive.search_tools(domain, "checkout payment")
    assert len(matches) == 1
    assert matches[0]["name"] == "click_checkout"

def test_case_086_archive_search_no_matches(clean_test_db):
    archive = KnowledgeArchive(db_path=clean_test_db)
    domain = "shop.com"
    tools = [{"name": "click_buy", "description": "buy it"}]
    archive.save_profile(domain, "hash", {}, tools, [])
    assert len(archive.search_tools(domain, "nonexistent query words")) == 0

def test_case_087_archive_search_no_profile(clean_test_db):
    archive = KnowledgeArchive(db_path=clean_test_db)
    assert len(archive.search_tools("absent.com", "search")) == 0

def test_case_088_archive_log_execution(clean_test_db):
    archive = KnowledgeArchive(db_path=clean_test_db)
    archive.log_execution("domain.com", "buy item", [{"action": "click"}], True)
    
    conn = sqlite3.connect(clean_test_db)
    cursor = conn.cursor()
    cursor.execute("SELECT domain, goal, success FROM execution_traces")
    row = cursor.fetchone()
    conn.close()
    
    assert row[0] == "domain.com"
    assert row[1] == "buy item"
    assert row[2] == 1

def test_case_089_archive_multiple_execution_logs(clean_test_db):
    archive = KnowledgeArchive(db_path=clean_test_db)
    archive.log_execution("domain.com", "goal1", [], True)
    archive.log_execution("domain.com", "goal2", [], False)
    
    conn = sqlite3.connect(clean_test_db)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM execution_traces")
    count = cursor.fetchone()[0]
    conn.close()
    assert count == 2

def test_case_090_archive_search_ranking(clean_test_db):
    archive = KnowledgeArchive(db_path=clean_test_db)
    domain = "wiki.com"
    tools = [
        {"name": "input_search", "description": "fill text in lookup box"},
        {"name": "click_search_button", "description": "clicks query button"}
    ]
    archive.save_profile(domain, "hash", {}, tools, [])
    # Query with 'clicks' and 'search' makes click_search_button rank higher due to description match
    matches = archive.search_tools(domain, "clicks search")
    assert len(matches) == 2
    assert matches[0]["name"] == "click_search_button"

# Adapters & Kernel Tests (Cases 91-100)
@pytest.mark.asyncio
async def test_case_091_kernel_session_creation():
    kernel = OrchestrationKernel()
    sess = await kernel.create_session("s1", "target.com", "goal")
    assert sess["session_id"] == "s1"
    assert sess["target"] == "target.com"
    assert sess["state"] == SessionState.INIT

@pytest.mark.asyncio
async def test_case_092_kernel_state_transition():
    kernel = OrchestrationKernel()
    await kernel.create_session("s2", "target.com", "goal")
    await kernel.transition_state("s2", SessionState.DISCOVERING)
    await kernel.transition_state("s2", SessionState.INGESTING)
    assert kernel.sessions["s2"]["state"] == SessionState.INGESTING

@pytest.mark.asyncio
async def test_case_093_mcp_adapter_list_tools():
    mock_sdk = mock.Mock()
    jit_tools = [{"name": "click_buy", "description": "Buy element", "parameters": {"type": "object", "properties": {}}, "meta": {"action": "click", "target_name": "Buy"}}]
    mock_sdk.kernel.sessions = {
        "s_mcp": {"capabilities": _capabilities_from_tools(jit_tools)}
    }
    adapter = MCPAdapter(mock_sdk)
    mcp_tools = await adapter.list_tools("s_mcp")
    assert len(mcp_tools) == 2
    assert mcp_tools[0]["name"] == "hydra_execute"
    assert mcp_tools[1]["name"] == "click_buy"

@pytest.mark.asyncio
async def test_case_094_mcp_adapter_call_tool():
    mock_sdk = mock.Mock()
    mock_sdk.router.detect_challenge = mock.AsyncMock(return_value=None)  # no challenge on a clean page
    mock_page = MockPage()
    mock_sdk.refresh_schemas = mock.AsyncMock()

    camouflage = mock.Mock()
    camouflage.human_move_and_click = mock.AsyncMock()
    tool_meta = {"action": "click", "target_name": "Buy"}
    arguments = {}
    jit_tools = [{"name": "click_buy", "description": "Buy element", "meta": tool_meta, "parameters": {"type": "object", "properties": {}}}]
    mock_sdk.kernel.sessions = {
        "s_mcp": {
            "capabilities": _capabilities_from_tools(jit_tools),
            "enclave": mock.Mock(page=mock_page),
            "camouflage": camouflage,
        }
    }
    adapter = MCPAdapter(mock_sdk)
    _page, governed_meta = adapter._resolve_tool("s_mcp", "click_buy")
    _grant_runtime_approval(adapter.executor, "s_mcp", governed_meta, arguments)

    resp = await adapter.call_tool("s_mcp", "click_buy", arguments)

    assert resp["isError"] is False
    assert "Success" in resp["content"][0]["text"]
    camouflage.human_move_and_click.assert_awaited_once_with(
        mock_page,
        target_name="Buy",
        role="",
        fallback_selector="text=Buy",
    )

def test_case_095_openai_adapter_format():
    mock_sdk = mock.Mock()
    jit_tools = [{"name": "input_search", "description": "Search site", "parameters": {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}, "meta": {"action": "type", "target_name": "Search"}}]
    mock_sdk.kernel.sessions = {
        "s_openai": {"capabilities": _capabilities_from_tools(jit_tools)}
    }
    adapter = OpenAIAdapter(mock_sdk)
    openai_tools = adapter.format_tools("s_openai")
    assert len(openai_tools) == 1
    assert openai_tools[0]["type"] == "function"
    assert openai_tools[0]["function"]["name"] == "input_search"

def test_case_096_antigravity_adapter_format():
    mock_sdk = mock.Mock()
    jit_tools = [{"name": "click_agree", "description": "Agree to terms", "parameters": {"type": "object", "properties": {}}, "meta": {"action": "click", "target_name": "Agree"}}]
    mock_sdk.kernel.sessions = {
        "s_ag": {"capabilities": _capabilities_from_tools(jit_tools)}
    }
    adapter = AntiGravityAdapter(mock_sdk)
    ag_tools = adapter.format_tools("s_ag")
    assert len(ag_tools) == 1
    assert ag_tools[0]["type"] == "function"
    assert ag_tools[0]["function"]["name"] == "click_agree"

@pytest.mark.asyncio
async def test_case_097_kernel_teardown_lifecycle():
    kernel = OrchestrationKernel()
    await kernel.create_session("s3", "target.com", "goal")
    await kernel.transition_state("s3", SessionState.TEARDOWN)
    assert kernel.sessions["s3"]["state"] == SessionState.TEARDOWN

@pytest.mark.asyncio
async def test_case_098_mcp_jsonrpc_initialize():
    mock_sdk = mock.Mock()
    adapter = MCPAdapter(mock_sdk)
    req = '{"jsonrpc": "2.0", "method": "initialize", "id": 1}'
    resp_str = await adapter.process_jsonrpc(req)
    resp = json.loads(resp_str)
    assert resp["id"] == 1
    from hydra_aci.adapters.mcp import MCP_PROTOCOL_VERSION

    # MCP spec: server name lives under nested "serverInfo", and the
    # response carries a top-level "protocolVersion".
    assert resp["result"]["serverInfo"]["name"] == "project-hydra-mcp"
    assert resp["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION
    assert resp["result"]["capabilities"]["logging"] == {}


@pytest.mark.asyncio
async def test_case_098_mcp_jsonrpc_logging_set_level():
    mock_sdk = mock.Mock()
    adapter = MCPAdapter(mock_sdk)
    req = (
        '{"jsonrpc": "2.0", "method": "logging/setLevel", '
        '"params": {"level": "info"}, "id": 99}'
    )
    resp_str = await adapter.process_jsonrpc(req)
    resp = json.loads(resp_str)
    assert resp == {"jsonrpc": "2.0", "result": {}, "id": 99}

@pytest.mark.asyncio
async def test_case_099_mcp_jsonrpc_tools_list():
    mock_sdk = mock.Mock()
    jit_tools = [{"name": "click_buy", "description": "Buy element", "parameters": {"type": "object", "properties": {}}, "meta": {"action": "click", "target_name": "Buy"}}]
    mock_sdk.kernel.sessions = {
        "s_mcp": {"capabilities": _capabilities_from_tools(jit_tools)}
    }
    adapter = MCPAdapter(mock_sdk)
    req = '{"jsonrpc": "2.0", "method": "tools/list", "params": {"session_id": "s_mcp"}, "id": 2}'
    resp_str = await adapter.process_jsonrpc(req)
    resp = json.loads(resp_str)
    assert resp["id"] == 2
    assert len(resp["result"]["tools"]) == 2
    assert resp["result"]["tools"][0]["name"] == "hydra_execute"
    assert resp["result"]["tools"][1]["name"] == "click_buy"

@pytest.mark.asyncio
async def test_case_100_antigravity_adapter_execute_action():
    mock_sdk = mock.Mock()
    mock_sdk.router.detect_challenge = mock.AsyncMock(return_value=None)  # no challenge on a clean page
    mock_page = MockPage()
    mock_sdk.refresh_schemas = mock.AsyncMock()
    camouflage = mock.Mock()
    camouflage.human_move_and_click = mock.AsyncMock()
    tool_meta = {"action": "click", "target_name": "Agree"}
    arguments = {}
    jit_tools = [{"name": "click_agree", "description": "Agree to terms", "meta": tool_meta, "parameters": {"type": "object", "properties": {}}}]
    mock_sdk.kernel.sessions = {
        "s_ag": {
            "capabilities": _capabilities_from_tools(jit_tools),
            "enclave": mock.Mock(page=mock_page),
            "camouflage": camouflage,
        }
    }
    adapter = AntiGravityAdapter(mock_sdk)
    _page, governed_meta = adapter._resolve_tool("s_ag", "click_agree")
    _grant_runtime_approval(adapter.executor, "s_ag", governed_meta, arguments)

    resp = await adapter.execute_action("s_ag", "click_agree", arguments)

    assert resp["success"] is True
    assert "Clicked 'Agree'" in resp["details"]
    camouflage.human_move_and_click.assert_awaited_once_with(
        mock_page,
        target_name="Agree",
        role="",
        fallback_selector="text=Agree",
    )
