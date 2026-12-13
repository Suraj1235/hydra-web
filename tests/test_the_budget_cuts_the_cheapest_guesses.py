"""When the budget cuts the sweep, it must cut the guesses, not the dependencies.

H1's 29-path sweep is launched with `gather` and cancelled by the 18s budget, so
the paths that survive are simply the ones that started first. On a slow host
that is most of the list.

MEASURED live on https://petstore3.swagger.io, deterministic 2/2 -- 19 of 29
probed, and the eleven never attempted were exactly the tail:

    /wp-json/, /api/v1/spec, /api/v1/openapi.json, /api/v2/openapi.json,
    /v3/api-docs/swagger-config, /swagger/v1/swagger.json, /openapi,
    /api/swagger.json, /.well-known/ai-plugin.json, /llms.txt, /llms-full.txt

Two of those are not guesses at all, they are DEPENDENCIES of later phases:

  * `/llms.txt` and `/llms-full.txt` -- Phase 3 runs a SECOND pass for no other
    reason than to consume them ("llms.txt-advertised specs are only known once
    Phase 1 has processed /llms.txt"). Cut them and that entire phase is dead
    code on every host slower than trivial.
  * `/robots.txt` -- Phase 4 needs it for sitemaps. It sits mid-list and happened
    to survive, which is luck, not design.

And `/.well-known/ai-plugin.json` is a registered discovery location, dropped in
favour of speculative guesses like `/openapi` that ran earlier only because
someone appended them later.

⚠ THIS IS NOT FIXED BY GOING FASTER. Raising concurrency 3 -> 8 was tried and
REVERTED: eight blind probes starve a slow host's spec fetch, and petstore3 went
from 19 callable API tools to 0 (A/B/A/B). A semaphore bounds your own
concurrency, not the server's capacity. The list has to be ORDERED so the budget
cuts what is cheapest to lose.

THE ORDER IS BY EVIDENCE, not taste:
  1. another phase BREAKS without it   (robots, llms)
  2. a standard or registry says so    (/.well-known/*, /openapi.json, ...)
  3. common but unregistered           (/api-docs, /graphql, ...)
  4. speculative breadth               (everything appended "for coverage")

⚠ THE SET IS UNCHANGED. Only the order moves; no host loses a route it had. The
count is asserted so a future edit cannot quietly delete a path while claiming to
reorder.
"""

from __future__ import annotations

import asyncio

import pytest

from hydra_aci.heads.head1_scout import ProtocolScout

#: Later phases fail outright without these.
_DEPENDENCIES = ("/robots.txt", "/llms.txt", "/llms-full.txt")

#: Registered/standard locations -- a spec is genuinely likely to be here.
_STANDARDS = (
    "/.well-known/openapi.json",
    "/.well-known/ai-plugin.json",
    "/openapi.json",
    "/swagger.json",
    "/v3/api-docs",
)

#: MEASURED yield, not a standards body's blessing. `/wp-json/` is the WordPress
#: REST root and WordPress powers a large share of the web -- live, 3/3 real WP
#: sites answered 200 with a full `"routes"` index (585 KB, 781 KB, 529 KB). It
#: had been filed under speculative breadth, which is where the budget cuts, so a
#: slow host lost the WordPress API entirely.
_MEASURED_YIELD = ("/wp-json/",)

#: Appended for breadth. Cheapest to lose, so they go last.
#:
#: ⚠ Measured across 5 API-bearing hosts x 8 paths = 40 probes: not one 200. That
#: is suggestive, NOT proof they are worthless -- the sample was biased toward
#: API-first hosts where these conventions do not apply. `/swagger/v1/swagger.json`
#: in particular is the ASP.NET Swashbuckle default and remains UNTESTED here, so
#: it stays in the list; being last is not the same as being deleted.
_SPECULATIVE = (
    "/api/v1/spec",
    "/api/v1/openapi.json",
    "/api/v2/openapi.json",
    "/v3/api-docs/swagger-config",
    "/swagger/v1/swagger.json",
    "/openapi",
    "/api/swagger.json",
)


def _order() -> dict[str, int]:
    paths = ProtocolScout().common_paths
    return {path: index for index, path in enumerate(paths)}


