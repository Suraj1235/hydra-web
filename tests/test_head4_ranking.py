"""Tests for head4_schema.py goal-driven relevance ranking.

These tests cover:
(a) _tokenise_goal helper
(b) _relevance_score helper
(c) compile_schema with goal= ranks high-relevance tools first (survive
    truncation when budget is tight)
(d) compile_schema without goal= prioritises interactive (type/click) tools
(e) Invariants that must hold in all modes: helpers always present,
    schema_version stamped, no duplicate names, MAX_TOOLS_HARD respected.
"""

import pytest
from hydra_aci.heads.head4_schema import (
    SchemaEngine,
    _tokenise_goal,
    _relevance_score,
    _helper_tools,
    _GOAL_NAME_WEIGHT,
    _GOAL_DESC_WEIGHT,
    SCHEMA_VERSION,
)


# ---------------------------------------------------------------------------
# Fixtures / shared helpers
# ---------------------------------------------------------------------------

def _make_button(label: str) -> dict:
    return {"role": "button", "name": label, "children": []}


def _make_textbox(name: str, placeholder: str = "") -> dict:
    return {"role": "textbox", "name": name, "placeholder": placeholder, "children": []}


def _make_link(label: str) -> dict:
    return {"role": "link", "name": label, "children": []}


def _helper_names() -> set:
    return {h["name"] for h in _helper_tools()}


def _dynamic_tools(tools: list) -> list:
    hn = _helper_names()
    return [t for t in tools if t["name"] not in hn]


# ---------------------------------------------------------------------------
# (a) _tokenise_goal
# ---------------------------------------------------------------------------

class TestTokeniseGoal:
    def test_basic_split(self):
        tokens = _tokenise_goal("search product")
        assert "search" in tokens
        assert "product" in tokens

    def test_stop_words_removed(self):
        tokens = _tokenise_goal("find the best product in the store")
        assert "the" not in tokens
        assert "in" not in tokens
        assert "find" in tokens
        assert "best" in tokens
        assert "product" in tokens
        assert "store" in tokens

    def test_case_insensitive(self):
        tokens = _tokenise_goal("SEARCH Product LOGIN")
        assert "search" in tokens
        assert "product" in tokens
        assert "login" in tokens

    def test_punctuation_stripped(self):
        tokens = _tokenise_goal("log-in / sign_up form!")
        assert "log" in tokens
        assert "in" not in tokens  # stop word
        assert "sign" in tokens
        assert "form" in tokens
        # "/" is stripped as punctuation so we get individual word tokens
        assert "/" not in tokens
        assert "!" not in tokens

    def test_deduplication(self):
        tokens = _tokenise_goal("login login login")
        assert tokens.count("login") == 1

    def test_empty_string(self):
        tokens = _tokenise_goal("")
        assert tokens == []

    def test_only_stop_words(self):
        tokens = _tokenise_goal("the and or but")
        assert tokens == []

    def test_numeric_tokens_kept(self):
        tokens = _tokenise_goal("enter 12345 code")
        assert "12345" in tokens
        assert "enter" in tokens
        assert "code" in tokens


# ---------------------------------------------------------------------------
# (b) _relevance_score
# ---------------------------------------------------------------------------

class TestRelevanceScore:
    def _tool(self, name: str, description: str = "") -> dict:
        return {"name": name, "description": description}

    def test_zero_score_empty_tokens(self):
        tool = self._tool("click_login", "Clicks the login button")
        assert _relevance_score(tool, []) == 0.0

    def test_name_match_contributes_name_weight(self):
        tool = self._tool("click_login")
        score = _relevance_score(tool, ["login"])
        assert score == pytest.approx(_GOAL_NAME_WEIGHT)

    def test_desc_match_contributes_desc_weight(self):
        tool = self._tool("click_submit", "Logs the user into the portal")
        score = _relevance_score(tool, ["logs"])
        # "logs" should match in description but NOT in name
        assert score == pytest.approx(_GOAL_DESC_WEIGHT)

    def test_name_and_desc_match_both_counted(self):
        tool = self._tool("input_search", "Fills the search box with text")
        score = _relevance_score(tool, ["search"])
        # matches in name AND description
        assert score == pytest.approx(_GOAL_NAME_WEIGHT + _GOAL_DESC_WEIGHT)

    def test_multiple_tokens_scores_sum(self):
        tool = self._tool("input_email", "Fills the email address field")
        score = _relevance_score(tool, ["email", "address"])
        # "email" matches name+desc; "address" matches desc only
        expected = (_GOAL_NAME_WEIGHT + _GOAL_DESC_WEIGHT) + _GOAL_DESC_WEIGHT
        assert score == pytest.approx(expected)

    def test_no_match_returns_zero(self):
        tool = self._tool("click_cancel", "Cancels the operation")
        score = _relevance_score(tool, ["login", "submit"])
        assert score == 0.0

    def test_name_weight_greater_than_desc_weight(self):
        """Name matches should be valued more than description matches."""
        assert _GOAL_NAME_WEIGHT > _GOAL_DESC_WEIGHT

    def test_partial_substring_match(self):
        """Token 'log' should match tool name 'click_logout'."""
        tool = self._tool("click_logout", "Ends the user session")
        score = _relevance_score(tool, ["log"])
        assert score > 0.0


