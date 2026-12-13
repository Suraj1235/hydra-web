import pytest
import os
from hydra_aci.heads.head1_scout import ProtocolScout
from hydra_aci.heads.head4_schema import SchemaEngine, _helper_tools
from hydra_aci.heads.head5_camouflage import BiometricCamouflage
from hydra_aci.heads.head6_vault import SecurityVault
from hydra_aci.heads.head7_router import HitlRouter
from hydra_aci.heads.head8_archive import KnowledgeArchive

@pytest.fixture
def clean_db():
    db_file = "test_hydra_archive.db"
    if os.path.exists(db_file):
        os.remove(db_file)
    yield db_file
    if os.path.exists(db_file):
        os.remove(db_file)

def test_head1_scout_endpoints():
    scout = ProtocolScout()
    assert "/openapi.json" in scout.common_paths
    assert "/robots.txt" in scout.common_paths

def test_head4_schema_generation():
    engine = SchemaEngine()
    mock_axtree = {
        "role": "RootWebArea",
        "name": "Mock Page",
        "children": [
            {"role": "textbox", "name": "Username", "placeholder": "Enter username"},
            {"role": "button", "name": "Submit"},
            {"role": "link", "name": "Forgot Password"}
        ]
    }
    tools = engine.compile_schema(mock_axtree)
    
    # Assert generated tools: 3 real (input_username, click_submit,
    # click_forgot_password) + the always-on helper tools.
    assert len(tools) == 3 + len(_helper_tools())
    tool_names = [t["name"] for t in tools]
    assert "input_username" in tool_names
    assert "click_submit" in tool_names
    assert "click_forgot_password" in tool_names

def test_head4_emits_canonical_capability_ir_from_compiled_tools():
    engine = SchemaEngine()
    tools = engine.compile_schema(
        {
            "role": "RootWebArea",
            "name": "Mock Page",
            "children": [
                {"role": "textbox", "name": "Search", "placeholder": "Search products"},
            ],
        },
        api_tools=[
            {
                "name": "api_list_products",
                "description": "List products from API",
                "parameters": {"type": "object", "properties": {}, "required": []},
                "meta": {
                    "action": "api_call",
                    "method": "GET",
                    "url": "https://shop.example/api/products?token=secret",
                },
            }
        ],
        goal="list products",
    )

    capabilities = engine.compile_capabilities(tools, namespace="shop.example")

    api_capability = next(cap for cap in capabilities if cap["tool_name"] == "api_list_products")
    input_capability = next(cap for cap in capabilities if cap["tool_name"] == "input_search")
    assert api_capability["source_type"] == "api"
    assert api_capability["side_effect"] == "read"
    assert api_capability["namespace"] == "shop.example"
    assert api_capability["name"] == "shop_example__api_list_products"
    assert "token=secret" not in str(api_capability)
    assert input_capability["source_type"] == "axtree"
    assert input_capability["side_effect"] == "browser_mutation"
    assert input_capability["verifier"]["type"] == "postcondition"

def test_head5_bezier_generation():
    camouflage = BiometricCamouflage()
    start = (10.0, 20.0)
    end = (150.0, 300.0)
    points = camouflage._generate_bezier_path(start, end, num_points=15)
    
    assert len(points) == 15
    # First point should be close to start
    assert abs(points[0][0] - start[0]) < 2
    assert abs(points[0][1] - start[1]) < 2
    # Last point should be close to end
    assert abs(points[-1][0] - end[0]) < 2
    assert abs(points[-1][1] - end[1]) < 2

def test_head6_vault_encryption():
    vault = SecurityVault()
    secret_name = "test_pass"
    secret_val = "SuperSecret123!"
    
    vault.set_secret(secret_name, secret_val)
    # Ensure it's encrypted and not stored plain
    assert vault.store[secret_name] != secret_val
    
    # Decrypt and verify matching
    decrypted = vault.get_secret(secret_name)
    assert decrypted == secret_val

def test_head7_router_detection():
    router = HitlRouter(interactive=False)
    # We can test challenges if we mock a page. Direct check logic check:
    assert router.interactive is False

def test_head8_archive_operations(clean_db):
    archive = KnowledgeArchive(db_path=clean_db)
    
    domain = "testdomain.com"
    hash_val = "abc123hash"
    axtree = {"role": "Root", "name": "Test"}
    tools = [{"name": "click_button", "description": "Clicks test"}]
    apis = [{"url": "https://api.testdomain.com/data", "method": "GET"}]
    
    archive.save_profile(domain, hash_val, axtree, tools, apis)
    
    # Query back
    profile = archive.get_profile(domain)
    assert profile is not None
    assert profile["fingerprint_hash"] == hash_val
    assert profile["axtree"]["role"] == "Root"
    assert len(profile["jit_tools"]) == 1
    assert profile["jit_tools"][0]["name"] == "click_button"
    
    # Search tools
    search_results = archive.search_tools(domain, "button")
    assert len(search_results) == 1
    assert search_results[0]["name"] == "click_button"
