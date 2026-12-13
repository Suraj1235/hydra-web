import pytest
import os
from hydra_aci.heads.head1_scout import ProtocolScout
from hydra_aci.heads.head4_schema import SchemaEngine
from hydra_aci.heads.head8_archive import KnowledgeArchive

@pytest.fixture
def clean_db(tmp_path):
    db_file = str(tmp_path / "test_h8_memory.db")
    if os.path.exists(db_file):
        os.remove(db_file)
    yield db_file
    if os.path.exists(db_file):
        os.remove(db_file)

def test_h1_annotates_auth_hint_from_h8_memory(clean_db):
    archive = KnowledgeArchive(db_path=clean_db)
    pattern = {"login_url": "https://auth.example.com/login", "fields": ["username", "password"]}
    archive.save_auth_pattern(
        domain="auth.example.com",
        pattern_name="login_flow",
        pattern=pattern
    )

    scout = ProtocolScout()
    discovery_result = {
        "api_type": "openapi",
        "fallback_tools": [
            {
                "name": "login",
                "description": "Login endpoint",
                "parameters": {"type": "object", "properties": {"username": {"type": "string"}}},
                "meta": {
                    "action": "api_call",
                    "url": "https://auth.example.com/api/login"
                }
            }
        ]
    }
    
    # Run compile_capabilities passing the archive
    capabilities = scout.compile_capabilities(
        discovery_result,
        namespace="auth.example.com",
        archive=archive
    )
    
    assert len(capabilities) == 1
    cap = capabilities[0]
    # Check that auth_hint was annotated in metadata
    assert "auth_hint" in cap["meta"]
    assert cap["meta"]["auth_hint"][0]["pattern"] == pattern


def test_h4_flags_drifted_capability_in_metadata(clean_db):
    archive = KnowledgeArchive(db_path=clean_db)
    engine = SchemaEngine()
    
    tools = [
        {
            "name": "api_get_data",
            "description": "Get data from API",
            "parameters": {"type": "object", "properties": {"new_field": {"type": "string"}}},
            "meta": {
                "action": "api_call",
                "method": "GET",
                "url": "https://drift.example.com/api/data"
            }
        }
    ]
    
    # Run compile_capabilities without archive first to get the correct capability ID
    baseline_caps = engine.compile_capabilities(
        tools,
        namespace="drift.example.com"
    )
    assert len(baseline_caps) == 1
    cap_id = baseline_caps[0]["id"]
    
    # Save a baseline fingerprint that is different from current to trigger drift
    baseline_fingerprint = {
        "schema_hash": "old_schema_hash",
        "output_schema_hash": "old_output_hash",
        "source_type": "api",
        "side_effect": "read",
        "verifier_hash": "old_verifier_hash",
        "identity_hash": "old_identity_hash"
    }
    archive.save_drift_fingerprint(
        domain="drift.example.com",
        capability_id=cap_id,
        fingerprint=baseline_fingerprint
    )
    
    # Run compile_capabilities passing the archive
    capabilities = engine.compile_capabilities(
        tools,
        namespace="drift.example.com",
        archive=archive
    )
    
    assert len(capabilities) == 1
    cap = capabilities[0]
    # Should flag drifted as True in metadata
    assert cap["meta"].get("drifted") is True