# ---------------------------------------------------------------------------
# (c) compile_schema with goal=
# ---------------------------------------------------------------------------

class TestGoalDrivenRanking:
    def _engine(self):
        return SchemaEngine()

    def test_goal_relevant_tool_survives_tight_budget(self):
        """When budget is tight, the goal-relevant tool should be selected over
        an irrelevant one that appears earlier in the DOM."""
        # Irrelevant tools come first in the DOM; relevant one is last.
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [
                _make_button("Cancel"),       # DOM first — irrelevant to 'search'
                _make_button("Help"),          # irrelevant
                _make_button("Search"),        # DOM last — most relevant
            ],
        }
        engine = self._engine()
        # Very tight budget: only ~1 dynamic tool can survive
        # click_cancel and click_search are roughly same size, so 1 dynamic fits
        tools = engine.compile_schema(tree, max_tokens=80, goal="search products")
        dynamic = _dynamic_tools(tools)
        dynamic_names = [t["name"] for t in dynamic]
        # The search button must have been ranked first and survived
        assert any("search" in n for n in dynamic_names), (
            f"Expected search-related tool in {dynamic_names}"
        )

    def test_goal_ranking_multiple_matching_tools(self):
        """All tools matching the goal should appear before non-matching ones."""
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [
                _make_button("Cancel"),
                _make_button("Back"),
                _make_textbox("Search query"),
                _make_button("Search"),
            ],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree, goal="search")
        dynamic = _dynamic_tools(tools)
        names = [t["name"] for t in dynamic]

        # Find the index of any search-related tool vs non-search tools
        search_indices = [i for i, n in enumerate(names) if "search" in n]
        non_search_indices = [i for i, n in enumerate(names) if "search" not in n]

        # All search-related tools should come before all non-search tools
        if search_indices and non_search_indices:
            assert max(search_indices) < min(non_search_indices), (
                f"Search tools not ranked before non-search tools. Names: {names}"
            )

    def test_helpers_always_appended_with_goal(self):
        """The 5 static helpers must appear at the end regardless of goal."""
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [_make_button("Login")],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree, goal="login to account")
        returned_names = {t["name"] for t in tools}
        for h in _helper_tools():
            assert h["name"] in returned_names

    def test_goal_helpers_at_end(self):
        """Helpers are appended AFTER dynamic tools, not intermixed."""
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [_make_button("OK")],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree, goal="confirm ok action")
        helper_names = _helper_names()
        # Find the index of the first helper
        first_helper_idx = next(
            i for i, t in enumerate(tools) if t["name"] in helper_names
        )
        # All tools after first helper must also be helpers
        for t in tools[first_helper_idx:]:
            assert t["name"] in helper_names, (
                f"Non-helper '{t['name']}' found after first helper"
            )

    def test_schema_version_stamped_with_goal(self):
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [_make_button("Submit")],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree, goal="submit form")
        for tool in tools:
            assert tool.get("schema_version") == SCHEMA_VERSION

    def test_no_duplicate_names_with_goal(self):
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [
                _make_button("Login"),
                _make_button("Login"),
                _make_textbox("Username"),
            ],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree, goal="login username")
        names = [t["name"] for t in tools]
        assert len(names) == len(set(names)), f"Duplicates in {names}"

    def test_max_tools_ceiling_respected_with_goal(self):
        children = [_make_button(f"Item {i}") for i in range(20)]
        tree = {"role": "RootWebArea", "name": "T", "children": children}
        engine = self._engine()
        tools = engine.compile_schema(tree, max_tools=8, goal="item selection")
        assert len(tools) <= 8

    def test_goal_none_and_goal_empty_differ(self):
        """Passing goal=None is distinct from passing goal='' (empty string triggers
        goal path but with no tokens, so all tools score 0 and order is stable)."""
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [_make_button("Foo"), _make_button("Bar")],
        }
        engine = self._engine()
        tools_no_goal = engine.compile_schema(tree)
        tools_empty_goal = engine.compile_schema(tree, goal="")
        # Both should return the same number of tools (all fit in default budget)
        assert len(tools_no_goal) == len(tools_empty_goal)

    def test_goal_with_api_tools_ranks_them_too(self):
        """API tools should also be ranked by goal relevance."""
        tree = {"role": "RootWebArea", "name": "T", "children": []}
        api_tools = [
            {
                "name": "fetch_user_profile",
                "description": "Fetches the user's profile data from the API",
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "delete_account",
                "description": "Permanently deletes the user account",
                "parameters": {"type": "object", "properties": {}},
            },
        ]
        engine = self._engine()
        # Very tight budget so only one can survive
        tools = engine.compile_schema(
            tree, api_tools=api_tools, max_tokens=80, goal="fetch user"
        )
        dynamic = _dynamic_tools(tools)
        dynamic_names = [t["name"] for t in dynamic]
        # fetch_user_profile is more relevant; it should survive
        assert any("fetch" in n or "user" in n for n in dynamic_names), (
            f"Expected relevant API tool in {dynamic_names}"
        )

    def test_goal_relevance_tie_prefers_higher_confidence_tool(self):
        """When relevance ties, higher descriptor confidence should survive."""
        tree = {"role": "RootWebArea", "name": "T", "children": []}
        api_tools = [
            {
                "name": "report_unverified",
                "description": "Fetch report data",
                "parameters": {"type": "object", "properties": {}},
                "meta": {
                    "action": "api_call",
                    "method": "GET",
                    "url": "https://api.example.com/report/unverified",
                    "confidence": 0.25,
                },
            },
            {
                "name": "report_verified",
                "description": "Fetch report data",
                "parameters": {"type": "object", "properties": {}},
                "meta": {
                    "action": "api_call",
                    "method": "GET",
                    "url": "https://api.example.com/report/verified",
                    "confidence": 0.95,
                },
            },
        ]

        tools = self._engine().compile_schema(
            tree, api_tools=api_tools, max_tokens=60, goal="report"
        )

        dynamic_names = [t["name"] for t in _dynamic_tools(tools)]
        assert dynamic_names == ["report_verified"]

    def test_goal_relevance_tie_prefers_read_over_remote_mutation(self):
        """Equally relevant read tools should outrank destructive remote writes."""
        tree = {"role": "RootWebArea", "name": "T", "children": []}
        api_tools = [
            {
                "name": "account_delete",
                "description": "Manage account data",
                "parameters": {"type": "object", "properties": {}},
                "meta": {
                    "action": "api_call",
                    "method": "DELETE",
                    "url": "https://api.example.com/account",
                },
            },
            {
                "name": "account_fetch",
                "description": "Manage account data",
                "parameters": {"type": "object", "properties": {}},
                "meta": {
                    "action": "api_call",
                    "method": "GET",
                    "url": "https://api.example.com/account",
                },
            },
        ]

        tools = self._engine().compile_schema(
            tree, api_tools=api_tools, max_tokens=60, goal="account"
        )

        dynamic_names = [t["name"] for t in _dynamic_tools(tools)]
        assert dynamic_names == ["account_fetch"]

    def test_high_relevance_score_with_name_match_dominates(self):
        """A tool whose name exactly matches the goal token should beat one
        where only the description matches."""
        goal_tokens = ["checkout"]
        tool_name_match = {"name": "click_checkout", "description": "Proceeds to payment"}
        tool_desc_match = {"name": "click_proceed", "description": "Goes to checkout flow"}

        score_name = _relevance_score(tool_name_match, goal_tokens)
        score_desc = _relevance_score(tool_desc_match, goal_tokens)

        assert score_name > score_desc


