"""A spec URL the root page merely MENTIONS must not crash the whole run.

`_extract_html_spec_refs` harvests `url: "....json"` from ANYWHERE in the root
HTML -- consent-banner configs, i18n bundles, feature-flag blobs -- and
`_fetch_root_advertised_specs` then fetches each one with no same-origin
restriction. `ProtocolScout._fetch_resource` deliberately re-raises
`EgressDenied` (head1_scout.py:1177), `egress.py` raises it with
`EgressReason.DNS_FAILURE` when a host does not resolve, and `scout()`'s only
guard is `except asyncio.TimeoutError`. `EgressDenied` is a `RuntimeError`, so
it sails through `scout()`, through `sdk._scout`, through
`orchestrator._mount_impl`, and out of `run()` uncaught -- past a seam whose own
comment promises "never an uncaught raise out of run() (plan.md 2A.1: fail
closed)".

PREDICTION (written before the fix):
  * BEFORE -- `test_a_dead_third_party_spec_url_does_not_crash_the_scout`
    raises `EgressDenied` out of `scout()`.
  * AFTER  -- `scout()` returns a dict, records the dead URL as a failed probe
    and names it in `discovery_reports`. Nothing is silent.
  * THE BOUND -- a spec that genuinely fetches and parses is STILL discovered,
    including when a dead third-party URL is advertised ahead of it. Degrading
    discovery to "always empty" would be worse than the crash, because it would
    be silent.
  * REFUTED IF -- `scout()` already returns normally today, or if the guard
    costs a discovery that works today.
"""

from types import SimpleNamespace

import pytest

from hydra_aci.egress import EgressDecision, EgressDenied, EgressPolicy, EgressReason
from hydra_aci.heads.head1_scout import ProtocolScout

DEAD_CDN_SPEC = "https://cdn.vendor.example/config.json"
SITE = "https://site.example"
GOOD_SPEC = "https://site.example/static/api-spec.json"

# A consent-manager config blob -- the benign, extremely common shape. The page
# never claims this is an API spec; the regex simply sees `url: "....json"`.
ROOT_HTML_WITH_DEAD_CDN_REF = (
    "<html><head><script>"
    'window.OneTrustCfg = { url: "https://cdn.vendor.example/config.json" };'
    "</script></head><body>hello</body></html>"
)

ROOT_HTML_WITH_GOOD_SPEC = (
    "<html><head><script>"
    'SwaggerUIBundle({ url: "https://site.example/static/api-spec.json" });'
    "</script></head><body>docs</body></html>"
)

# Dead CDN ref FIRST, the real spec SECOND -- this is what discriminates a
# per-candidate guard from one try/except wrapped around the whole loop.
ROOT_HTML_DEAD_THEN_GOOD = (
    "<html><head><script>"
    'window.OneTrustCfg = { url: "https://cdn.vendor.example/config.json" };'
    'SwaggerUIBundle({ url: "https://site.example/static/api-spec.json" });'
    "</script></head><body>docs</body></html>"
)

OPENAPI_SPEC_JSON = (
    '{"openapi": "3.0.0", "info": {"title": "Site API", "version": "1.0"}, '
    '"paths": {"/widgets": {"get": {"operationId": "listWidgets", '
    '"responses": {"200": {"description": "ok"}}}}}}'
)


def _dns_failure(url: str) -> EgressDenied:
    """Exactly what `egress.py` raises for a host the resolver cannot resolve."""
    return EgressDenied(
        EgressDecision(
            False,
            EgressReason.DNS_FAILURE,
            url,
            host="cdn.vendor.example",
            detail="DNS resolution failed: [Errno -2] Name or service not known",
        )
    )


class ScriptedEgress(EgressPolicy):
    """Hermetic egress: serves a routing table, never touches the network."""

    def __init__(self, routes: dict) -> None:
        super().__init__()
        self._routes = routes
        self.requested: list = []

    async def fetch(self, method: str, url: str, **_kwargs: object) -> object:
        self.requested.append(url)
        handler = self._routes.get(url)
        if isinstance(handler, BaseException):
            raise handler
        if handler is None:
            return SimpleNamespace(status_code=404, headers={}, body=b"", url=url)
        status, body = handler
        return SimpleNamespace(
            status_code=status,
            headers={"Content-Type": "application/json"},
            body=body.encode("utf-8"),
            url=url,
        )


@pytest.mark.asyncio
async def test_a_dead_third_party_spec_url_does_not_crash_the_scout() -> None:
    policy = ScriptedEgress(
        {
            f"{SITE}/": (200, ROOT_HTML_WITH_DEAD_CDN_REF),
            DEAD_CDN_SPEC: _dns_failure(DEAD_CDN_SPEC),
        }
    )

    results = await ProtocolScout(egress_policy=policy).scout(SITE)

    assert DEAD_CDN_SPEC in policy.requested, "the dead ref was never even reached"
    assert isinstance(results, dict)
    assert results["api_found"] is False
    # Not silent: the refusal is named where a caller can read it.
    assert results["probes"].get(DEAD_CDN_SPEC) is False
    reports = [
        r
        for r in results.get("discovery_reports", [])
        if r.get("url") == DEAD_CDN_SPEC and r.get("source") == "root_advertised_spec"
    ]
    assert reports, f"the dead spec URL left no discovery report: {results.get('discovery_reports')}"
    assert any("dns" in (r.get("detail", "") + r.get("reason", "")).lower() for r in reports), (
        f"the report does not name the cause: {reports}"
    )


@pytest.mark.asyncio
async def test_an_advertised_spec_that_parses_is_still_discovered() -> None:
    """THE BOUND: the guard must not degrade discovery to 'always empty'."""
    policy = ScriptedEgress(
        {
            f"{SITE}/": (200, ROOT_HTML_WITH_GOOD_SPEC),
            GOOD_SPEC: (200, OPENAPI_SPEC_JSON),
        }
    )

    results = await ProtocolScout(egress_policy=policy).scout(SITE)

    assert results["api_found"] is True
    assert results["api_type"] == "openapi"
    assert results["probes"].get(GOOD_SPEC) is True
    assert any(
        "listWidgets" in str(tool) for tool in results.get("fallback_tools", [])
    ), f"no tool was compiled from the advertised spec: {results.get('fallback_tools')}"


@pytest.mark.asyncio
async def test_a_dead_spec_advertised_first_does_not_hide_a_good_one_after_it() -> None:
    """The guard is PER CANDIDATE, not one try/except around the whole loop."""
    policy = ScriptedEgress(
        {
            f"{SITE}/": (200, ROOT_HTML_DEAD_THEN_GOOD),
            DEAD_CDN_SPEC: _dns_failure(DEAD_CDN_SPEC),
            GOOD_SPEC: (200, OPENAPI_SPEC_JSON),
        }
    )

    results = await ProtocolScout(egress_policy=policy).scout(SITE)

    assert results["probes"].get(DEAD_CDN_SPEC) is False
    assert results["api_found"] is True
    assert results["probes"].get(GOOD_SPEC) is True
    assert any("listWidgets" in str(tool) for tool in results.get("fallback_tools", []))
