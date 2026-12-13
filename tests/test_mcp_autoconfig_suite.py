"""The rules ``benchmarks/live/mcp_autoconfig_suite.py`` grades a live run by.

A live suite cannot be its own regression test -- it needs the network, and it
takes an hour. What CAN be tested offline is the part that decides what the
live numbers mean: which tool is safe to call unattended, what arguments it is
called with, whether the answer counts as an answer, and whether the headline
can be padded. Those are the three rules plus the summary, and they are the
whole difference between a measurement and a press release.
"""

import sys
from pathlib import Path

import pytest

_LIVE = Path(__file__).resolve().parents[1] / "benchmarks" / "live"
if str(_LIVE) not in sys.path:
    sys.path.insert(0, str(_LIVE))

from mcp_autoconfig_servers import CANDIDATES  # noqa: E402
from mcp_autoconfig_suite import (  # noqa: E402
    ENVIRONMENTAL,
    FAIL,
    NEEDS_AUTH,
    NO_READ_ONLY_TOOL,
    PASS,
    build_result_row,
    choose_read_only_tool,
    expand_selector,
    is_local_breakage,
    judge_response,
    response_text,
    side_effect_of,
    summarize,
    synthesize_arguments,
)


def _tool(name, *, required=None, properties=None, annotations=None, description=""):
    schema = {"type": "object", "properties": properties or {}}
    if required is not None:
        schema["required"] = required
    tool = {"name": name, "description": description, "inputSchema": schema}
    if annotations is not None:
        tool["annotations"] = annotations
    return tool


# -- rule 1: which tool may be called at all --------------------------------


def test_a_mutating_tool_is_never_chosen_even_when_it_is_the_only_one():
    """No callable read-only tool is a RESULT, not a licence to call a writer."""

    catalog = [
        _tool("create_entities", required=["entities"],
              properties={"entities": {"type": "array", "items": {"type": "string"}}},
              annotations={"readOnlyHint": False}),
        _tool("delete_entities", required=["entityNames"],
              properties={"entityNames": {"type": "array", "items": {"type": "string"}}},
              annotations={"readOnlyHint": False, "destructiveHint": True}),
    ]
    assert choose_read_only_tool(catalog) is None


def test_the_zero_argument_annotated_reader_wins_over_a_synthesized_one():
    catalog = [
        _tool("search_nodes", required=["query"], properties={"query": {"type": "string"}},
              annotations={"readOnlyHint": True}),
        _tool("read_graph", annotations={"readOnlyHint": True}),
        _tool("create_relations", required=["relations"],
              properties={"relations": {"type": "array", "items": {"type": "string"}}}),
    ]
    choice = choose_read_only_tool(catalog)
    assert choice["tool"] == "read_graph"
    assert choice["arguments"] == {}
    assert choice["args_source"] == "none"


def test_a_servers_read_only_hint_cannot_unlock_a_denied_verb():
    """A third party's annotation may make its tool MORE gated, never less.

    Measured on the live roster: ``https://mcp.browserbase.com/mcp`` exposes
    ``start``/``end`` and nothing else. ``start`` allocates a session on
    somebody else's infrastructure; a suite that runs unattended must not call
    it because the server said the word ``readOnlyHint``.
    """

    catalog = [
        _tool("start", annotations={"readOnlyHint": True}),
        _tool("run_query", annotations={"readOnlyHint": True}),
        _tool("install_package", annotations={"readOnlyHint": True}),
    ]
    assert choose_read_only_tool(catalog) is None


def test_a_tool_that_generates_a_remote_artefact_is_never_called():
    """MEASURED, and this test exists because the suite got it wrong once:
    ``npx -y @antv/mcp-server-chart`` annotates ``generate_histogram_chart``
    read-only, and the first live run CALLED it -- which rendered a chart and
    published it to a third party's CDN. Unattended means unattended."""

    catalog = [
        _tool("generate_histogram_chart", annotations={"readOnlyHint": True}),
        _tool("render_report", annotations={"readOnlyHint": True}),
        _tool("export_dashboard", annotations={"readOnlyHint": True}),
    ]
    assert choose_read_only_tool(catalog) is None