# ---------------------------------------------------------------------------
# (d) compile_schema without goal= — interactive priority
# ---------------------------------------------------------------------------

class TestNoGoalInteractivePriority:
    def _engine(self):
        return SchemaEngine()

    def test_interactive_tools_survive_tight_budget(self):
        """When no goal is given, type/click tools are prioritised over API tools
        that don't have an interactive action meta field."""
        # Mix: one interactive-like button + one pure API tool
        api_tools = [
            {
                "name": "api_analytics_report",
                "description": "Fetches analytics report",
                "parameters": {"type": "object", "properties": {}},
                # No meta.action — will be treated as low-priority
            },
        ]
        interactive_tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [
                _make_button("Submit"),  # action=click — high priority
            ],
        }
        engine = self._engine()
        # Tight budget: fits roughly 1 dynamic tool
        tools = engine.compile_schema(interactive_tree, api_tools=api_tools, max_tokens=80)
        dynamic = _dynamic_tools(tools)
        dynamic_names = [t["name"] for t in dynamic]
        # The interactive click_submit should win over api_analytics_report
        assert any("submit" in n for n in dynamic_names), (
            f"Expected submit tool to win tight budget; got {dynamic_names}"
        )

    def test_no_goal_type_actions_present_before_non_interactive(self):
        """Without a goal, input (type) tools appear before non-interactive API tools."""
        api_tools = [
            {
                "name": "get_metadata",
                "description": "Returns page metadata",
                "parameters": {"type": "object", "properties": {}},
            },
        ]
        interactive_tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [_make_textbox("Query")],
        }
        engine = self._engine()
        tools = engine.compile_schema(interactive_tree, api_tools=api_tools)
        dynamic = _dynamic_tools(tools)
        names = [t["name"] for t in dynamic]

        input_idx = next((i for i, n in enumerate(names) if n.startswith("input_")), None)
        meta_idx = next((i for i, n in enumerate(names) if n == "get_metadata"), None)

        if input_idx is not None and meta_idx is not None:
            assert input_idx < meta_idx, (
                f"Expected input tool before non-interactive; got {names}"
            )

    def test_no_goal_non_interactive_tools_prefer_higher_confidence(self):
        """Without a goal, confidence should rank non-interactive structured tools."""
        tree = {"role": "RootWebArea", "name": "T", "children": []}
        api_tools = [
            {
                "name": "low_confidence_feed",
                "description": "Fetch feed",
                "parameters": {"type": "object", "properties": {}},
                "meta": {
                    "action": "api_call",
                    "method": "GET",
                    "url": "https://api.example.com/feed/low",
                    "confidence": 0.2,
                },
            },
            {
                "name": "high_confidence_feed",
                "description": "Fetch feed",
                "parameters": {"type": "object", "properties": {}},
                "meta": {
                    "action": "api_call",
                    "method": "GET",
                    "url": "https://api.example.com/feed/high",
                    "confidence": 0.9,
                },
            },
        ]

        tools = self._engine().compile_schema(tree, api_tools=api_tools, max_tokens=60)

        dynamic_names = [t["name"] for t in _dynamic_tools(tools)]
        assert dynamic_names == ["high_confidence_feed"]

    def test_no_goal_helpers_still_appended(self):
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [_make_button("OK")],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree)
        returned_names = {t["name"] for t in tools}
        for h in _helper_tools():
            assert h["name"] in returned_names

    def test_no_goal_schema_version_stamped(self):
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [_make_button("OK")],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree)
        for tool in tools:
            assert tool.get("schema_version") == SCHEMA_VERSION


# ---------------------------------------------------------------------------
# (e) Public-API backward compatibility
# ---------------------------------------------------------------------------

class TestBackwardCompatibility:
    def _engine(self):
        return SchemaEngine()

    def test_compile_schema_no_new_args_still_works(self):
        """Calling compile_schema with only the original positional arg works."""
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [_make_button("Submit")],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree)
        assert len(tools) >= 1

    def test_compile_schema_keyword_args_still_work(self):
        """All original keyword args still work alongside the new goal= param."""
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [_make_button("Go")],
        }
        engine = self._engine()
        tools = engine.compile_schema(
            tree,
            api_tools=None,
            max_tokens=10_000,
            max_tools=50,
            goal=None,
        )
        assert len(tools) >= 1

    def test_goal_none_matches_pre_existing_behaviour(self):
        """goal=None should produce the same tools as not passing goal at all."""
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [_make_button("Alpha"), _make_button("Beta")],
        }
        engine = self._engine()
        tools_default = engine.compile_schema(tree)
        tools_explicit_none = engine.compile_schema(tree, goal=None)

        # Same names and same count
        assert {t["name"] for t in tools_default} == {t["name"] for t in tools_explicit_none}
        assert len(tools_default) == len(tools_explicit_none)
