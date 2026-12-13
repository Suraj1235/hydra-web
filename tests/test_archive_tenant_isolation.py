"""Red tests for Task 12 (H8 live web memory) tenant/namespace isolation.

Covers CRITICAL GAP (4) from the Task 12 findings: today everything in
KnowledgeArchive is keyed by domain only, in a single shared sqlite file —
two callers ("tenants") using the same domain silently share/overwrite each
other's profiles, traces, and web-memory records.

These tests exercise the `tenant: str = "default"` contract param that Wave 0
declared on the public KnowledgeArchive methods (see head8_archive.py).
Backward compatibility: every call made WITHOUT `tenant=` today (Wave 0)
keeps working identically — those tests live in test_archive_replay.py /
test_archive_hardening.py / test_h8_memory_integration.py and must stay
green through every wave of this task.

Skip-marked per Task 12 Wave 0 — unskip once tenant is actually threaded
into the SQL (schema migration + query WHERE clauses), not just accepted.
"""
import os


from hydra_aci.heads.head8_archive import KnowledgeArchive


def _make_db(tmp_path: str) -> str:
    return os.path.join(tmp_path, "tenant_isolation_test.db")


def test_tenant_kwarg_is_accepted_without_error_wave0(tmp_path):
    """Wave 0 contract smoke test: tenant kwarg is accepted (not yet
    enforced) on the core read/write surface without raising."""
    archive = KnowledgeArchive(db_path=_make_db(str(tmp_path)))
    archive.save_profile(
        domain="shared.example.com",
        fingerprint_hash="hash1",
        axtree={"role": "root"},
        jit_tools=[],
        discovered_apis=[],
        tenant="tenant-a",
    )
    profile = archive.get_profile("shared.example.com", tenant="tenant-a")
    assert profile is not None
    archive.forget_domain("shared.example.com", tenant="tenant-a")


def test_two_tenants_same_domain_do_not_share_profiles(tmp_path):
    archive = KnowledgeArchive(db_path=_make_db(str(tmp_path)))
    archive.save_profile(
        domain="shared.example.com",
        fingerprint_hash="hash-a",
        axtree={"role": "a"},
        jit_tools=[{"name": "tool_a", "description": "d"}],
        discovered_apis=[],
        tenant="tenant-a",
    )
    archive.save_profile(
        domain="shared.example.com",
        fingerprint_hash="hash-b",
        axtree={"role": "b"},
        jit_tools=[{"name": "tool_b", "description": "d"}],
        discovered_apis=[],
        tenant="tenant-b",
    )
    profile_a = archive.get_profile("shared.example.com", tenant="tenant-a")
    profile_b = archive.get_profile("shared.example.com", tenant="tenant-b")
    assert profile_a["fingerprint_hash"] == "hash-a"
    assert profile_b["fingerprint_hash"] == "hash-b"


def test_two_tenants_same_domain_do_not_share_execution_traces(tmp_path):
    archive = KnowledgeArchive(db_path=_make_db(str(tmp_path)))
    archive.log_execution(
        domain="shared.example.com",
        goal="tenant a goal",
        action_sequence=[{"action": "click_a"}],
        success=True,
        tenant="tenant-a",
    )
    assert archive.has_replay("shared.example.com", tenant="tenant-a") is True
    assert archive.has_replay("shared.example.com", tenant="tenant-b") is False


def test_forget_domain_scoped_to_tenant_leaves_other_tenant_intact(tmp_path):
    archive = KnowledgeArchive(db_path=_make_db(str(tmp_path)))
    archive.save_auth_pattern("shared.example.com", "login", {"fields": ["u"]}, tenant="tenant-a")
    archive.save_auth_pattern("shared.example.com", "login", {"fields": ["u"]}, tenant="tenant-b")

    archive.forget_domain("shared.example.com", tenant="tenant-a")

    assert archive.get_auth_patterns("shared.example.com", tenant="tenant-a") == []
    assert len(archive.get_auth_patterns("shared.example.com", tenant="tenant-b")) == 1


def test_default_tenant_preserves_pre_tenant_single_domain_behavior(tmp_path):
    """A caller that never passes tenant= (pre-Task-12 code, e.g. sdk.py call
    sites) must observe exactly today's single-namespace behavior, scoped to
    the 'default' tenant."""
    archive = KnowledgeArchive(db_path=_make_db(str(tmp_path)))
    archive.save_profile(
        domain="legacy.example.com",
        fingerprint_hash="hash-legacy",
        axtree={"role": "root"},
        jit_tools=[],
        discovered_apis=[],
    )  # no tenant= passed
    # An explicit tenant="default" lookup must see the same row.
    assert archive.get_profile("legacy.example.com", tenant="default") is not None
    assert archive.get_profile("legacy.example.com") is not None


def test_export_import_memory_round_trips_within_one_tenant_only(tmp_path):
    archive = KnowledgeArchive(db_path=_make_db(str(tmp_path)))
    archive.save_verified_workflow(
        "shared.example.com", "wf1", {"steps": ["a"]}, tenant="tenant-a"
    )
    archive.save_verified_workflow(
        "shared.example.com", "wf1", {"steps": ["b"]}, tenant="tenant-b"
    )
    bundle_a = archive.export_memory("shared.example.com", tenant="tenant-a")
    assert bundle_a["verified_workflows"] == [
        {"workflow_id": "wf1", "workflow": {"steps": ["a"]}}
    ]