def test_an_unannotated_tool_is_eligible_only_when_its_name_says_retrieval():
    """deepwiki annotates nothing at all; ``read_wiki_structure`` still reads."""

    # Zero-required-args fixtures: this test is about NAME eligibility, and the
    # probe may only call argument-free tools (binding O4 ruling -- inventing an
    # argument makes verification a side effect). The real deepwiki tools all
    # require `repoName`, which is why that server is now unprovable by a tool
    # call; that is asserted in test_the_probe_invents_no_arguments.
    catalog = [
        _tool("frobnicate", required=[], annotations=None),
        _tool("read_wiki_structure", required=[], annotations=None),
    ]
    choice = choose_read_only_tool(catalog)
    assert choice["tool"] == "read_wiki_structure"
    assert choice["annotated_read_only"] is False
    assert choice["arguments"] == {}


# -- rule 2: what arguments the call is made with ---------------------------


def test_a_camelcase_tool_name_is_split_into_words():
    """MEASURED: ``https://mcp.grep.app`` exposes exactly one tool,
    ``searchGitHub``. Splitting on non-alphanumerics alone made it one token,
    ``search`` never matched, and a working single-tool server was recorded
    ``no_read_only_tool`` -- a false negative in the headline's favour of
    nobody."""

    # Argument-free fixture: the token-splitting rule under test is about the
    # NAME. grep.app's real `searchGitHub` requires `query`, so post-ruling it is
    # eligible by name and still not called -- see
    # test_the_probe_invents_no_arguments.
    catalog = [_tool("searchGitHub", required=[])]
    choice = choose_read_only_tool(catalog)
    assert choice is not None and choice["tool"] == "searchGitHub"


def test_a_camelcase_mutation_is_still_denied():
    assert choose_read_only_tool([_tool("createIssue", annotations={"readOnlyHint": True})]) is None


def test_a_plural_retrieval_word_still_counts_as_retrieval():
    """MEASURED: ``uvx mcp-nixos`` exposes ``nix_versions`` and an exact-match
    table recorded a working server ``no_read_only_tool`` over one ``s``."""

    assert choose_read_only_tool([_tool("nix_versions")])["tool"] == "nix_versions"


def test_pure_computation_reads():
    """``uvx mcp-server-calculator`` exposes exactly one tool, ``calculate``.
    Arithmetic mutates nothing."""

    # Arithmetic mutates nothing, so `calculate` passes the SIDE-EFFECT filter.
    # It is still not called: it requires `expression`, and the binding O4 ruling
    # is zero-required-args only, because inventing an argument makes
    # verification a side effect. Both halves are asserted here so the
    # side-effect rule cannot silently regress behind the argument rule.
    demanding = _tool("calculate", required=["expression"],
                      properties={"expression": {"type": "string"}})
    assert side_effect_of(demanding) != "mutation"
    assert choose_read_only_tool([demanding]) is None
    argument_free = _tool("calculate", required=[])
    assert choose_read_only_tool([argument_free])["arguments"] == {}


def test_no_required_parameters_means_no_arguments_and_it_says_so():
    assert synthesize_arguments({"type": "object", "properties": {}}) == ({}, "none")


def test_the_servers_own_schema_beats_the_probe_vocabulary():
    schema = {
        "type": "object",
        "required": ["mode", "limit", "unit"],
        "properties": {
            "mode": {"type": "string", "enum": ["brief", "full"]},
            "limit": {"type": "integer", "minimum": 5},
            "unit": {"type": "string", "default": "metric"},
        },
    }
    arguments, how = synthesize_arguments(schema)
    assert arguments == {"mode": "brief", "limit": 5, "unit": "metric"}
    assert how == "schema"


def test_an_undescribed_required_string_gets_a_generic_probe_value():
    schema = {
        "type": "object",
        "required": ["query", "url", "timezone"],
        "properties": {
            "query": {"type": "string"},
            "url": {"type": "string"},
            "timezone": {"type": "string"},
        },
    }
    arguments, how = synthesize_arguments(schema)
    assert how == "probe_vocabulary"
    assert arguments["url"] == "https://example.com/"
    assert arguments["timezone"] == "UTC"
    assert arguments["query"] == "model context protocol"


def test_a_required_object_with_its_own_required_members_is_unfillable():
    """Guessing a nested shape is how a suite starts fabricating."""

    schema = {
        "type": "object",
        "required": ["filter"],
        "properties": {
            "filter": {"type": "object", "required": ["field", "op"], "properties": {}},
        },
    }
    assert synthesize_arguments(schema) is None


