"""The O4 probe calls only zero-argument tools. It never invents an argument.

BINDING COUNCIL RULING (the O4 council, recorded in `hydra-o4-council-rulings`):

    probe strictness: ZERO-REQUIRED-ARGS ONLY -- inventing an argument makes
    verification a side effect -- plus a three-verdict vocabulary and a
    `resources/list` / `prompts/list` fallback.

THE IMPLEMENTATION DOES NOT FOLLOW IT. Measured across the 54-server results
file:

    PASS by args_source:
      none              14    <- zero-required-args, compliant
      probe_vocabulary  12    <- INVENTED arguments
      schema             1

So **12 of the 27 passes were obtained by inventing arguments**:

    duckduckgo   search(query='model context protocol')
    github       search_repositories(query='model context protocol')
    fetch        imageFetch(url='https://example.com/')
    calculator   calculate('2+2')
    gitmcp       match_common_libs_owner_repo(library='react')

`imageFetch` is why the ruling has teeth: the "read-only probe" makes a third
party fetch a URL WE chose. `calculate('2+2')` shows it is over-strict at the
other end -- but it is binding either way, and the acceptance bar it protects is
"proven by calling a READ-ONLY tool", which an invented argument quietly
weakens.

THE SAME DEFECT FROM THE OTHER SIDE: 5 of the 6 FAIL rows are argument
REJECTIONS, not connection failures --

    git       git_diff {}        -> "No session working directory set"
    mcp       browser_find {}    -> 'Provide either "text" or "regex"'
    nixos     nix_versions       -> "Package 'react' not found"
    youtube   get_transcripts    -> "Could not extract video ID from ..."

⚠ DO NOT "FIX" THIS BY SYNTHESISING BETTER ARGUMENTS FROM THE inputSchema. That
was the obvious move and it is exactly what the council forbade: smarter
arguments make the probe MORE side-effecting, not less. The ruled remedy is to
call fewer tools, and to prove liveness by LISTING when no zero-argument tool
exists.

CONSEQUENCE, stated plainly: compliance LOWERS the headline. O4 is 15 under this
rule, not 27, until the resources/prompts fallback recovers servers honestly.
"""

from __future__ import annotations

from benchmarks.live.mcp_autoconfig_suite import choose_read_only_tool


def _tool(name: str, required=None, annotate_read=True) -> dict:
    schema: dict = {"type": "object", "properties": {}}
    for field in required or []:
        schema["properties"][field] = {"type": "string"}
    if required:
        schema["required"] = list(required)
    tool: dict = {"name": name, "description": f"{name} tool", "inputSchema": schema}
    if annotate_read:
        tool["annotations"] = {"readOnlyHint": True}
    return tool


class TestItRefusesToInventArguments:
    def test_a_required_argument_disqualifies_the_tool(self) -> None:
        chosen = choose_read_only_tool([_tool("search", required=["query"])])
        assert chosen is None, (
            "the probe filled a required argument it invented; the council ruled "
            "zero-required-args only because inventing one makes verification a "
            "side effect"
        )

    def test_a_url_argument_is_never_invented(self) -> None:
        # The sharpest case: this makes a third party fetch a URL WE chose.
        assert choose_read_only_tool([_tool("imageFetch", required=["url"])]) is None

    def test_a_zero_argument_tool_is_still_chosen(self) -> None:
        chosen = choose_read_only_tool([_tool("list_repositories")])
        assert chosen is not None
        assert chosen["tool"] == "list_repositories"
        assert chosen["arguments"] == {}
        assert chosen["args_source"] == "none"

    def test_it_prefers_the_zero_argument_tool_over_a_demanding_one(self) -> None:
        chosen = choose_read_only_tool(
            [_tool("search", required=["query"]), _tool("list_repositories")]
        )
        assert chosen is not None
        assert chosen["tool"] == "list_repositories"


class TestTheExistingSafetyRulesSurvive:
    """Narrowing the probe must not widen anything else."""

    def test_a_mutating_tool_is_still_refused(self) -> None:
        tool = _tool("delete_repository", annotate_read=False)
        tool["annotations"] = {"destructiveHint": True}
        assert choose_read_only_tool([tool]) is None

    def test_an_unannotated_non_retrieval_tool_is_still_refused(self) -> None:
        assert choose_read_only_tool([_tool("launch_missiles", annotate_read=False)]) is None

    def test_an_empty_catalog_is_fine(self) -> None:
        assert choose_read_only_tool([]) is None

    def test_a_non_dict_entry_does_not_crash_it(self) -> None:
        assert choose_read_only_tool(["nonsense", None, _tool("list_things")]) is not None
