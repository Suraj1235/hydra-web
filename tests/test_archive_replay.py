"""Tests for the trace-replay and ANN-search additions in head8_archive.py.

Covers:
- has_replay(): returns False for empty domain, True once a successful trace
  exists, False when only failed traces exist.
- get_replay_plan(): returns None when no traces, None when best score is below
  threshold, returns action_sequence of best-matching trace, handles invalid
  JSON gracefully, uses token-overlap fallback when no embedding model.
- ANN module availability flags: FAISS_AVAILABLE, SQLITE_VEC_AVAILABLE,
  SQLITE_VSS_AVAILABLE, ANN_AVAILABLE are booleans and do not raise on import.
- VectorStore._search_brute_force: zero-norm guard works correctly.
- VectorStore.search: returns [] when model is None (keyword fallback path).
- Token-overlap similarity: basic correctness.
"""
import json
import importlib.util
import os
import sqlite3
import tempfile
import shutil
from typing import List, Dict, Any
from unittest.mock import MagicMock

import pytest

from hydra_aci.heads.head8_archive import (
    ANN_AVAILABLE,
    FAISS_AVAILABLE,
    SQLITE_VEC_AVAILABLE,
    SQLITE_VSS_AVAILABLE,
    KnowledgeArchive,
    VectorStore,
)

# numpy is a mandatory dependency of the project; this guards against the
# (unlikely) case where it is absent when running the brute-force tests.
NUMPY_AVAILABLE = importlib.util.find_spec("numpy") is not None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_db(tmp_path: str) -> str:
    return os.path.join(tmp_path, "replay_test.db")


def _make_archive(db_path: str) -> KnowledgeArchive:
    return KnowledgeArchive(db_path=db_path)


def _insert_trace(
    db_path: str,
    domain: str,
    goal: str,
    action_sequence: List[Dict[str, Any]],
    success: bool = True,
):
    """Insert a raw execution_trace row directly."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO execution_traces (domain, goal, action_sequence_json, success)
            VALUES (?, ?, ?, ?)
            """,
            (domain, goal, json.dumps(action_sequence), int(success)),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Capability catalog memory
# ---------------------------------------------------------------------------