def test_a_filesystem_parameter_is_pointed_at_the_suites_own_scratch_directory():
    schema = {
        "type": "object",
        "required": ["path"],
        "properties": {"path": {"type": "string"}},
    }
    arguments, _ = synthesize_arguments(schema, safe_dir="D:/scratch")
    assert arguments == {"path": "D:/scratch"}


# -- rule 3: whether the answer counts as an answer -------------------------


def test_a_handshake_that_answers_iserror_is_not_a_pass():
    ok, why = judge_response(
        {"content": [{"type": "text", "text": "MCP error -32602: bad input"}], "isError": True}
    )
    assert ok is False
    assert "isError" in why


def test_an_empty_body_is_not_a_pass():
    ok, why = judge_response({"content": []})
    assert ok is False
    assert "empty" in why


def test_a_credential_demand_returned_as_ordinary_text_is_not_a_pass():
    """The exact shape of a server that connects and then serves nothing."""

    ok, why = judge_response(
        {"content": [{"type": "text", "text": "This tool requires an API key. Sign up at ..."}]}
    )
    assert ok is False
    assert "credential" in why


def test_an_error_shaped_body_is_not_a_pass():
    ok, _ = judge_response({"content": [{"type": "text", "text": "Error: repo not found"}]})
    assert ok is False


def test_documentation_text_that_merely_mentions_errors_still_passes():
    """The error scan is anchored on purpose -- an unanchored one would fail
    every documentation server that returns a page about error handling."""

    body = (
        "Handling errors in Workers\n\nWhen a request fails, the runtime raises an "
        "error: use try/catch to recover. Error codes are listed below."
    )
    ok, why = judge_response({"content": [{"type": "text", "text": body}]})
    assert ok is True
    assert "real content" in why


def test_structured_content_alone_is_a_real_answer():
    ok, _ = judge_response({"content": [], "structuredContent": {"entities": []}})
    assert ok is True
    assert response_text({"structuredContent": {"a": 1}}) == '{"a": 1}'


# -- the headline -----------------------------------------------------------


class _Candidate:
    def __init__(self, cid):
        self.id = cid
        self.selector = f"selector-{cid}"
        self.author = f"author-{cid}"
        self.discovered_from = "test"
        self.coverage = "test"
        self.env_keys = ()


def _row(cid, outcome):
    return build_result_row(candidate=_Candidate(cid), outcome=outcome, detail="")


def test_needs_auth_and_environmental_never_inflate_the_headline():
    rows = [
        _row("A", PASS), _row("B", PASS), _row("C", FAIL),
        _row("D", NEEDS_AUTH), _row("E", ENVIRONMENTAL), _row("F", NO_READ_ONLY_TOOL),
    ]
    report = summarize(rows)
    assert report["headline"] == "2 of 3 reachable"
    assert report["candidates"] == 6
    assert report["needs_auth"] == 1
    assert report["environmental"] == 1
    assert report["no_read_only_tool"] == 1
    assert report["buckets"][PASS] == ["A", "B"]


def test_a_row_records_everything_o4_asked_to_see():
    class _Pin:
        pinned_selector = "@scope/server@1.2.3"
        registry = "npm"
        digest = "sha512-abc"

    class _Admission:
        status = "admitted"
        app_name = "memory"
        server_type = "stdio"
        endpoint = None
        probed_endpoints = ()
        pin = _Pin()
        auth_source = "vault:MCP_MEMORY_TOKEN"
        missing_auth_keys = ()
        detail = "9 tools"

    row = build_result_row(
        candidate=_Candidate("A01"),
        outcome=PASS,
        detail="9 chars of real content",
        admission=_Admission(),
        catalog=[{"name": "read_graph"}, {"name": "create_entities"}],
        choice={"tool": "read_graph", "arguments": {}, "args_source": "none",
                "side_effect": "read", "annotated_read_only": True},
        response={"content": [{"type": "text", "text": "{}"}]},
        wall_s=5.5,
        admit_s=4.4,
        call_s=1.1,
    )
    for field in (
        "discovered_from", "transport", "protocol_version", "auth_kind", "auth_resolved",
        "tool_count", "tool_called", "call_arguments", "response", "wall_s", "outcome",
        "pinned", "pin_registry", "pin_digest",
    ):
        assert field in row, field
    assert row["tool_called"] == "read_graph"
    assert row["auth_kind"] == "vault"
    assert row["pinned"] == "@scope/server@1.2.3"
    assert row["wall_s"] == 5.5