def test_a_dependency_is_never_queued_behind_a_guess() -> None:
    """THE MEASURED CASE: /llms.txt was never probed on a slow host, so Phase 3's
    second pass could not run at all."""
    order = _order()
    missing = [p for p in _DEPENDENCIES + _SPECULATIVE if p not in order]
    assert not missing, f"path list changed shape: {missing}"

    last_dependency = max(order[p] for p in _DEPENDENCIES)
    first_guess = min(order[p] for p in _SPECULATIVE)

    assert last_dependency < first_guess, (
        "a path a later phase depends on is queued behind a speculative guess, "
        f"so the budget can cut the dependency: dependency at {last_dependency}, "
        f"guess at {first_guess}"
    )


def test_a_path_with_measured_yield_beats_a_guess() -> None:
    """THE CORRECTION: `/wp-json/` was filed under speculative breadth on the
    strength of its name, and the budget duly cut it on every slow host.

    Live, 3/3 real WordPress sites returned 200 with a `"routes"` index. A
    convention with measured yield outranks one that merely sounds plausible,
    whatever a standards body has or has not blessed."""
    order = _order()
    missing = [p for p in _MEASURED_YIELD if p not in order]
    assert not missing, f"path list changed shape: {missing}"

    # Preceding the OTHER guesses is not enough and asserting only that was a
    # non-discriminating test: `/wp-json/` was already first within the
    # speculative block and still sat at position ~22, well past where a slow
    # host's budget lands. It has to be inside the surviving prefix.
    last_measured = max(order[p] for p in _MEASURED_YIELD)
    last_standard = max(order[p] for p in _STANDARDS if p in order)

    assert last_measured < last_standard or last_measured <= len(order) // 2, (
        f"a path measured to yield sits at position {last_measured} of "
        f"{len(order)}, past where a slow host's budget cuts -- being ahead of "
        "the other guesses does not help if the whole tail is dropped"
    )


def test_a_registered_location_beats_a_guess() -> None:
    order = _order()
    last_standard = max(order[p] for p in _STANDARDS if p in order)
    first_guess = min(order[p] for p in _SPECULATIVE)

    assert last_standard < first_guess, (
        f"a standard location is probed after a guess ({last_standard} vs "
        f"{first_guess})"
    )


def test_no_path_was_removed_while_reordering() -> None:
    """THE BOUND: only the order moves. A reorder must not become a deletion."""
    paths = ProtocolScout().common_paths

    assert len(paths) == len(set(paths)), "the list gained a duplicate"
    assert len(paths) == 29, (
        f"the sweep has {len(paths)} paths, not 29 -- a reorder must not add or "
        "remove routes"
    )


@pytest.mark.asyncio
async def test_a_cut_sweep_still_probes_its_dependencies() -> None:
    """The behavioural half: a host slow enough that the budget cuts the sweep
    must still have had its dependency paths attempted."""
    scout = ProtocolScout()
    scout.discovery_budget_seconds = 3.0

    class _Fetched:
        def __init__(self, body=b"nope", status=404):
            self.body = body
            self.status_code = status
            self.headers = {"Content-Type": "text/plain"}

    async def _fetch(url, headers=None, max_bytes=None, **kw):
        if url.rstrip("/").endswith("slow.example"):
            return _Fetched(b"<html><body>plain</body></html>", 200)
        await asyncio.sleep(0.9)
        return _Fetched()

    scout._fetch_resource = _fetch  # type: ignore[method-assign]

    results = await scout.scout("https://slow.example")
    probed = set(results.get("probes") or {})

    assert len(probed) < len(scout.common_paths), (
        "the fixture did not actually cut the sweep, so this proves nothing"
    )
    for needed in _DEPENDENCIES:
        assert needed in probed, (
            f"{needed} was cut even though a later phase depends on it "
            f"({len(probed)}/{len(scout.common_paths)} probed)"
        )
    # DELIBERATELY NOT asserted here: the measured-yield tier. This fixture is
    # harsher than any real host -- a 3s budget against 0.9s probes at three at a
    # time reaches about ten paths, where the real slow host reaches 16-19 of 29.
    # Demanding that `/wp-json/` survive at THIS harshness would mean ranking it
    # above genuine standards, which the evidence does not support: 3/3 sites is
    # strong for a convention, not stronger than RFC 8615.
    #
    # So the tiers are proved where each is actually claimed: tier 1 here, at
    # extreme harshness, because a dependency must never lose; tier 3 by the
    # ordering assertions above plus the live guard axis
    # "scout/when the budget cuts the sweep it cuts the guesses", which runs
    # against the real host where 16-19 paths survive.
