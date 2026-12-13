"""A blind guess must not crowd out the answer the site already gave us.

H1 runs four discovery phases against ONE shared semaphore of
`scout_max_concurrent` slots (default **3**) while the blind common-path sweep
probes **29** paths. The loop's own comment says Phases 2 and 3 are ordered first
so a slow site "can't starve the root-advertised spec discovery ... of its share
of the budget" -- but ordering alone does not achieve that. They still queue for
the same three slots, and the 18s wall-clock budget then cancels Phase 3
mid-flight.

MEASURED live on https://petstore3.swagger.io, timing each phase:

    phase 2  _discover_from_root       4.19s
    phase 3  _fetch_root_advertised   13.97s   <- cancelled here
    TOTAL                             18.16s   <- budget exceeded
    html_spec_refs: ['https://petstore3.swagger.io/api/v3/openapi.json']
    tools: 0

and the spec itself fetches in **1.2s** (curl, two samples: 1.24s, 1.17s, 200,
17,106 bytes). So roughly TWELVE of those fourteen seconds were spent waiting for
a slot, and the site's own advertised spec -- already discovered, one cheap fetch
away from 19 callable tools -- was thrown away.

⚠ THE FIX IS NOT MORE TIME. Raising the budget buys this one site a pass and
leaves every slower site starved, and unbounded discovery is exactly what the
budget exists to prevent. What the site ADVERTISED gets its own small allowance,
so a guess can never crowd out an answer.

⚠ THIS TEST HAD TO BE REBUILT ONCE. Its first version made the root and spec
fetches instant, so Phase 2 finished before the background probes had taken any
slots and Phase 3 sailed through -- it passed against the unfixed code and proved
nothing. A control that cannot fail is worthless: the probes must provably be
HOLDING the slots at the moment Phase 3 asks for one.
"""

from __future__ import annotations

import asyncio

import pytest

from hydra_aci.heads.head1_scout import ProtocolScout

_BASE = "https://spec.example"
_SPEC_URL = f"{_BASE}/api/v3/openapi.json"

_SPEC_BODY = b"""{
  "openapi": "3.0.0",
  "info": {"title": "Demo", "version": "1"},
  "servers": [{"url": "https://spec.example"}],
  "paths": {
    "/pet/{petId}": {"get": {"operationId": "getPetById",
      "parameters": [{"name": "petId", "in": "path", "required": true,
                      "schema": {"type": "integer"}}],
      "responses": {"200": {"description": "ok"}}}},
    "/pet": {"post": {"operationId": "addPet",
      "responses": {"200": {"description": "ok"}}}}
  }
}"""

_ROOT_HTML = (
    b'<html><head><title>Swagger UI</title></head><body>'
    b'<div id="swagger-ui"></div>'
    b'<script src="./swagger-initializer.js"></script>'
    b"</body></html>"
)
_INITIALIZER = (
    b'window.ui = SwaggerUIBundle({ url: "/api/v3/openapi.json", '
    b'dom_id: "#swagger-ui" })'
)


class _Fetched:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self.body = body
        self.status_code = status
        self.headers: dict = {"Content-Type": "application/json"}


def _scout_on_a_slow_host(
    *, sweep_delay: float, advertised_delay: float, budget: float
) -> ProtocolScout:
    """The measured shape: 29 slow blind guesses against 3 slots, and a spec the
    site advertised that costs one quick fetch.

    `advertised_delay` is what makes this discriminate -- it lets the background
    probes actually TAKE the slots before Phase 3 asks, which is the live
    condition (petstore's root took 4.19s).
    """
    scout = ProtocolScout()
    scout.discovery_budget_seconds = budget

    async def _fetch(url, headers=None, max_bytes=None, **kw):
        if url.rstrip("/") == _BASE:
            await asyncio.sleep(advertised_delay)
            return _Fetched(_ROOT_HTML)
        if url.endswith("swagger-initializer.js"):
            await asyncio.sleep(advertised_delay)
            return _Fetched(_INITIALIZER)
        if url == _SPEC_URL:
            await asyncio.sleep(advertised_delay)
            return _Fetched(_SPEC_BODY)
        await asyncio.sleep(sweep_delay)  # a blind guess, and there are 29
        return _Fetched(b"nope", status=404)

    scout._fetch_resource = _fetch  # type: ignore[method-assign]
    return scout


@pytest.mark.asyncio
async def test_a_slow_blind_sweep_does_not_cost_us_the_advertised_spec() -> None:
    """THE MEASURED CASE, in miniature."""
    scout = _scout_on_a_slow_host(
        sweep_delay=6.0, advertised_delay=0.25, budget=3.0
    )

    results = await scout.scout(_BASE)

    assert _SPEC_URL in (results.get("html_spec_refs") or []), (
        "the site's own advertised spec url was never even read"
    )
    tools = (results.get("fallback_tools") or []) + (results.get("tools") or [])
    names = {str(t.get("name")) for t in tools if isinstance(t, dict)}
    assert {"getPetById", "addPet"} <= names, (
        f"the advertised spec was discovered and then never compiled: {sorted(names)}"
    )


@pytest.mark.asyncio
async def test_the_budget_is_still_enforced() -> None:
    """THE BOUND. Fix the starvation, do not buy more time: a genuinely slow site
    still returns inside its budget rather than hanging."""
    scout = _scout_on_a_slow_host(
        sweep_delay=30.0, advertised_delay=25.0, budget=2.0
    )

    started = asyncio.get_running_loop().time()
    results = await scout.scout(_BASE)
    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed < 12.0, f"discovery ran {elapsed:.1f}s against a 2s budget"
    assert isinstance(results, dict)


@pytest.mark.asyncio
async def test_a_site_with_no_spec_gains_nothing() -> None:
    """A page that advertises nothing must not gain tools from this."""
    scout = ProtocolScout()
    scout.discovery_budget_seconds = 4.0

    async def _fetch(url, headers=None, max_bytes=None, **kw):
        if url.rstrip("/") == _BASE:
            return _Fetched(b"<html><body><h1>Books</h1></body></html>")
        return _Fetched(b"nope", status=404)

    scout._fetch_resource = _fetch  # type: ignore[method-assign]

    results = await scout.scout(_BASE)

    assert (results.get("html_spec_refs") or []) == []
    assert not (results.get("fallback_tools") or [])