class TestCapabilityMemory:
    def setup_method(self):
        self._tmpdir = tempfile.mkdtemp()
        self._db_path = _make_db(self._tmpdir)
        self._archive = _make_archive(self._db_path)

    def teardown_method(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _http_tool(self, name, url):
        return {
            "name": name,
            "description": name,
            "parameters": {"type": "object", "properties": {}, "required": []},
            "meta": {"action": "api_call", "method": "GET", "url": url},
        }

    def test_save_profile_merge_preserves_url_bearing_tools_across_paths(self):
        """A later mount of one path (e.g. a browser fallback on /contact that
        compiled zero structured tools) must NOT wipe the url-bearing API tools
        a prior mount of another path (/products) archived for the same domain.
        This is the warm-archive execute() registry bug: without the merge, the
        second save's empty jit_tools regressed the warm registry to empty."""
        domain = "127.0.0.1:8099"
        rich = [
            self._http_tool("listProducts", "http://127.0.0.1:8099/api/products"),
            self._http_tool("checkout", "http://127.0.0.1:8099/api/checkout"),
        ]
        self._archive.save_profile(
            domain=domain, fingerprint_hash="h1", axtree={}, jit_tools=rich,
            discovered_apis=[],
        )
        # A poorer mount of a different path re-persists with EMPTY jit_tools.
        self._archive.save_profile(
            domain=domain, fingerprint_hash="h2", axtree={}, jit_tools=[],
            discovered_apis=[],
        )
        profile = self._archive.get_profile(domain)
        got = {
            t["name"]: (t.get("meta") or {}).get("url")
            for t in (profile.get("jit_tools") or [])
        }
        assert got.get("listProducts") == "http://127.0.0.1:8099/api/products"
        assert got.get("checkout") == "http://127.0.0.1:8099/api/checkout"

    def test_save_profile_merge_refreshes_url_when_incoming_has_one(self):
        """A genuine refresh (incoming tool carries a new url) wins over the
        stored one -- the merge prefers executable/url-bearing entries."""
        domain = "shop.example"
        self._archive.save_profile(
            domain=domain, fingerprint_hash="h1", axtree={},
            jit_tools=[self._http_tool("listProducts", "https://shop.example/api/v1/products")],
            discovered_apis=[],
        )
        self._archive.save_profile(
            domain=domain, fingerprint_hash="h2", axtree={},
            jit_tools=[self._http_tool("listProducts", "https://shop.example/api/v2/products")],
            discovered_apis=[],
        )
        profile = self._archive.get_profile(domain)
        urls = [(t.get("meta") or {}).get("url") for t in (profile.get("jit_tools") or [])]
        assert urls == ["https://shop.example/api/v2/products"]

    def test_save_profile_roundtrips_capabilities_and_route_plan(self):
        capabilities = [
            {
                "id": "cap_shop_list_products",
                "name": "shop__list_products",
                "tool_name": "list_products",
                "source_type": "api",
                "confidence": 0.91,
            }
        ]
        route_plan = {
            "route": capabilities[0],
            "ordered_capabilities": capabilities,
            "fallback_reasons": ["no browser fallback needed"],
        }

        self._archive.save_profile(
            "shop.example",
            "fp-capability-memory",
            {"role": "RootWebArea"},
            [{"name": "list_products", "description": "List products"}],
            [{"url": "https://shop.example/api/products"}],
            capabilities=capabilities,
            route_plan=route_plan,
        )

        profile = self._archive.get_profile("shop.example")

        assert profile["capabilities"] == capabilities
        assert profile["route_plan"] == route_plan
        assert profile["jit_tools"][0]["name"] == "list_products"

    def test_save_profile_roundtrips_probe_memory(self):
        direct_capability = {
            "id": "cap_xhr_orders",
            "name": "shop__xhr_orders",
            "tool_name": "xhr_orders",
            "source_type": "observed_xhr",
            "side_effect": "read",
        }
        browser_capability = {
            "id": "cap_click_orders",
            "name": "shop__click_orders",
            "tool_name": "click_orders",
            "source_type": "browser_dom",
            "side_effect": "browser_mutation",
        }
        probe_memory = {
            "direct_capabilities": [direct_capability],
            "browser_action_capabilities": [browser_capability],
            "probe_summary": {
                "direct_capability_count": 1,
                "browser_action_capability_count": 1,
                "structured_source_counts": {"observed_xhr": 1},
                "preferred_route_source_type": "observed_xhr",
                "preferred_route_tool": "xhr_orders",
                "browser_launched": True,
                "fallback_reason": None,
            },
        }

        self._archive.save_profile(
            "shop.example",
            "fp-probe-memory",
            {"role": "RootWebArea"},
            [{"name": "xhr_orders", "description": "List orders"}],
            [],
            capabilities=[direct_capability, browser_capability],
            route_plan={"route": direct_capability},
            probe_memory=probe_memory,
        )

        profile = self._archive.get_profile("shop.example")

        assert profile["probe_memory"] == probe_memory


class TestH8WebMemoryFoundation:
    def setup_method(self):
        self._tmpdir = tempfile.mkdtemp()
        self._db_path = _make_db(self._tmpdir)
        self._archive = _make_archive(self._db_path)

    def teardown_method(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_h8_auth_patterns_never_store_secret_values(self):
        with pytest.raises(ValueError):
            self._archive.save_auth_pattern(
                "shop.example",
                "login",
                {
                    "fields": [{"role": "textbox", "name_hash": "user"}],
                    "password_value": "HYDRA_CANARY_SECRET",
                },
            )

        safe_pattern = {
            "fields": [
                {"role": "textbox", "name_hash": "user"},
                {"role": "textbox", "field_type": "password"},
            ],
            "cookie_names": ["sessionid"],
            "redirect_chain_hashes": ["r1", "r2"],
        }
        self._archive.save_auth_pattern("shop.example", "login", safe_pattern)

        patterns = self._archive.get_auth_patterns("shop.example")
        exported = self._archive.export_memory("shop.example")

        assert patterns == [{"pattern_name": "login", "pattern": safe_pattern}]
        assert "HYDRA_CANARY_SECRET" not in json.dumps(exported)

    def test_h8_verified_workflow_survives_refresh_via_stable_id(self):
        initial = {
            "steps": [{"capability_id": "cap_search_v1", "args_schema_hash": "s1"}],
            "preconditions": ["logged_in"],
            "postconditions": ["results_visible"],
            "verified": True,
        }
        refreshed = {
            "steps": [{"capability_id": "cap_search_v2", "args_schema_hash": "s1"}],
            "preconditions": ["logged_in"],
            "postconditions": ["results_visible"],
            "verified": True,
        }

        self._archive.save_verified_workflow("shop.example", "wf_search", initial)
        self._archive.map_capability_id(
            "shop.example",
            "cap_search_v1",
            "cap_search_v2",
            reason="schema-compatible refresh",
        )
        self._archive.save_verified_workflow("shop.example", "wf_search", refreshed)

        workflows = self._archive.get_verified_workflows("shop.example")

        assert workflows == [{"workflow_id": "wf_search", "workflow": refreshed}]
        assert self._archive.current_capability_id("shop.example", "cap_search_v1") == "cap_search_v2"

    def test_h8_crawl_map_persists_and_merges_across_mounts(self):
        self._archive.save_crawl_map(
            "docs.example",
            {
                "nodes": [{"url_hash": "home", "title_hash": "h"}],
                "edges": [{"from": "home", "to": "docs"}],
            },
        )
        self._archive.save_crawl_map(
            "docs.example",
            {
                "nodes": [
                    {"url_hash": "home", "title_hash": "h"},
                    {"url_hash": "docs", "title_hash": "d"},
                ],
                "edges": [{"from": "docs", "to": "api"}],
            },
            merge=True,
        )

        crawl_map = self._archive.get_crawl_map("docs.example")

        assert crawl_map == {
            "nodes": [
                {"url_hash": "home", "title_hash": "h"},
                {"url_hash": "docs", "title_hash": "d"},
            ],
            "edges": [
                {"from": "home", "to": "docs"},
                {"from": "docs", "to": "api"},
            ],
        }

    def test_h8_drift_fingerprint_detects_schema_change(self):
        baseline = {
            "schema_hash": "schema-a",
            "dom_path_hash": "dom-a",
            "response_shape_hash": "response-a",
        }
        changed = {
            "schema_hash": "schema-b",
            "dom_path_hash": "dom-a",
            "response_shape_hash": "response-a",
        }

        self._archive.save_drift_fingerprint("api.example", "cap_list", baseline)

        assert self._archive.detect_capability_drift("api.example", "cap_list", baseline) is False
        assert self._archive.detect_capability_drift("api.example", "cap_list", changed) is True
        assert self._archive.get_drift_fingerprints("api.example")[0]["stale"] is True

    def test_capability_id_rotates_and_maps_on_drift(self):
        self._archive.save_drift_fingerprint(
            "api.example",
            "cap_list_v1",
            {"schema_hash": "a", "dom_path_hash": "b", "response_shape_hash": "c"},
        )
        self._archive.map_capability_id(
            "api.example",
            "cap_list_v1",
            "cap_list_v2",
            reason="schema drift",
        )

        assert self._archive.current_capability_id("api.example", "cap_list_v1") == "cap_list_v2"
        assert self._archive.current_capability_id("api.example", "unknown") == "unknown"
        assert self._archive.get_drift_fingerprints("api.example")[0]["stale"] is True

    def test_h8_export_import_roundtrip(self):
        self._archive.save_auth_pattern("shop.example", "login", {"fields": [{"role": "textbox"}]})
        self._archive.save_verified_workflow("shop.example", "wf_list", {"steps": [{"capability_id": "cap_list"}]})
        self._archive.save_crawl_map("shop.example", {"nodes": [{"url_hash": "home"}], "edges": []})
        self._archive.save_drift_fingerprint("shop.example", "cap_list", {"schema_hash": "a"})
        self._archive.map_capability_id("shop.example", "cap_old", "cap_new", reason="refresh")

        bundle = self._archive.export_memory("shop.example")
        imported = _make_archive(os.path.join(self._tmpdir, "imported.db"))
        imported.import_memory(bundle)

        assert imported.get_auth_patterns("shop.example")[0]["pattern_name"] == "login"
        assert imported.get_verified_workflows("shop.example")[0]["workflow_id"] == "wf_list"
        assert imported.get_crawl_map("shop.example")["nodes"] == [{"url_hash": "home"}]
        assert imported.current_capability_id("shop.example", "cap_old") == "cap_new"
        assert imported.memory_stats("shop.example") == {
            "domains": 1,
            "auth_patterns": 1,
            "verified_workflows": 1,
            "crawl_maps": 1,
            "drift_fingerprints": 1,
            "id_maps": 1,
        }

    def test_h8_forget_erases_all_domain_state(self):
        self._archive.save_profile(
            "shop.example",
            "fp",
            {"role": "RootWebArea"},
            [{"name": "list", "description": "List"}],
            [],
        )
        self._archive.log_execution("shop.example", "list", [{"tool": "list"}], success=True)
        self._archive.save_auth_pattern("shop.example", "login", {"fields": [{"role": "textbox"}]})
        self._archive.save_verified_workflow("shop.example", "wf_list", {"steps": [{"capability_id": "cap_list"}]})
        self._archive.save_crawl_map("shop.example", {"nodes": [{"url_hash": "home"}], "edges": []})
        self._archive.save_drift_fingerprint("shop.example", "cap_list", {"schema_hash": "a"})
        self._archive.map_capability_id("shop.example", "cap_old", "cap_new", reason="refresh")

        self._archive.forget_domain("shop.example")

        assert self._archive.get_profile("shop.example") is None
        assert self._archive.has_replay("shop.example") is False
        assert self._archive.memory_stats("shop.example") == {
            "domains": 0,
            "auth_patterns": 0,
            "verified_workflows": 0,
            "crawl_maps": 0,
            "drift_fingerprints": 0,
            "id_maps": 0,
        }


# ---------------------------------------------------------------------------
# has_replay() tests
# ---------------------------------------------------------------------------

class TestHasReplay:
    def setup_method(self):
        self._tmpdir = tempfile.mkdtemp()
        self._db_path = _make_db(self._tmpdir)
        self._archive = _make_archive(self._db_path)

    def teardown_method(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_returns_false_when_no_traces(self):
        assert self._archive.has_replay("unknown.example.com") is False

    def test_returns_false_when_only_failed_traces(self):
        _insert_trace(self._db_path, "fail.example.com", "do something", [], success=False)
        assert self._archive.has_replay("fail.example.com") is False

    def test_returns_true_after_successful_trace(self):
        _insert_trace(self._db_path, "ok.example.com", "search for X", [{"action": "click"}], success=True)
        assert self._archive.has_replay("ok.example.com") is True

    def test_returns_true_even_if_some_failed(self):
        """A mix of success and failure still returns True."""
        _insert_trace(self._db_path, "mixed.example.com", "goal A", [], success=False)
        _insert_trace(self._db_path, "mixed.example.com", "goal B", [{"action": "type"}], success=True)
        assert self._archive.has_replay("mixed.example.com") is True

    def test_does_not_cross_contaminate_domains(self):
        """has_replay for domain A must not be affected by domain B traces."""
        _insert_trace(self._db_path, "b.example.com", "goal", [{"a": 1}], success=True)
        assert self._archive.has_replay("a.example.com") is False

    def test_log_execution_makes_has_replay_true(self):
        """log_execution() with success=True should make has_replay return True."""
        self._archive.log_execution("logged.example.com", "my goal", [{"step": 1}], success=True)
        assert self._archive.has_replay("logged.example.com") is True

    def test_log_execution_failure_keeps_has_replay_false(self):
        self._archive.log_execution("fail2.example.com", "goal", [], success=False)
        assert self._archive.has_replay("fail2.example.com") is False

    def test_log_execution_redacted_success_is_not_replay_safe(self):
        self._archive.log_execution(
            "secret.example.com",
            "update secret",
            [{"tool": "api_update", "args": {"api_key": "[REDACTED]"}, "status": "success"}],
            success=True,
        )

        assert self._archive.has_replay("secret.example.com") is False
        assert self._archive.get_replay_plan("secret.example.com", "update secret") is None

        conn = sqlite3.connect(self._db_path)
        try:
            row = conn.execute(
                "SELECT success, replay_safe FROM execution_traces WHERE domain = ?",
                ("secret.example.com",),
            ).fetchone()
        finally:
            conn.close()
        assert row == (1, 0)

    def test_log_execution_replay_safe_false_excludes_replay(self):
        self._archive.log_execution(
            "verified.example.com",
            "click ok",
            [{"tool": "click_ok", "status": "success"}],
            success=True,
            replay_safe=False,
        )

        assert self._archive.has_replay("verified.example.com") is False
        assert self._archive.get_replay_plan("verified.example.com", "click ok") is None


# ---------------------------------------------------------------------------
# get_replay_plan() — token-overlap fallback (no embedding model needed)
# ---------------------------------------------------------------------------

    def test_log_execution_verified_false_excludes_replay(self):
        self._archive.log_execution(
            "verifier-failed.example.com",
            "submit form",
            [{"tool": "submit", "status": "success"}],
            success=True,
            verified=False,
        )

        assert self._archive.has_replay("verifier-failed.example.com") is False
        assert self._archive.get_replay_plan("verifier-failed.example.com", "submit form") is None
        with sqlite3.connect(self._db_path) as conn:
            row = conn.execute(
                "SELECT success, replay_safe, verification_status FROM execution_traces WHERE domain = ?",
                ("verifier-failed.example.com",),
            ).fetchone()

        assert row == (1, 0, "failed")

    def test_log_execution_requires_verification_excludes_unverified_trace(self):
        self._archive.log_execution(
            "verifier-required.example.com",
            "book ticket",
            [{"tool": "book", "status": "success"}],
            success=True,
            require_verification=True,
        )

        assert self._archive.has_replay("verifier-required.example.com") is False
        with sqlite3.connect(self._db_path) as conn:
            row = conn.execute(
                "SELECT replay_safe, verification_status FROM execution_traces WHERE domain = ?",
                ("verifier-required.example.com",),
            ).fetchone()

        assert row == (0, "unverified")

    def test_log_execution_verified_true_satisfies_required_verification(self):
        self._archive.log_execution(
            "verifier-passed.example.com",
            "book ticket",
            [{"tool": "book", "status": "success"}],
            success=True,
            verified=True,
            require_verification=True,
        )

        assert self._archive.has_replay("verifier-passed.example.com") is True
        assert self._archive.get_replay_plan("verifier-passed.example.com", "book ticket") == [
            {"tool": "book", "status": "success"}
        ]
        with sqlite3.connect(self._db_path) as conn:
            row = conn.execute(
                "SELECT replay_safe, verification_status FROM execution_traces WHERE domain = ?",
                ("verifier-passed.example.com",),
            ).fetchone()

        assert row == (1, "passed")

    def test_get_replay_plan_filters_by_current_fingerprint_when_provided(self):
        matching_plan = [{"tool": "extract_current", "status": "success"}]
        stale_plan = [{"tool": "extract_stale", "status": "success"}]
        self._archive.log_execution(
            "fingerprint.example.com",
            "extract page",
            stale_plan,
            success=True,
            fingerprint_hash="fp-old",
        )
        self._archive.log_execution(
            "fingerprint.example.com",
            "extract page",
            matching_plan,
            success=True,
            fingerprint_hash="fp-current",
        )

        assert self._archive.has_replay("fingerprint.example.com", current_fingerprint="fp-current") is True
        assert self._archive.get_replay_plan(
            "fingerprint.example.com",
            "extract page",
            min_similarity=0.9,
            current_fingerprint="fp-current",
        ) == matching_plan
        assert self._archive.get_replay_plan(
            "fingerprint.example.com",
            "extract page",
            min_similarity=0.9,
            current_fingerprint="fp-missing",
        ) is None

    def test_current_fingerprint_excludes_legacy_unfingerprinted_trace(self):
        plan = [{"tool": "legacy_extract", "status": "success"}]
        self._archive.log_execution(
            "legacy-fingerprint.example.com",
            "extract page",
            plan,
            success=True,
        )

        assert self._archive.has_replay("legacy-fingerprint.example.com") is True
        assert self._archive.get_replay_plan(
            "legacy-fingerprint.example.com",
            "extract page",
            min_similarity=0.9,
        ) == plan
        assert self._archive.has_replay(
            "legacy-fingerprint.example.com",
            current_fingerprint="fp-current",
        ) is False
        assert self._archive.get_replay_plan(
            "legacy-fingerprint.example.com",
            "extract page",
            min_similarity=0.9,
            current_fingerprint="fp-current",
        ) is None

    def test_log_execution_persists_fingerprint_hash(self):
        self._archive.log_execution(
            "fingerprint-store.example.com",
            "extract page",
            [{"tool": "extract", "status": "success"}],
            success=True,
            fingerprint_hash="fp-store",
        )

        with sqlite3.connect(self._db_path) as conn:
            row = conn.execute(
                "SELECT trace_fingerprint_hash FROM execution_traces WHERE domain = ?",
                ("fingerprint-store.example.com",),
            ).fetchone()

        assert row == ("fp-store",)


class TestGetReplayPlanTokenFallback:
    """Tests that exercise the token-overlap path (model forced to None)."""

    def setup_method(self):
        self._tmpdir = tempfile.mkdtemp()
        self._db_path = _make_db(self._tmpdir)
        self._archive = _make_archive(self._db_path)
        # Force token-overlap path by disabling the embedding model
        self._archive.vector_store.model = None

    def teardown_method(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_returns_none_for_unknown_domain(self):
        result = self._archive.get_replay_plan("nope.com", "some goal")
        assert result is None

    def test_returns_none_when_only_failed_traces(self):
        _insert_trace(self._db_path, "fail.com", "do task X", [{"action": "click"}], success=False)
        result = self._archive.get_replay_plan("fail.com", "do task X")
        assert result is None

    def test_returns_plan_for_exact_goal_match(self):
        plan = [{"action": "navigate", "url": "https://example.com"}, {"action": "fill"}]
        _insert_trace(self._db_path, "exact.com", "login to account", plan, success=True)

        result = self._archive.get_replay_plan("exact.com", "login to account")
        assert result is not None
        assert result == plan

    def test_returns_plan_for_similar_goal(self):
        """High token-overlap should trigger replay."""
        plan = [{"step": "search item"}]
        _insert_trace(self._db_path, "shop.com", "search for blue shoes online", plan, success=True)

        # Same key tokens, different surface form
        result = self._archive.get_replay_plan("shop.com", "search for blue shoes", min_similarity=0.4)
        assert result is not None
        assert result == plan

    def test_returns_none_below_min_similarity(self):
        plan = [{"step": "buy"}]
        _insert_trace(self._db_path, "shop2.com", "buy red hat", plan, success=True)

        # Very different goal — similarity will be low
        result = self._archive.get_replay_plan("shop2.com", "delete account completely", min_similarity=0.5)
        assert result is None

    def test_returns_best_matching_trace(self):
        """When multiple traces exist, the one with the highest similarity is returned."""
        plan_a = [{"step": "plan_a"}]
        plan_b = [{"step": "plan_b"}]
        _insert_trace(self._db_path, "multi.com", "book a flight ticket", plan_a, success=True)
        _insert_trace(self._db_path, "multi.com", "search for hotel rooms", plan_b, success=True)

        # Goal is much closer to plan_a's stored goal
        result = self._archive.get_replay_plan("multi.com", "book a flight", min_similarity=0.2)
        assert result == plan_a

    def test_handles_empty_action_sequence(self):
        """An empty action_sequence [] should still be returned."""
        _insert_trace(self._db_path, "empty.com", "noop task", [], success=True)
        result = self._archive.get_replay_plan("empty.com", "noop task", min_similarity=0.5)
        assert result == []

    def test_handles_corrupted_json_gracefully(self):
        """Corrupt JSON in action_sequence_json must not raise; returns None."""
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute(
                "INSERT INTO execution_traces (domain, goal, action_sequence_json, success) "
                "VALUES (?, ?, ?, 1)",
                ("corrupt.com", "do task", "NOT VALID JSON {{{"),
            )
            conn.commit()
        finally:
            conn.close()

        result = self._archive.get_replay_plan("corrupt.com", "do task", min_similarity=0.5)
        assert result is None

    def test_min_similarity_zero_always_returns_best(self):
        """min_similarity=0.0 should return a plan even for completely different goals."""
        plan = [{"action": "xyz"}]
        _insert_trace(self._db_path, "zero.com", "alpha beta gamma", plan, success=True)
        result = self._archive.get_replay_plan("zero.com", "completely different", min_similarity=0.0)
        assert result is not None

    def test_min_similarity_one_requires_perfect_match(self):
        """min_similarity=1.0 only returns a plan for an identical goal."""
        plan = [{"action": "xyz"}]
        _insert_trace(self._db_path, "perfect.com", "exact goal text here", plan, success=True)

        # Identical goal → similarity = 1.0
        result = self._archive.get_replay_plan("perfect.com", "exact goal text here", min_similarity=1.0)
        assert result == plan

        # Slightly different → should fail
        result2 = self._archive.get_replay_plan("perfect.com", "exact goal text", min_similarity=1.0)
        assert result2 is None


# ---------------------------------------------------------------------------
# get_replay_plan() — embedding path (patched model)
# ---------------------------------------------------------------------------

class TestGetReplayPlanEmbedding:
    """Tests that patch the embedding model to exercise the cosine-similarity path."""

    def setup_method(self):
        self._tmpdir = tempfile.mkdtemp()
        self._db_path = _make_db(self._tmpdir)
        self._archive = _make_archive(self._db_path)

    def teardown_method(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _mock_model_with_embeddings(self, embeddings_map: Dict[str, List[float]]):
        """Return a mock SentenceTransformer that returns predetermined embeddings."""
        import numpy as np

        model = MagicMock()

        def _encode(texts, **kwargs):
            if isinstance(texts, str):
                vec = embeddings_map.get(texts, [0.0] * 4)
                return np.array(vec, dtype=np.float32)
            # batch call (list of strings)
            return np.array(
                [embeddings_map.get(t, [0.0] * 4) for t in texts],
                dtype=np.float32,
            )

        model.encode.side_effect = _encode
        return model

    def test_embedding_model_path_selects_best(self):
        """When an embedding model is present, cosine similarity is used."""

        plan_a = [{"step": "a"}]
        plan_b = [{"step": "b"}]
        _insert_trace(self._db_path, "emb.com", "goal alpha", plan_a, success=True)
        _insert_trace(self._db_path, "emb.com", "goal beta", plan_b, success=True)

        # Assign embeddings so query is closer to "goal alpha"
        emb_map = {
            "current goal alpha variant": [1.0, 0.0, 0.0, 0.0],
            "goal alpha": [0.9, 0.1, 0.0, 0.0],
            "goal beta": [0.0, 0.0, 0.0, 1.0],
        }
        self._archive.vector_store.model = self._mock_model_with_embeddings(emb_map)

        result = self._archive.get_replay_plan(
            "emb.com", "current goal alpha variant", min_similarity=0.5
        )
        assert result == plan_a

    def test_embedding_model_fallback_on_exception(self):
        """If the embedding model raises, should fall back to token-overlap."""
        plan = [{"step": "fallback"}]
        _insert_trace(self._db_path, "err.com", "find the product", plan, success=True)

        bad_model = MagicMock()
        bad_model.encode.side_effect = RuntimeError("model exploded")
        self._archive.vector_store.model = bad_model

        # Token-overlap should still find a match
        result = self._archive.get_replay_plan("err.com", "find the product", min_similarity=0.5)
        assert result == plan

    def test_zero_norm_query_does_not_raise(self):
        """A zero-norm query embedding should not raise and should return None (score=0)."""

        plan = [{"step": "zero"}]
        _insert_trace(self._db_path, "zero_norm.com", "some goal", plan, success=True)

        emb_map = {
            "query with zero norm": [0.0, 0.0, 0.0, 0.0],
            "some goal": [1.0, 0.0, 0.0, 0.0],
        }
        self._archive.vector_store.model = self._mock_model_with_embeddings(emb_map)

        # score = 0.0 < default min_similarity 0.6 → None
        result = self._archive.get_replay_plan("zero_norm.com", "query with zero norm")
        assert result is None


# ---------------------------------------------------------------------------
# token_overlap_similarity() — static method
# ---------------------------------------------------------------------------

class TestTokenOverlapSimilarity:
    def test_identical_strings(self):
        sim = KnowledgeArchive._token_overlap_similarity("book a flight", "book a flight")
        assert sim == 1.0

    def test_disjoint_strings(self):
        sim = KnowledgeArchive._token_overlap_similarity("alpha beta", "gamma delta")
        assert sim == 0.0

    def test_partial_overlap(self):
        sim = KnowledgeArchive._token_overlap_similarity("book a flight ticket", "book a train ticket")
        # intersection = {book, a, ticket} = 3 tokens
        # union = {book, a, flight, ticket, train} = 5 tokens  → 3/5 = 0.6
        assert abs(sim - 0.6) < 1e-9

    def test_both_empty(self):
        sim = KnowledgeArchive._token_overlap_similarity("", "")
        assert sim == 0.0

    def test_one_empty(self):
        sim = KnowledgeArchive._token_overlap_similarity("hello world", "")
        assert sim == 0.0

    def test_case_insensitive(self):
        sim = KnowledgeArchive._token_overlap_similarity("Search Books", "search books")
        assert sim == 1.0


# ---------------------------------------------------------------------------
# ANN module flags
# ---------------------------------------------------------------------------

class TestANNFlags:
    """Ensure the ANN availability flags are importable booleans."""

    def test_flags_are_bool(self):
        assert isinstance(FAISS_AVAILABLE, bool)
        assert isinstance(SQLITE_VEC_AVAILABLE, bool)
        assert isinstance(SQLITE_VSS_AVAILABLE, bool)
        assert isinstance(ANN_AVAILABLE, bool)

    def test_ann_available_is_disjunction(self):
        expected = FAISS_AVAILABLE or SQLITE_VEC_AVAILABLE or SQLITE_VSS_AVAILABLE
        assert ANN_AVAILABLE == expected


# ---------------------------------------------------------------------------
# VectorStore._search_brute_force — zero-norm guard
# ---------------------------------------------------------------------------

class TestVectorStoreBruteForce:
    def setup_method(self):
        self._tmpdir = tempfile.mkdtemp()
        self._db_path = os.path.join(self._tmpdir, "vs_bf.db")
        self._vs = VectorStore(self._db_path)

    def teardown_method(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    @pytest.mark.skipif(not NUMPY_AVAILABLE, reason="numpy required")
    def test_zero_norm_query_returns_zero_similarity(self):
        import numpy as np

        tools = [{"name": "search", "description": "search tool"}]
        good_emb = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        rows = [("search", good_emb.tobytes())]

        zero_query = np.zeros(4, dtype=np.float32)
        # Should not raise; "search" gets similarity 0.0 and is still returned
        result = self._vs._search_brute_force(zero_query, rows, tools, top_k=5)
        assert result == [{"name": "search", "description": "search tool"}]

    @pytest.mark.skipif(not NUMPY_AVAILABLE, reason="numpy required")
    def test_zero_norm_stored_emb_returns_zero_similarity(self):
        import numpy as np

        tools = [{"name": "click", "description": "click action"}]
        zero_emb = np.zeros(4, dtype=np.float32)
        rows = [("click", zero_emb.tobytes())]

        query = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        result = self._vs._search_brute_force(query, rows, tools, top_k=5)
        assert result == [{"name": "click", "description": "click action"}]

    @pytest.mark.skipif(not NUMPY_AVAILABLE, reason="numpy required")
    def test_brute_force_top_k_limit(self):
        import numpy as np

        tools = [{"name": f"t{i}", "description": f"d{i}"} for i in range(5)]
        rows = [
            (f"t{i}", np.array([float(i), 0.0, 0.0, 0.0], dtype=np.float32).tobytes())
            for i in range(5)
        ]
        query = np.array([4.0, 0.0, 0.0, 0.0], dtype=np.float32)
        result = self._vs._search_brute_force(query, rows, tools, top_k=3)
        assert len(result) == 3


# ---------------------------------------------------------------------------
# VectorStore.search — no model returns empty list
# ---------------------------------------------------------------------------

class TestVectorStoreSearchNoModel:
    def setup_method(self):
        self._tmpdir = tempfile.mkdtemp()
        self._db_path = os.path.join(self._tmpdir, "vs_nm.db")
        self._vs = VectorStore(self._db_path)
        self._vs.model = None  # Force no model

    def teardown_method(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_search_returns_empty_list_when_no_model(self):
        tools = [{"name": "t1", "description": "d1"}]
        result = self._vs.search("example.com", "some query", tools)
        assert result == []


# ---------------------------------------------------------------------------
# Integration: log_execution + get_replay_plan round-trip
# ---------------------------------------------------------------------------

class TestLogAndReplayRoundTrip:
    def setup_method(self):
        self._tmpdir = tempfile.mkdtemp()
        self._db_path = _make_db(self._tmpdir)
        self._archive = _make_archive(self._db_path)
        # Use token-overlap path for deterministic tests (no ML model needed)
        self._archive.vector_store.model = None

    def teardown_method(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_roundtrip_success(self):
        plan = [{"action": "navigate"}, {"action": "click", "selector": "#btn"}]
        self._archive.log_execution("roundtrip.com", "click the button", plan, success=True)

        assert self._archive.has_replay("roundtrip.com")
        result = self._archive.get_replay_plan("roundtrip.com", "click the button", min_similarity=0.9)
        assert result == plan

    def test_failed_traces_not_replayed(self):
        plan = [{"action": "bad_plan"}]
        self._archive.log_execution("failed.com", "do something bad", plan, success=False)

        assert not self._archive.has_replay("failed.com")
        result = self._archive.get_replay_plan("failed.com", "do something bad")
        assert result is None

    def test_multiple_traces_returns_most_similar(self):
        plan_old = [{"action": "old"}]
        plan_new = [{"action": "new"}]
        self._archive.log_execution("multi2.com", "fill the login form", plan_old, success=True)
        self._archive.log_execution("multi2.com", "submit the login form", plan_new, success=True)

        # "fill login form" should match plan_old more closely
        result = self._archive.get_replay_plan("multi2.com", "fill login form", min_similarity=0.3)
        assert result == plan_old
