"""A WordPress site publishes a machine-readable API. Hydra should use it.

`/wp-json/` is the WordPress REST root. It returns a full route index -- LIVE,
3 of 3 real sites answered 200 with one: wordpress.org/news (585 KB),
techcrunch.com (781 KB), ma.tt (529 KB), and ma.tt's carries **620 routes**, each
with `endpoints[].methods` and `endpoints[].args`.

Hydra probed for it and could not use it. MEASURED: `/wp-json/` appeared in
`head1_scout.py` only as an entry in the path list -- there was no handler for its
response. `graphql` gets `_gql_build_tools`, the openapi paths get spec parsing,
and a 200 from `/wp-json/` recorded `probes["/wp-json/"] = True` and produced
nothing. Live on real WordPress hosts: TOOLS 1 on ma.tt, TOOLS 0 on
wordpress.org/news.

It was not even being probed on those hosts. MEASURED: ma.tt completed 9 of 29
paths and wordpress.org/news 13 of 29, while `/wp-json/` sat at position 14 --
behind eleven `/.well-known/*` and `/openapi.json`-style paths that 404 on a
WordPress site. So the budget was spent guessing at locations that cannot exist
there, and the one path that returns half a megabyte of API description was cut.

⚠ GET ONLY, and that is a safety bound rather than a simplification. The index
advertises POST and DELETE routes for posts, users and media; compiling those
would hand a driver the ability to write to somebody's blog. Read routes only.

⚠ BOUNDED. 620 routes cannot become 620 tools -- Head 4 drops tools at a token
budget, so an unbounded WordPress catalog would evict the page's own controls and
make Hydra worse at the web while getting better at WordPress.
"""

from __future__ import annotations

import json

import pytest

from hydra_aci.heads.head1_scout import ProtocolScout, _wp_build_tools

_BASE = "https://blog.example"

#: The shape ma.tt really returns, trimmed to the interesting cases.
_INDEX = {
    "name": "A Blog",
    "description": "Just another site",
    "routes": {
        "/": {"endpoints": [{"methods": ["GET"], "args": {"context": {}}}]},
        "/wp/v2/posts": {
            "endpoints": [
                {
                    "methods": ["GET"],
                    "args": {
                        "search": {"type": "string", "description": "Limit to matches"},
                        "per_page": {"type": "integer"},
                        "order": {"type": "string"},
                    },
                },
                {"methods": ["POST"], "args": {"title": {}, "content": {}}},
            ]
        },
        "/wp/v2/pages": {"endpoints": [{"methods": ["GET"], "args": {"search": {}}}]},
        "/wp/v2/users": {"endpoints": [{"methods": ["GET"], "args": {}}]},
        # A mutating-only route: must never become a tool.
        "/wp/v2/media": {"endpoints": [{"methods": ["POST", "DELETE"], "args": {}}]},
        # A regex-templated route: skipped, it needs path substitution.
        "/wp/v2/posts/(?P<id>[\\d]+)": {
            "endpoints": [{"methods": ["GET"], "args": {"id": {}}}]
        },
        "/batch/v1": {"endpoints": [{"methods": ["POST"], "args": {}}]},
    },
}


def test_read_routes_become_callable_tools() -> None:
    """THE MEASURED CASE: a route index arrives and nothing is built from it."""
    tools = _wp_build_tools(_INDEX, f"{_BASE}/wp-json/")

    assert tools, "a 620-route API description produced no tools"
    names = {t["name"] for t in tools}
    assert any("posts" in n for n in names), names
    assert any("pages" in n for n in names), names

    for tool in tools:
        meta = tool["meta"]
        assert meta["action"] == "api_call"
        assert meta["method"] == "GET"
        assert "/wp-json/" in meta["url"]


def test_no_mutating_route_becomes_a_tool() -> None:
    """THE SAFETY BOUND: the index advertises POST and DELETE for posts, users
    and media. Compiling those hands a driver the ability to write to somebody
    else's blog."""
    tools = _wp_build_tools(_INDEX, f"{_BASE}/wp-json/")

    for tool in tools:
        assert tool["meta"]["method"] == "GET", tool["name"]
    # /wp/v2/media advertises only POST and DELETE, so it must be absent.
    assert not any("media" in t["name"] for t in tools)
    assert not any("batch" in t["name"] for t in tools)


def test_a_routes_arguments_become_parameters() -> None:
    """The args are what make the tool worth having -- a posts route you cannot
    search is barely better than the page."""
    tools = _wp_build_tools(_INDEX, f"{_BASE}/wp-json/")
    posts = next(t for t in tools if "posts" in t["name"])

    props = posts["parameters"]["properties"]
    assert "search" in props and "per_page" in props
    assert posts["meta"]["query_params"], "the executor needs the query param list"
    assert "search" in posts["meta"]["query_params"]


def test_a_templated_route_is_skipped() -> None:
    """`/wp/v2/posts/(?P<id>[\\d]+)` needs path substitution, which `api_call`
    does not do -- emitting it would produce a tool whose url 404s."""
    tools = _wp_build_tools(_INDEX, f"{_BASE}/wp-json/")

    for tool in tools:
        assert "(?P<" not in tool["meta"]["url"], tool["name"]


