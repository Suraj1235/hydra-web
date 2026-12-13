"""Every destination Hydra finds comes from one provider. When it says no, the
run is over before step 1.

MEASURED at 13014ff, per-backend, four rounds, one goal:

    well_known=0   duckduckgo=5   wikipedia_opensearch=0   searxng=0

Every candidate comes from DuckDuckGo. `_searxng_backend` returns `()` on its
FIRST LINE unless an operator exports `HYDRA_SEARXNG_BASE_URL`, so out of the
box it is not a backend at all, and the opensearch backend is a title lookup
that finds nothing for a goal phrased as a sentence.

The cost is not a slower run, it is no run: `no_candidates` returns
`blocked` / `target_required` at **0 steps with an empty trace**. Measured in
the same-window OB-A baseline -- OB06 passed run 1 in 1 step and failed run 2
with "public discovery returned no candidate", same goal, same HEAD, ~20
minutes apart, purely because DuckDuckGo had had enough of us.

WHAT WAS TRIED AND MEASURED FIRST, because the obvious fix is dead on arrival:

  * 13 public SearXNG instances probed with `format=json`: **0 usable** --
    JSON API disabled (searx.be, baresearch.org, search.hbubli.cc), HTTP 429
    (six of them), 403, or unreachable. Defaulting `searxng_base_url` to a
    public instance would ship dead code.
  * mojeek: HTTP 200 but a 5.8kb interstitial with **0 results** on all three
    goals, using the UA that actually ships.
  * marginalia: returned its own about-page and nothing else on two of three.
  * lite.duckduckgo.com: same provider, same rate limit -- not independence.
  * **Wikipedia full-text search (`list=search`): 200 on all three goals**,
    keyless, no configuration, and a genuinely separate index. For the census
    goal it returns `List_of_U.S._states_and_territories_by_population`, which
    is the page that goal actually needs.

So the fallback is Wikipedia full-text, and it is a FALLBACK, not a fourth
parallel backend -- deliberately. Wikipedia is high-trust, so pooling it into
the healthy path lets a plausible-but-wrong article outrank a correct ordinary
result (for "character counter" it offers `List_of_Naruto_characters`, whose
shared word "characters" clears the zero-relevance floor). It runs only when
the primaries have already returned nothing, where the alternative is not a
worse answer but no run at all.
"""
from __future__ import annotations

import json

import pytest

from hydra_aci.runtime import search_backends as sb
from hydra_aci.runtime.target_resolver import parse_goal

GOAL = (
    "According to RFC 9110, the current HTTP Semantics standard, what does it "
    "mean for an HTTP request method to be 'idempotent'?"
)

WIKI_PAYLOAD = json.dumps(
    {
        "query": {
            "search": [
                {"title": "List of HTTP status codes", "snippet": "HTTP <b>status</b>"},
                {"title": "HTTP", "snippet": "Hypertext Transfer Protocol"},
            ]
        }
    }
).encode("utf-8")


def _candidate(url: str):
    """Built through the real constructor the backends use, so the fixture
    behaves exactly like a live candidate rather than a stand-in."""
    return sb._public_search_candidate(
        url=url,
        title="RFC 9110",
        snippet="HTTP Semantics",
        goal_parse=parse_goal(GOAL),
        provider="duckduckgo_html",
        confidence=0.35,
        latency_ms=350.0,
        now=1.0,
    )


@pytest.mark.asyncio
async def test_a_goal_still_resolves_when_the_only_live_provider_says_nothing(
    monkeypatch,
) -> None:
    """THE DEFECT. Every primary empty used to mean `no_candidates` -> blocked
    at 0 steps, even though a second index would have answered."""

    async def _empty(*_args, **_kwargs):
        return ()

    async def _wiki(_goal_parse):
        return (_candidate("https://en.wikipedia.org/wiki/HTTP"),)

    monkeypatch.setattr(sb, "_discover_one", _empty)
    monkeypatch.setattr(sb, "_wikipedia_fulltext_backend", _wiki)

    found = await sb.discover(parse_goal(GOAL), sdk=None)

    assert [c.url for c in found] == ["https://en.wikipedia.org/wiki/HTTP"]


