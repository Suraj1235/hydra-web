"""A server proven only by a LISTING gets its own bucket. It is never a PASS.

BINDING COUNCIL RULING (O4), the half that was still missing: probe strictness is
zero-required-args only, **plus a `resources/list` / `prompts/list` fallback**
and a distinct verdict vocabulary. `4dc806d` shipped the restriction and gave the
transports the ability to list; this is the verdict.

WHY THE BUCKET MUST BE SEPARATE. The suite's own contract is "PASS = a read-only
tool was called and answered for real", and the headline is PASS of REACHABLE.
An argument-free `resources/list` proves the server is alive and speaking MCP --
which is worth recording -- but NOTHING WAS CALLED. Folding that into PASS would
restore, through the back door, exactly the inflation this ruling exists to
prevent: `4dc806d` found that 12 of 27 passes had been obtained by inventing
arguments.

MEASURED, and why the fallback is not a rescue: DeepWiki's three tools all
require `repoName`, so nothing is callable; it then answers BOTH listings with
ZERO resources and ZERO prompts. A real, healthy, public server is genuinely
unprovable by a tool call. `LISTED_ONLY` records that truthfully instead of
pretending either way.

THE DENOMINATOR IS DELIBERATE. REACHABLE stays PASS + FAIL. A listed-only server
is reachable in the ordinary sense, but including it would make the headline
"proven by calling a read-only tool" false for part of its own denominator.
"""

from __future__ import annotations

from benchmarks.live.mcp_autoconfig_suite import (
    ENVIRONMENTAL,
    FAIL,
    LISTED_ONLY,
    NEEDS_AUTH,
    NO_READ_ONLY_TOOL,
    PASS,
    summarize,
)


def _row(row_id: str, outcome: str) -> dict:
    return {"id": row_id, "outcome": outcome, "transport": "stdio", "author": "a"}


class TestTheVerdictExists:
    def test_it_is_its_own_value(self) -> None:
        assert LISTED_ONLY not in {PASS, FAIL, NEEDS_AUTH, NO_READ_ONLY_TOOL, ENVIRONMENTAL}

    def test_it_says_what_it_means(self) -> None:
        assert "LIST" in LISTED_ONLY.upper()


class TestItNeverInflatesTheHeadline:
    def test_it_is_not_counted_as_a_pass(self) -> None:
        summary = summarize([_row("A", PASS), _row("B", LISTED_ONLY)])
        assert summary["pass"] == 1

    def test_it_is_not_in_the_reachable_denominator(self) -> None:
        # REACHABLE = PASS + FAIL. Including a listed-only server would make the
        # headline claim "proven by calling a read-only tool" for a server where
        # nothing was called.
        summary = summarize([_row("A", PASS), _row("B", LISTED_ONLY)])
        assert summary["reachable"] == 1
        assert summary["headline"] == "1 of 1 reachable"

    def test_it_is_counted_and_named_in_its_own_bucket(self) -> None:
        summary = summarize([_row("A", LISTED_ONLY), _row("B", LISTED_ONLY)])
        assert summary["listed_only"] == 2
        assert summary["buckets"][LISTED_ONLY] == ["A", "B"]

    def test_a_listed_only_server_is_not_an_author_credited_with_a_pass(self) -> None:
        summary = summarize([_row("A", LISTED_ONLY)])
        assert summary["authors_passing"] == []

    def test_the_other_buckets_are_unchanged(self) -> None:
        summary = summarize(
            [_row("A", PASS), _row("B", FAIL), _row("C", NEEDS_AUTH),
             _row("D", NO_READ_ONLY_TOOL), _row("E", ENVIRONMENTAL), _row("F", LISTED_ONLY)]
        )
        assert summary["pass"] == 1
        assert summary["fail"] == 1
        assert summary["needs_auth"] == 1
        assert summary["no_read_only_tool"] == 1
        assert summary["environmental"] == 1
        assert summary["listed_only"] == 1
        assert summary["candidates"] == 6
