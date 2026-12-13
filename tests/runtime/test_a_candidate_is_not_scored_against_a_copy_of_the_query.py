"""A destination must not be scored against a copy of the question.

`_fit_score` measures how well a candidate matches the goal:

    haystack = tokens of (candidate.title + candidate.url + candidate.intent_tags)
    overlap  = goal_parse.entities & haystack
    return len(overlap) / len(goal_parse.entities)

and four candidate builders set

    intent_tags=goal_parse.entities

-- the goal's own tokens, copied onto the candidate about to be scored against
them. The overlap is therefore total by construction and every such candidate
scores a PERFECT 1.0, on any goal, at the tier that dominates ranking.

The consequence is that ranking cannot tell these candidates apart at all. A
stale mounted session, an H8 memory of a domain that merely mentioned one goal
word, and a genuinely ideal destination are indistinguishable, so ties break on
whatever comes first. Live, "the latest stable version of Python from that
project's own website" mounted devguide.python.org -- the developer guide -- and
answered "the latest release can be found on the download page".

A candidate's intent tags should describe what that DESTINATION is for, which is
what makes it comparable to a goal. Describing it with the goal makes every
candidate a perfect match for every question.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime.target_resolver import (
    DestinationCandidate,
    _fit_score,
    parse_goal,
)


GOAL = "what is the latest stable version of python"


def _candidate(*, title: str, url: str, intent_tags: tuple[str, ...], source: str):
    from hydra_aci.capabilities import TrustLevel
    from hydra_aci.side_effects import SideEffect

    return DestinationCandidate(
        schema_version="1",
        candidate_id="cand_test",
        url=url,
        origin="https://" + url.split("//", 1)[-1].split("/", 1)[0],
        title=title,
        snippet="",
        source=source,
        trust=TrustLevel.DISCOVERED,
        side_effect=SideEffect.READ_ONLY,
        auth_available=False,
        capability_confidence=0.4,
        verifier_available=False,
        latency_estimate_ms=0.0,
        cost_estimate=None,
        retrieved_at=1.0,
        provenance_digest="sha256:test",
        intent_tags=intent_tags,
    )


def test_a_barely_related_mounted_session_does_not_score_a_perfect_fit():
    """The behavioural version: build the candidate the way production does."""
    import asyncio

    from hydra_aci.runtime.target_resolver import TargetResolver

    class _Kernel:
        sessions = {
            "s1": {
                # Admitted because it shares ONE token ("python") with the goal,
                # but it is a weather page opened for an unrelated reason.
                "target": "https://weather.example/oslo",
                "goal": "check the python weather forecast for oslo",
            }
        }

    class _SDK:
        kernel = _Kernel()

    parsed = parse_goal(GOAL)
    found = asyncio.run(TargetResolver()._search_mounted_sessions(_SDK(), parsed))
    assert found, "fixture must produce a candidate"

    assert _fit_score(found[0], parsed) < 1.0, (
        "a weather session scored a PERFECT fit for a python-version goal, "
        "because the builder tagged it with the goal's own entities"
    )


def test_a_genuinely_matching_destination_still_scores_higher():
    parsed = parse_goal(GOAL)
    good = _candidate(
        title="Download Python",
        url="https://www.python.org/downloads/",
        intent_tags=("python", "download", "release", "version"),
        source="h8_memory",
    )
    poor = _candidate(
        title="Weather forecast for Oslo",
        url="https://weather.example/oslo",
        intent_tags=("weather", "forecast", "oslo"),
        source="h8_memory",
    )

    assert _fit_score(good, parsed) > _fit_score(poor, parsed)


@pytest.mark.parametrize(
    "builder,args",
    [
        ("_search_mounted_sessions", None),
        ("_search_h8_memory", None),
        ("_search_mcp_apps", None),
    ],
)
def test_no_builder_tags_a_candidate_with_the_goal(builder, args):
    """Static guard: the circularity must not come back through any builder."""
    import ast
    import pathlib

    from hydra_aci.runtime import target_resolver

    src = pathlib.Path(target_resolver.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)

    target = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == builder:
            target = node
    assert target is not None, f"{builder} not found"

    # Specifically `goal_parse.entities` -- `parse_goal(<something else>).entities`
    # is the fix, and also ends in `.entities`.
    offenders = [
        kw
        for call in ast.walk(target)
        if isinstance(call, ast.Call)
        for kw in call.keywords
        if kw.arg == "intent_tags"
        and isinstance(kw.value, ast.Attribute)
        and kw.value.attr == "entities"
        and isinstance(kw.value.value, ast.Name)
        and kw.value.value.id == "goal_parse"
    ]
    assert not offenders, (
        f"{builder} tags its candidate with goal_parse.entities -- the candidate "
        "is then scored against a copy of the query and always fits perfectly"
    )
