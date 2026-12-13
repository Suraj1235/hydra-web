"""One search for a three-subject goal finds the majority subjects only.

MEASURED for "the latest stable versions of Python, Node.js and Go", after the
entity fix that makes `go` visible at all:

    go in entities: True
    discovered 4:
        nodejs.org   https://nodejs.org/en/download
        nodejs.org   https://nodejs.org/en/blog/release/v24.11.0
        python.org   https://www.python.org/downloads/
        github.com   https://github.com/nodejs/node

No go.dev. Not because Go is unknown to the web, and no longer because it is
invisible to the parser -- because ONE query built from the whole goal returns
what that query is mostly about. The minority subject loses every slot before
ranking even runs, so no destination resolves for it, no sub-run runs, and the
merged answer can only say the source was never read.

A goal that names N subjects needs N searches. This is the same principle as the
fan-out itself, applied one level earlier: independent things get independent
work, rather than sharing one query and one result set where the biggest crowds
out the rest.

Bounded deliberately: only when the goal names several subjects AND wants
several destinations, so an ordinary single-subject goal issues exactly the one
query it always did.
"""
from __future__ import annotations

import asyncio

import pytest

from hydra_aci.runtime import search_backends as sb
from hydra_aci.runtime.target_resolver import parse_goal


R01 = (
    "what are the latest stable versions of Python, Node.js and Go right now? "
    "Get each one from that project's own website and tell me which site you "
    "read each from."
)
SINGLE = "what is the latest stable version of python"


def test_the_subjects_of_a_multi_subject_goal_are_identified():
    subjects = sb._goal_subjects(parse_goal(R01))
    lowered = {s.lower() for s in subjects}
    assert {"python", "go"} <= lowered, (
        f"the goal names three projects and only {sorted(lowered)} were found"
    )
    assert any("node" in s for s in lowered)


def test_a_single_subject_goal_yields_no_split():
    """One subject means one query -- exactly today's behaviour."""
    assert sb._goal_subjects(parse_goal(SINGLE)) == []


def test_each_subject_gets_its_own_search(monkeypatch):
    """The minority subject must get a query of its own, not share one."""
    queries: list[str] = []

    async def _spy(goal_parse):
        queries.append(goal_parse.intent)
        return ()

    monkeypatch.setattr(sb, "_duckduckgo_html_backend", _spy)
    monkeypatch.setattr(sb, "_wikipedia_opensearch_backend", _spy)
    monkeypatch.setattr(sb, "_searxng_backend", lambda gp, sdk: _spy(gp))
    monkeypatch.setattr(
        sb, "_well_known_directory_backend", lambda gp: _empty()
    )

    asyncio.run(sb.discover(parse_goal(R01), sdk=None))

    joined = " ".join(queries).lower()
    assert any("go" in q.lower().split() for q in queries), (
        f"no query was issued for the minority subject: {queries}"
    )
    assert "python" in joined


def test_a_single_subject_goal_still_issues_one_query(monkeypatch):
    queries: list[str] = []

    async def _spy(goal_parse):
        queries.append(goal_parse.intent)
        return ()

    monkeypatch.setattr(sb, "_duckduckgo_html_backend", _spy)
    monkeypatch.setattr(sb, "_wikipedia_opensearch_backend", _spy)
    monkeypatch.setattr(sb, "_searxng_backend", lambda gp, sdk: _spy(gp))
    monkeypatch.setattr(sb, "_well_known_directory_backend", lambda gp: _empty())

    asyncio.run(sb.discover(parse_goal(SINGLE), sdk=None))

    # CONTRACT CHANGE, deliberate. This asserted exactly ONE distinct query. The
    # backends here all return empty, and discovery now retries once with the
    # goal's entity words when the full-goal query finds nothing -- because a
    # goal is a sentence, not a search query, and one failed attempt was
    # returning `blocked / 0 steps`: a run that could not start at all.
    #
    # The purpose this test actually guards is unchanged and still asserted: a
    # SINGLE-subject goal must not fan out into per-SUBJECT queries. The retry is
    # a different mechanism -- one fallback phrasing, not one query per subject.
    assert len({q for q in queries}) <= 2, (
        f"a single-subject goal issued more than a query and one retry: {set(queries)}"
    )
    assert all("python" in q.lower() for q in queries), (
        f"the retry drifted off the goal's subject: {set(queries)}"
    )


async def _empty():
    return []


@pytest.mark.parametrize(
    "goal,expected",
    [
        ("compare the price on Amazon and Flipkart", {"amazon", "flipkart"}),
        ("what is the latest release of Vue and Go", {"vue", "go"}),
        ("compare Postgres, MySQL and SQLite on licensing", {"postgres", "mysql"}),
    ],
)
def test_subject_extraction_generalises(goal, expected):
    found = {s.lower() for s in sb._goal_subjects(parse_goal(goal))}
    assert expected <= found, f"{sorted(found)} is missing part of {sorted(expected)}"


SUITE_R01 = (
    "I'm writing release notes and need current numbers: what are the latest "
    "stable versions of Python, Node.js and Go right now? Get each one from "
    "that project's own website and tell me which site you read each from."
)


def test_a_capitalised_pronoun_is_not_a_subject():
    """MEASURED live -- the same goal with a natural preamble:

        subjects: ['I', 'Python', 'Node.js', 'Go']
        destinations: ('https://releases.rs', 'https://nodejs.org')
        answer: "No source for Go was read."

    `I` from "I'm writing release notes" was extracted as a subject, and with
    the three-query cap it pushed the LAST real subject out: queries went to I,
    Python and Node.js, none to Go. No Go candidate was discovered, no slot
    could be allocated for it, and the answer said the source was never read --
    the exact symptom three earlier fixes had each been aimed at.

    A single character cannot be a subject anywhere in this system: the slot
    allocator refuses to attribute one (`r` would match `/r/programming` on any
    site), so a one-letter subject can only ever burn a query and evict a real
    one. Both places now agree on the same floor."""
    assert "I" not in sb._goal_subjects(parse_goal(SUITE_R01))


def test_every_real_subject_survives_the_query_cap():
    subjects = [s.lower() for s in sb._goal_subjects(parse_goal(SUITE_R01))]
    assert subjects[: sb._MAX_SUBJECT_QUERIES] == subjects, (
        f"a real subject is dropped by the cap: {subjects}"
    )
    assert "go" in subjects and "python" in subjects


@pytest.mark.parametrize(
    "goal",
    [
        "I need the versions of Python and Go",
        "Can you compare Postgres and MySQL for me",
        "I'm comparing Vue and React right now",
    ],
)
def test_a_leading_pronoun_never_takes_a_slot(goal):
    for subject in sb._goal_subjects(parse_goal(goal)):
        assert len(subject) > 1, f"{subject!r} from {goal!r}"


def test_lowercase_names_are_a_known_limit():
    """Capitalisation is the ONLY signal available that a token names a thing
    rather than describes one -- without it, "amazon and flipkart" is
    indistinguishable from any other pair of nouns short of a gazetteer. A
    lowercase goal falls back to the single query it always issued, which is
    correct-but-narrower, never wrong. Recorded so the limit is known rather
    than discovered later."""
    assert sb._goal_subjects(parse_goal("compare the price on amazon and flipkart")) == []