def test_the_catalog_is_bounded() -> None:
    """620 routes cannot become 620 tools: Head 4 drops tools at a token budget,
    so an unbounded WordPress catalog would evict the page's own controls."""
    many = {"routes": {
        f"/wp/v2/thing{i}": {"endpoints": [{"methods": ["GET"], "args": {}}]}
        for i in range(400)
    }}

    tools = _wp_build_tools(many, f"{_BASE}/wp-json/")

    assert 0 < len(tools) <= 30, f"{len(tools)} tools from 400 routes"


def test_a_body_that_is_not_a_route_index_yields_nothing() -> None:
    """No route index, no tools -- and never a crash."""
    for body in ({}, {"routes": {}}, {"name": "x"}, None):
        assert _wp_build_tools(body, f"{_BASE}/wp-json/") == []


def test_the_rest_root_is_probed_before_the_standards_guesses() -> None:
    """It was at position 14, behind eleven paths that 404 on WordPress, and real
    WP hosts completed only 9-13 probes -- so it was never reached."""
    paths = ProtocolScout().common_paths
    order = {p: i for i, p in enumerate(paths)}

    assert order["/wp-json/"] < order["/.well-known/openapi.json"], (
        f"/wp-json/ at {order['/wp-json/']} is still behind the standards guesses"
    )
    assert order["/wp-json/"] <= 4, (
        f"/wp-json/ at {order['/wp-json/']} is too late for a host that completes "
        "nine probes"
    )


def test_the_index_is_parsed_from_real_json_text() -> None:
    """The scout hands the builder decoded JSON; a string body must not crash it."""
    assert _wp_build_tools(json.loads(json.dumps(_INDEX)), f"{_BASE}/wp-json/")


# --- What the LIVE run exposed, after the tools above already worked -----------
#
# ma.tt compiled 24 GET tools and then reported `probes["/wp-json/"] == False` --
# on the very host the tools came from. The handler was not doing what the
# branches it mirrors do: record its probe and return. So the generic tail
# re-fetched the same url (529 KB on ma.tt, 781 KB on wordpress.org, downloaded
# TWICE per mount), and it was that duplicate which recorded the probe -- so when
# compiling the tools tripped the early exit and cancelled the sweep, the record
# was cancelled with it.

_WP_INDEX_BODY = json.dumps(_INDEX).encode("utf-8")


class _Resp:
    def __init__(self, body: bytes = b"", status: int = 404) -> None:
        self.body = body
        self.status_code = status
        self.headers: dict = {"Content-Type": "application/json"}


def _wp_scout() -> tuple[ProtocolScout, list[str]]:
    """A scout facing a WordPress host, recording every url it asks for."""
    asked: list[str] = []
    scout = ProtocolScout()
    scout.discovery_budget_seconds = 6.0

    async def _fetch(url, headers=None, max_bytes=None, **kw):
        asked.append(url)
        if url.rstrip("/").endswith("/wp-json"):
            return _Resp(_WP_INDEX_BODY, 200)
        if url.rstrip("/") == _BASE:
            return _Resp(b"<html><body>a blog</body></html>", 200)
        return _Resp()

    scout._fetch_resource = _fetch  # type: ignore[method-assign]
    return scout, asked


@pytest.mark.asyncio
async def test_the_route_index_is_fetched_once() -> None:
    """THE MEASURED WASTE: a 529 KB index downloaded twice on every mount."""
    scout, asked = _wp_scout()

    await scout.scout(_BASE)

    hits = [u for u in asked if u.rstrip("/").endswith("/wp-json")]
    assert len(hits) == 1, (
        f"the route index was fetched {len(hits)} times: {hits}"
    )


@pytest.mark.asyncio
async def test_the_probe_is_recorded_on_the_host_the_tools_came_from() -> None:
    """LIVE: ma.tt returned 24 tools from /wp-json/ and `probed: False`.

    Compiling the tools trips the early exit, which cancels the sweep -- so a
    probe recorded by anything downstream of the handler is lost exactly when it
    succeeded. It has to be recorded by the branch that used it.

    ⚠ THIS TEST DOES NOT DISCRIMINATE, and saying so is the point: it passes
    with and without the fix, because the fixture answers instantly and the
    duplicate fetch below records the probe before any cancellation can land. The
    discriminating evidence is the LIVE run (ma.tt: 24 tools, `probed: False`) and
    the request count asserted above. This stays as a lock on the field a
    diagnosis actually reads -- not as proof of the change.
    """
    scout, _ = _wp_scout()

    results = await scout.scout(_BASE)

    tools = (results.get("fallback_tools") or []) + (results.get("tools") or [])
    assert any("wp-json" in str((t.get("meta") or {}).get("url", "")) for t in tools), (
        "no wp tools compiled, so the probe record proves nothing"
    )
    assert results["probes"].get("/wp-json/") is True, (
        "the tools came from /wp-json/ and the run reports it was not probed: "
        f"{results['probes'].get('/wp-json/')!r}"
    )