@pytest.mark.asyncio
async def test_a_healthy_search_never_pays_for_the_fallback(monkeypatch) -> None:
    """Protects the classes that already pass: when the primaries answer, the
    fallback must not run, must not add traffic, and must not reorder anything.
    """
    calls: list[str] = []

    async def _found(*_args, **_kwargs):
        return (_candidate("https://www.rfc-editor.org/rfc/rfc9110.html"),)

    async def _wiki(_goal_parse):
        calls.append("fallback ran")
        return ()

    monkeypatch.setattr(sb, "_discover_one", _found)
    monkeypatch.setattr(sb, "_wikipedia_fulltext_backend", _wiki)

    found = await sb.discover(parse_goal(GOAL), sdk=None)

    assert [c.url for c in found] == ["https://www.rfc-editor.org/rfc/rfc9110.html"]
    assert calls == [], "the fallback ran on a healthy search"


@pytest.mark.asyncio
async def test_the_fallback_turns_the_search_api_into_destinations(monkeypatch) -> None:
    async def _surface(_policy, _endpoint, _params):
        return WIKI_PAYLOAD

    async def _approved(_policy, raw_url):
        return raw_url

    monkeypatch.setattr(sb, "_fetch_search_surface", _surface)
    monkeypatch.setattr(sb, "_approved_result_url", _approved)

    found = await sb._wikipedia_fulltext_backend(parse_goal(GOAL))

    urls = [c.url for c in found]
    assert "https://en.wikipedia.org/wiki/List_of_HTTP_status_codes" in urls
    assert "https://en.wikipedia.org/wiki/HTTP" in urls
    assert all(c.origin.startswith("https://en.wikipedia.org") for c in found)


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [None, b"not json at all", b"{}", b'{"query": {}}'])
async def test_the_fallback_degrades_instead_of_raising(monkeypatch, payload) -> None:
    """Every other backend swallows its own failure so one dead provider cannot
    take the ladder down. A last-resort backend that raises would convert a
    recoverable miss into a crash."""

    async def _surface(_policy, _endpoint, _params):
        return payload

    monkeypatch.setattr(sb, "_fetch_search_surface", _surface)

    assert await sb._wikipedia_fulltext_backend(parse_goal(GOAL)) == ()


@pytest.mark.asyncio
async def test_the_fallback_obeys_the_same_relevance_floor(monkeypatch) -> None:
    """Wikipedia's search is fuzzy and ALWAYS answers, so a rung that skipped
    the zero-relevance floor would mount a confidently-wrong article for a goal
    that has no destination -- the failure the floor exists to prevent, arriving
    through a new door. Caught by the existing floor tests, not by design."""

    async def _surface(_policy, _endpoint, _params):
        return json.dumps(
            {"query": {"search": [{"title": "Zenless Zone Zero", "snippet": "anime game"}]}}
        ).encode("utf-8")

    async def _approved(_policy, raw_url):
        return raw_url

    monkeypatch.setattr(sb, "_fetch_search_surface", _surface)
    monkeypatch.setattr(sb, "_approved_result_url", _approved)

    found = await sb._wikipedia_fulltext_backend(
        parse_goal("what is the latest stable version of postgresql")
    )

    assert found == (), "an unrelated article is worse than no destination at all"


@pytest.mark.asyncio
async def test_the_fallback_still_runs_when_the_entity_retry_is_skipped(
    monkeypatch,
) -> None:
    """`discover()` returns early when the entity query equals the goal, so a
    fallback wired only after the retry would never run for those goals."""

    async def _empty(*_args, **_kwargs):
        return ()

    async def _wiki(_goal_parse):
        return (_candidate("https://en.wikipedia.org/wiki/HTTP"),)

    monkeypatch.setattr(sb, "_discover_one", _empty)
    monkeypatch.setattr(sb, "_searchable_query", lambda goal_parse: goal_parse.intent)
    monkeypatch.setattr(sb, "_wikipedia_fulltext_backend", _wiki)

    found = await sb.discover(parse_goal(GOAL), sdk=None)

    assert len(found) == 1
