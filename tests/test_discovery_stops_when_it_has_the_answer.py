"""Once the API is compiled, guessing at more paths buys nothing.

H1 launches the 29-path blind sweep in the background, reads the site's own
advertised spec in Phase 2, compiles it in Phase 3 -- and then **awaits the
sweep**, which on any real host means waiting for the wall-clock budget to cancel
it.

MEASURED live on https://petstore3.swagger.io, instrumented per phase:

    deps /llms.txt /llms-full.txt /robots.txt   done at   4.24s
    spec phase finished                         at  10.37s   tools 19
    SCOUT RETURNED                              at  18.89s   TOOLS 19

Eight and a half seconds of pure waiting AFTER the capability was already
complete, on every cold mount of an API host, to let a pile of 404 guesses be
cancelled.

⚠ WALL TIME IS A VALID OBSERVABLE HERE, and it was not the last time I reached
for it. Raising sweep concurrency could never move the wall clock because the
budget bounds it BY CONSTRUCTION -- I measured the cap and read flatness as "no
effect". This change is different in kind: it makes the scout FINISH, rather than
be cancelled, so the wall clock can genuinely fall below the cap. The thing being
removed IS the wait.

⚠ ORDERING WAS NOT ENOUGH, and I found that out by writing this test first. The
paths later phases depend on -- /robots.txt for Phase 4's sitemaps, /llms.txt for
Phase 3's second pass -- had already been promoted to the FRONT of the list, and
the early exit STILL dropped them: on a host that answers fast, the spec compiles
before any probe finishes, and the probes dict came back holding nothing but the
spec url.

So the dependencies are no longer in the cancellable sweep at all. They run as
their own small gather that is always awaited, with their own semaphore allowance
-- sharing the sweep's made them queue behind the guesses and pushed discovery
back past its budget, defeating the exit entirely. Three requests, and a later
phase is dead without them: a dependency must not be able to lose a race it
should never have been entered into.

⚠ AND ONLY WHEN THERE IS AN ANSWER. A host that advertises no spec gets its full
sweep, unchanged: the early exit is conditional on having actually compiled
something, never on time elapsed.
"""

from __future__ import annotations

import asyncio

import pytest

from hydra_aci.heads.head1_scout import ProtocolScout

_BASE = "https://advertised.example"
_SPEC_URL = f"{_BASE}/api/v3/openapi.json"

_SPEC = b"""{
  "openapi": "3.0.0",
  "info": {"title": "Demo", "version": "1"},
  "servers": [{"url": "https://advertised.example"}],
  "paths": {
    "/pet/{petId}": {"get": {"operationId": "getPetById",
      "parameters": [{"name": "petId", "in": "path", "required": true,
                      "schema": {"type": "integer"}}],
      "responses": {"200": {"description": "ok"}}}},
    "/pet": {"post": {"operationId": "addPet",
      "responses": {"200": {"description": "ok"}}}}
  }
}"""

_ROOT = (
    b'<html><head><title>Swagger UI</title></head><body>'
    b'<div id="swagger-ui"></div>'
    b'<script src="./swagger-initializer.js"></script>'
    b"</body></html>"
)
_INIT = b'window.ui = SwaggerUIBundle({ url: "/api/v3/openapi.json" })'


class _Fetched:
    def __init__(self, body: bytes = b"nope", status: int = 404) -> None:
        self.body = body
        self.status_code = status
        self.headers: dict = {"Content-Type": "application/json"}


def _scout(*, advertises: bool, guess_delay: float, budget: float) -> ProtocolScout:
    scout = ProtocolScout()
    scout.discovery_budget_seconds = budget

    async def _fetch(url, headers=None, max_bytes=None, **kw):
        if url.rstrip("/") == _BASE:
            return _Fetched(_ROOT if advertises else b"<html><body>hi</body></html>", 200)
        if url.endswith("swagger-initializer.js"):
            return _Fetched(_INIT, 200) if advertises else _Fetched()
        if url == _SPEC_URL:
            return _Fetched(_SPEC, 200) if advertises else _Fetched()
        await asyncio.sleep(guess_delay)  # a blind guess, and there are 29
        return _Fetched()

    scout._fetch_resource = _fetch  # type: ignore[method-assign]
    return scout


@pytest.mark.asyncio
async def test_a_compiled_api_ends_the_guessing() -> None:
    """THE MEASURED CASE: the answer arrives, and the scout keeps waiting."""
    # The discrimination comes from the SHAPES, not from hand-tuning per-path
    # delays: three dependency probes against twenty-six guesses. At one second a
    # request the dependencies finish in ~2 rounds while the guesses need ~9, so a
    # scout that waits for the guesses cannot come in under the budget and one
    # that stops on a compiled answer finishes almost immediately.
    #
    # An earlier version of this fixture gave every non-spec path a 6s delay,
    # which punished the dependencies exactly as hard as the guesses and made the
    # test unsatisfiable without dropping them -- contradicting the live
    # measurement, where the dependencies completed at 4.24s and the spec at
    # 10.37s.
    scout = _scout(advertises=True, guess_delay=1.0, budget=6.0)

    started = asyncio.get_running_loop().time()
    results = await scout.scout(_BASE)
    elapsed = asyncio.get_running_loop().time() - started

    tools = (results.get("fallback_tools") or []) + (results.get("tools") or [])
    names = {str(t.get("name")) for t in tools if isinstance(t, dict)}
    assert {"getPetById", "addPet"} <= names, (
        f"the advertised spec did not compile, so this proves nothing: {names}"
    )
    assert elapsed < 4.0, (
        f"the api was compiled and the scout still ran {elapsed:.1f}s against a "
        f"{scout.discovery_budget_seconds}s budget -- it waited out the guesses"
    )


@pytest.mark.asyncio
async def test_a_host_that_advertises_nothing_still_gets_its_sweep() -> None:
    """THE BOUND: the exit is conditional on HAVING an answer, never on time.

    A site with no spec must still be probed exactly as before, or this trades a
    latency win for lost reach.
    """
    scout = _scout(advertises=False, guess_delay=0.05, budget=10.0)

    results = await scout.scout(_BASE)

    probed = set(results.get("probes") or {})
    assert probed == set(scout.common_paths), (
        f"a host with no advertised spec lost {len(scout.common_paths) - len(probed)} "
        "path(s) from its sweep"
    )
    assert not ((results.get("fallback_tools") or []) + (results.get("tools") or []))


@pytest.mark.asyncio
async def test_the_dependency_paths_are_probed_before_any_early_exit() -> None:
    """The exit must never outrun the paths later phases read.

    Safe only because those paths lead the list now -- live they complete at
    4.24s while a spec compiles at 10.37s.
    """
    scout = _scout(advertises=True, guess_delay=0.05, budget=10.0)

    results = await scout.scout(_BASE)
    probed = set(results.get("probes") or {})

    for needed in ("/robots.txt", "/llms.txt", "/llms-full.txt"):
        assert needed in probed, f"{needed} was skipped by the early exit"


@pytest.mark.asyncio
async def test_the_budget_still_bounds_a_hanging_host() -> None:
    """Removing a wait must not remove the ceiling."""
    scout = _scout(advertises=False, guess_delay=30.0, budget=2.0)

    started = asyncio.get_running_loop().time()
    await scout.scout(_BASE)
    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed < 12.0, f"a hanging host held discovery for {elapsed:.1f}s"