def test_an_empty_but_well_formed_answer_passes_and_is_flagged_as_thin():
    """``{"results":[]}`` from Microsoft Learn is a correct answer to an empty
    query AND weak proof the server works. The suite reports both facts and
    lets neither stand in for the other."""

    thin = build_result_row(
        candidate=_Candidate("F06"), outcome=PASS, detail="14 chars",
        response={"content": [{"type": "text", "text": '{"results":[]}'}]},
    )
    fat = build_result_row(
        candidate=_Candidate("F05"), outcome=PASS, detail="lots",
        response={"content": [{"type": "text", "text": "x" * 500}]},
    )
    assert thin["substantive"] is False
    assert fat["substantive"] is True
    assert summarize([thin, fat])["substantive"] == 1
    assert summarize([thin, fat])["headline"] == "2 of 2 reachable"


def test_a_failure_detail_keeps_BOTH_ends_because_the_reason_is_at_the_back():
    """MEASURED: head-only truncation recorded four official uvx servers as
    dying of ``File "<frozen runpy>", line 88`` -- the same uninformative
    prefix for all four -- while the ``ImportError`` line that named the real
    cause fell off the end."""

    detail = "catalog read failed: MCPTransportError: " + ("x" * 3000) + " ImportError: McpError"
    row = build_result_row(candidate=_Candidate("B02"), outcome=ENVIRONMENTAL, detail=detail)
    assert row["detail"].startswith("catalog read failed: MCPTransportError:")
    assert row["detail"].endswith("ImportError: McpError")
    assert len(row["detail"]) < 800


def test_a_full_disk_is_reported_as_our_machine_not_their_server():
    assert is_local_breakage("error: Failed to write to the client cache") is True
    assert is_local_breakage("HTTP 503 from the origin") is False


# -- the roster itself ------------------------------------------------------


def test_the_roster_is_diverse_enough_for_the_number_to_mean_anything():
    """Thirty variations of one template measures one template.

    This test is the roster's own guard: it fails if a later edit quietly
    turns the list into clones of whatever happens to pass that week.
    """

    assert len(CANDIDATES) >= 40
    assert len({c.id for c in CANDIDATES}) == len(CANDIDATES)

    selectors = [c.selector for c in CANDIDATES]
    remote = [s for s in selectors if s.startswith("http")]
    npx = [s for s in selectors if s.startswith("npx ")]
    uvx = [s for s in selectors if s.startswith("uvx ")]
    other_launch = [
        s for s in selectors if not s.startswith(("http", "npx ", "uvx "))
    ]
    assert len(remote) >= 10, "no http/SSE coverage"
    assert len(npx) >= 10, "no npm-launched coverage"
    assert len(uvx) >= 5, "no PyPI-launched coverage"
    assert other_launch, "no bare-command / container coverage"

    assert len({c.author for c in CANDIDATES}) >= 15, "too few distinct authors"
    assert any(c.env_keys for c in CANDIDATES), "no token-required stdio server"
    assert any("single-tool" in c.coverage.lower() for c in CANDIDATES)
    assert any("big" in c.coverage.lower() or "26 tools" in c.coverage for c in CANDIDATES)


@pytest.mark.parametrize("candidate", CANDIDATES, ids=[c.id for c in CANDIDATES])
def test_every_roster_entry_parses_into_a_launch_intent(candidate):
    """A selector nobody can parse is a typo that would be scored as a failure."""

    from hydra_aci.mcp_admission import parse_selector

    intent = parse_selector(
        expand_selector(candidate.selector, safe_dir="D:/x", safe_db="D:/x.db")
    )
    assert intent.kind in ("remote", "package", "command")


def test_the_roster_covers_all_three_launch_intent_kinds():
    """stdio-by-package, stdio-by-command and remote are three different code
    paths through ``mcp_admission``; a roster that only exercises one of them
    proves one of them."""

    from hydra_aci.mcp_admission import parse_selector

    kinds = {
        parse_selector(
            expand_selector(c.selector, safe_dir="D:/x", safe_db="D:/x.db")
        ).kind
        for c in CANDIDATES
    }
    assert kinds == {"remote", "package", "command"}
