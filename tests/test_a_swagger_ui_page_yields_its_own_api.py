"""A page that documents an API must yield the API, not the page's widgets.

MEASURED, live, on the canonical OpenAPI demo site:

    hydra tools list https://petstore3.swagger.io
      -> EXIT 0, 92 tools
      -> source_head counts: {'H2': 321}      <- every tool from the DOM
      -> actions: click x148, type x3, ...    <- not one api_call
      -> "Head 1: discovery exceeded the 18.0s wall-clock budget"

So the flagship command returns the Swagger UI page's OWN CONTROLS -- a text box
called "text field for Explore", a button called "Explore" -- instead of the 19
API operations the page exists to document. A plausible-looking catalog that is
not the capability.

The spec is not hidden. It is served, 200, at `/api/v3/openapi.json`. H1 misses
it because:

  * the blind path sweep carries `/api/v1/openapi.json` and
    `/api/v2/openapi.json` but not v3, and extending that list site by site is
    the carve-out this project forbids; and
  * `_extract_html_spec_refs` returns **[]** for the real page, even though its
    HTML names both `swagger-initializer` and `swagger-ui` -- MEASURED.

Swagger UI keeps its configuration in a standard file, `swagger-initializer.js`,
and that file carries the spec URL as a literal. Petstore's, fetched live:

    const ossServices = `petstore3.swagger.io=https://petstore3.swagger.io/api/v3/openapi.json,
                         petstore31.swagger.io=https://petstore31.swagger.io/api/v31/openapi.json,
                         ...`
    window.ui = SwaggerUIBundle({ url: definitionURL, ... })

so the answer is in the page's own configuration, and reading it works for EVERY
Swagger UI deployment rather than for one host.

⚠ BOUNDED, because H1 is ALREADY over its 18s budget on this very site. The
follow fires only when the HTML names a swagger initializer AND the ordinary
scan found nothing, so a page with no API pays nothing. It also runs in Phase 2,
which the discovery loop deliberately protects from the slow path sweep.
"""

from __future__ import annotations

from hydra_aci.heads.head1_scout import (
    _extract_spec_urls_from_script,
    _swagger_initializer_refs,
)

_BASE = "https://petstore3.swagger.io"

#: The real file, fetched live from petstore3.swagger.io/swagger-initializer.js.
_REAL_INITIALIZER = """
window.onload = function() {
    const defaultDefinitionUrl = "https://petstore.swagger.io/v2/swagger.json";
    const ossServices = `petstore3.swagger.io=https://petstore3.swagger.io/api/v3/openapi.json,petstore31.swagger.io=https://petstore31.swagger.io/api/v31/openapi.json,petstore.swagger.io=https://petstore.swagger.io/v2/swagger.json`;
    const definitionURL = ossServiceMatch ? ossServiceMatch[1] : defaultDefinitionUrl;
      window.ui = SwaggerUIBundle({
        url: definitionURL,
        "dom_id": "#swagger-ui",
      })
};
"""

_REAL_PAGE = """
<!DOCTYPE html><html><head><title>Swagger UI</title>
<link rel="stylesheet" href="./swagger-ui.css">
</head><body>
<div id="swagger-ui"></div>
<script src="./swagger-ui-bundle.js" charset="UTF-8"></script>
<script src="./swagger-initializer.js" charset="UTF-8"></script>
</body></html>
"""


def test_the_initializer_is_found_from_the_real_page() -> None:
    """THE MEASURED PAGE: its HTML names the initializer; discovery must see it."""
    refs = _swagger_initializer_refs(_REAL_PAGE, _BASE)

    assert any("swagger-initializer.js" in r for r in refs), refs
    assert all(r.startswith("https://petstore3.swagger.io") for r in refs), refs


def test_the_spec_url_is_read_out_of_the_initializer() -> None:
    """THE MEASURED CASE, and the host-matching branch: several specs are listed
    and the one belonging to THIS host is the answer."""
    urls = _extract_spec_urls_from_script(_REAL_INITIALIZER, _BASE)

    assert "https://petstore3.swagger.io/api/v3/openapi.json" in urls
    assert urls[0] == "https://petstore3.swagger.io/api/v3/openapi.json", (
        f"the host's own spec must come first, got {urls}"
    )


def test_a_plain_literal_url_is_read_too() -> None:
    """Most Swagger UI deployments write the path literally."""
    script = 'window.ui = SwaggerUIBundle({ url: "/v3/api-docs", dom_id: "#x" })'

    urls = _extract_spec_urls_from_script(script, _BASE)

    assert "https://petstore3.swagger.io/v3/api-docs" in urls


def test_an_ordinary_page_names_no_initializer() -> None:
    """THE BOUND THAT MATTERS: H1 is already over its wall-clock budget, so a
    page with no API must not cost a single extra fetch."""
    for html in (
        "<html><body><h1>Books to Scrape</h1><a href='/x'>next</a></body></html>",
        "<html><head><script src='/static/app.js'></script></head><body/></html>",
        "",
    ):
        assert _swagger_initializer_refs(html, _BASE) == []


def test_a_script_with_no_spec_yields_nothing() -> None:
    """Finding the initializer is not the same as finding a spec."""
    assert _extract_spec_urls_from_script("window.onload = function(){};", _BASE) == []


def test_nothing_off_host_is_followed_at_all() -> None:
    """A spec on another origin is DROPPED, not merely deprioritised.

    Petstore's real initializer names NINE spec urls across seven hosts. Keeping
    them would have the next phase fetch eight other people's specs -- and could
    compile generator.swagger.io's API in answer to a question about petstore,
    which is the silent wrongness this project rates worst. It is also eight
    wasted fetches against a budget H1 is already over."""
    urls = _extract_spec_urls_from_script(_REAL_INITIALIZER, _BASE)

    assert urls == ["https://petstore3.swagger.io/api/v3/openapi.json"], urls
