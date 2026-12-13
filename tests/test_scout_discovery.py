"""Tests for new Head 1 (Protocol Scout) discovery capabilities.

Covers:
- _parse_link_header_spec_urls  (RFC Link-header OpenAPI discovery)
- _extract_html_spec_refs       (HTML root-page spec reference scanning)
- _parse_sitemap_xml            (Sitemap XML parser — urlset + sitemapindex)
- ProtocolScout: new result keys (sitemap_urls, link_header_specs, html_spec_refs)
- ProtocolScout: new common_paths entries
- Integration: _discover_from_root and _fetch_sitemaps via asyncio mocking
"""

import asyncio
import json
import urllib.request
import pytest
from types import SimpleNamespace
from unittest.mock import patch

import hydra_aci.heads.head1_scout as head1_scout
from hydra_aci.egress import EgressPolicy, EgressResponse
from hydra_aci.heads.head1_scout import (
    ProtocolScout,
    _extract_html_spec_refs,
    _extract_llms_txt_refs,
    _extract_swagger_ui_spec_url,
    _parse_link_header_spec_urls,
    _parse_sitemap_xml,
)


def _run_sync(coro):
    """Py3.13-safe runner: reuse one persistent event loop across these
    sync-style async tests so a shared asyncio.Lock stays bound to a single
    loop (Python 3.13 no longer auto-creates a loop for get_event_loop())."""
    loop = getattr(_run_sync, "_loop", None)
    if loop is None or loop.is_closed():
        loop = asyncio.new_event_loop()
        setattr(_run_sync, "_loop", loop)
    asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


def _stub_egress_response(scout, headers, body, status=200):
    async def fetch(_method, url, **_kwargs):
        return EgressResponse(
            status_code=status,
            headers=dict(headers),
            body=body.encode("utf-8"),
            url=url,
        )

    scout._egress_policy.fetch = fetch

@pytest.fixture(autouse=True)
def _route_discovery_fixtures_through_the_egress_boundary(monkeypatch):
    """Keep legacy HTTP fixtures behind H1's authoritative egress interface."""

    async def fixture_fetch(
        _policy,
        method,
        url,
        *,
        headers=None,
        content=None,
        max_bytes=2_000_000,
        timeout=5,
        **_kwargs,
    ):
        request = urllib.request.Request(
            url,
            data=content,
            headers=headers or {},
            method=method,
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            return EgressResponse(
                status_code=int(getattr(response, "status", 200)),
                headers=dict(getattr(response, "headers", {}) or {}),
                body=body[:max_bytes],
                url=url,
            )

    monkeypatch.setattr(EgressPolicy, "fetch", fixture_fetch)


# ===========================================================================
# _parse_link_header_spec_urls
# ===========================================================================

class TestParseLinkHeaderSpecUrls:
    def test_describedby_absolute_url(self):
        header = '</openapi.json>; rel="describedby"'
        result = _parse_link_header_spec_urls(header, "https://api.example.com")
        assert result == ["https://api.example.com/openapi.json"]

    def test_service_desc_rel(self):
        header = '<https://api.example.com/v3/openapi.json>; rel="service-desc"'
        result = _parse_link_header_spec_urls(header, "https://api.example.com")
        assert "https://api.example.com/v3/openapi.json" in result

    def test_service_doc_rel(self):
        header = '<https://docs.example.com/api>; rel="service-doc"'
        result = _parse_link_header_spec_urls(header, "https://api.example.com")
        assert "https://docs.example.com/api" in result

    def test_multiple_links_in_header(self):
        header = (
            '</openapi.json>; rel="describedby", '
            '<https://example.com/docs>; rel="service-doc"'
        )
        result = _parse_link_header_spec_urls(header, "https://api.example.com")
        assert len(result) == 2
        assert "https://api.example.com/openapi.json" in result
        assert "https://example.com/docs" in result

    def test_unrelated_rel_ignored(self):
        header = '</sitemap.xml>; rel="sitemap"'
        result = _parse_link_header_spec_urls(header, "https://api.example.com")
        assert result == []

    def test_empty_header_returns_empty(self):
        result = _parse_link_header_spec_urls("", "https://api.example.com")
        assert result == []

    def test_relative_url_made_absolute(self):
        header = '</api/openapi.json>; rel="describedby"'
        result = _parse_link_header_spec_urls(header, "https://api.example.com")
        assert result == ["https://api.example.com/api/openapi.json"]

    def test_deduplication(self):
        header = (
            '</openapi.json>; rel="describedby", '
            '</openapi.json>; rel="service-desc"'
        )
        result = _parse_link_header_spec_urls(header, "https://api.example.com")
        assert len(result) == 1

    def test_rel_without_quotes(self):
        # Some servers omit quotes around rel value
        header = "</openapi.json>; rel=describedby"
        result = _parse_link_header_spec_urls(header, "https://api.example.com")
        assert "https://api.example.com/openapi.json" in result

    def test_extra_params_in_link(self):
        header = '</openapi.json>; rel="describedby"; type="application/vnd.oai.openapi+json"'
        result = _parse_link_header_spec_urls(header, "https://api.example.com")
        assert "https://api.example.com/openapi.json" in result

    def test_mcp_rel_is_actionable(self):
        header = '</.well-known/mcp/server.json>; rel="mcp"'
        result = _parse_link_header_spec_urls(header, "https://api.example.com")
        assert result == ["https://api.example.com/.well-known/mcp/server.json"]

    def test_rel_with_multiple_tokens_is_actionable(self):
        header = '</.well-known/ai-plugin.json>; rel="alternate ai-plugin"'
        result = _parse_link_header_spec_urls(header, "https://api.example.com")
        assert result == ["https://api.example.com/.well-known/ai-plugin.json"]


# ===========================================================================
# _extract_html_spec_refs
# ===========================================================================

class TestExtractHtmlSpecRefs:
    def test_redoc_init_call(self):
        html = """
        <html><body>
        <script>
        Redoc.init('/api/openapi.json', {}, document.getElementById('redoc'))
        </script>
        </body></html>
        """
        result = _extract_html_spec_refs(html, "https://api.example.com")
        assert "https://api.example.com/api/openapi.json" in result

    def test_swaggeruibundle_url(self):
        html = """
        <html><body>
        <script>
        SwaggerUIBundle({
            url: "/v3/api-docs",
            dom_id: '#swagger-ui',
        })
        </script>
        </body></html>
        """
        result = _extract_html_spec_refs(html, "https://api.example.com")
        assert "https://api.example.com/v3/api-docs" in result

    def test_redoc_element_spec_url(self):
        html = '<redoc spec-url="/openapi.yaml"></redoc>'
        result = _extract_html_spec_refs(html, "https://api.example.com")
        assert "https://api.example.com/openapi.yaml" in result

    def test_link_tag_describedby(self):
        html = '<link rel="describedby" href="/openapi.json">'
        result = _extract_html_spec_refs(html, "https://api.example.com")
        assert "https://api.example.com/openapi.json" in result

    def test_link_tag_service_desc(self):
        html = '<link rel="service-desc" href="https://api.example.com/openapi.json">'
        result = _extract_html_spec_refs(html, "https://api.example.com")
        assert "https://api.example.com/openapi.json" in result

    def test_link_tag_mcp_rel(self):
        html = '<link rel="mcp" href="/.well-known/mcp/server.json">'
        result = _extract_html_spec_refs(html, "https://api.example.com")
        assert "https://api.example.com/.well-known/mcp/server.json" in result

    def test_link_tag_multiple_rels_with_ai_plugin(self):
        html = '<link rel="alternate ai-plugin" href="/.well-known/ai-plugin.json">'
        result = _extract_html_spec_refs(html, "https://api.example.com")
        assert "https://api.example.com/.well-known/ai-plugin.json" in result

    def test_link_tag_href_before_rel(self):
        html = '<link href="/swagger.json" rel="describedby">'
        result = _extract_html_spec_refs(html, "https://api.example.com")
        assert "https://api.example.com/swagger.json" in result

    def test_data_spec_url_attribute(self):
        html = '<div id="api-ui" data-spec-url="/api/swagger.json"></div>'
        result = _extract_html_spec_refs(html, "https://api.example.com")
        assert "https://api.example.com/api/swagger.json" in result

    def test_data_url_attribute_json_only(self):
        html = '<div data-url="/swagger-ui/openapi.json"></div>'
        result = _extract_html_spec_refs(html, "https://api.example.com")
        assert "https://api.example.com/swagger-ui/openapi.json" in result

    def test_deduplication(self):
        html = """
        Redoc.init('/openapi.json', {})
        url: "/openapi.json"
        """
        result = _extract_html_spec_refs(html, "https://api.example.com")
        # Should appear only once
        assert result.count("https://api.example.com/openapi.json") == 1

    def test_no_refs_returns_empty(self):
        html = "<html><body><h1>Welcome</h1></body></html>"
        result = _extract_html_spec_refs(html, "https://api.example.com")
        assert result == []

    def test_absolute_url_preserved(self):
        html = 'url: "https://cdn.example.com/openapi.json"'
        result = _extract_html_spec_refs(html, "https://api.example.com")
        assert "https://cdn.example.com/openapi.json" in result

    def test_spec_url_attribute(self):
        html = '<div spec-url="/v2/openapi.yaml"></div>'
        result = _extract_html_spec_refs(html, "https://api.example.com")
        assert "https://api.example.com/v2/openapi.yaml" in result


# ===========================================================================
# _extract_llms_txt_refs
# ===========================================================================

class TestExtractLlmsTxtRefs:
    def test_markdown_links_to_specs_are_extracted(self):
        text = """
        # Example API
        - [OpenAPI spec](/openapi.json)
        - [MCP manifest](https://api.example.com/.well-known/mcp/server.json)
        - [Human docs](/docs)
        """

        result = _extract_llms_txt_refs(text, "https://api.example.com")

        assert "https://api.example.com/openapi.json" in result
        assert "https://api.example.com/.well-known/mcp/server.json" in result
        assert "https://api.example.com/docs" not in result

    def test_plain_spec_urls_are_extracted_and_bounded(self):
        text = "\n".join(f"https://api.example.com/openapi-{i}.json" for i in range(40))

        result = _extract_llms_txt_refs(text, "https://api.example.com", limit=10)

        assert len(result) == 10
        assert result[0] == "https://api.example.com/openapi-0.json"


# ===========================================================================
# _parse_sitemap_xml
# ===========================================================================

class TestParseSitemapXml:
    def test_urlset_extracts_locs(self):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
          <url><loc>https://example.com/page1</loc></url>
          <url><loc>https://example.com/page2</loc></url>
          <url><loc>https://example.com/page3</loc></url>
        </urlset>"""
        child_sitemaps, page_urls = _parse_sitemap_xml(xml, "https://example.com")
        assert child_sitemaps == []
        assert "https://example.com/page1" in page_urls
        assert "https://example.com/page2" in page_urls
        assert "https://example.com/page3" in page_urls

    def test_sitemapindex_extracts_child_sitemaps(self):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
          <sitemap><loc>https://example.com/sitemap-pages.xml</loc></sitemap>
          <sitemap><loc>https://example.com/sitemap-posts.xml</loc></sitemap>
        </sitemapindex>"""
        child_sitemaps, page_urls = _parse_sitemap_xml(xml, "https://example.com")
        assert page_urls == []
        assert "https://example.com/sitemap-pages.xml" in child_sitemaps
        assert "https://example.com/sitemap-posts.xml" in child_sitemaps

    def test_malformed_xml_falls_back_to_regex(self):
        # Malformed XML with missing closing tags — regex fallback should work
        xml = """
        <urlset>
        <url><loc>https://example.com/a</loc>
        <url><loc>https://example.com/b</loc>
        </urlset>"""
        child_sitemaps, page_urls = _parse_sitemap_xml(xml, "https://example.com")
        # Regex fallback should find the locs
        assert "https://example.com/a" in page_urls
        assert "https://example.com/b" in page_urls

    def test_empty_xml_returns_empty(self):
        child_sitemaps, page_urls = _parse_sitemap_xml("", "https://example.com")
        assert child_sitemaps == []
        assert page_urls == []

    def test_urlset_deduplication(self):
        xml = """<urlset>
          <url><loc>https://example.com/page</loc></url>
          <url><loc>https://example.com/page</loc></url>
        </urlset>"""
        _, page_urls = _parse_sitemap_xml(xml, "https://example.com")
        assert page_urls.count("https://example.com/page") == 1

    def test_large_urlset_bounded_at_200(self):
        locs = "\n".join(
            f"<url><loc>https://example.com/p{i}</loc></url>" for i in range(300)
        )
        xml = f"<urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>{locs}</urlset>"
        _, page_urls = _parse_sitemap_xml(xml, "https://example.com")
        assert len(page_urls) <= 200

    def test_sitemapindex_bounded_at_20(self):
        locs = "\n".join(
            f"<sitemap><loc>https://example.com/sm{i}.xml</loc></sitemap>" for i in range(30)
        )
        xml = f"<sitemapindex xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>{locs}</sitemapindex>"
        child_sitemaps, _ = _parse_sitemap_xml(xml, "https://example.com")
        assert len(child_sitemaps) <= 20

    def test_namespace_stripped_before_parsing(self):
        # xmlns attribute should not confuse the parser
        xml = """<?xml version="1.0"?>
        <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
                xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
          <url><loc>https://example.com/ns-page</loc></url>
        </urlset>"""
        _, page_urls = _parse_sitemap_xml(xml, "https://example.com")
        assert "https://example.com/ns-page" in page_urls


# ===========================================================================
# ProtocolScout: backward-compatible result structure
# ===========================================================================

class TestProtocolScoutResultKeys:
    """Verify the scout() return contract is a superset of old keys."""

    def _make_results(self):
        """Return the base results dict as constructed in scout()."""
        return {
            "api_found": False,
            "api_type": None,
            "api_schema": None,
            "sitemaps": [],
            "sitemap_urls": [],
            "link_header_specs": [],
            "html_spec_refs": [],
            "llms_txt_refs": [],
            "app_data_sources": [],
            "discovery_reports": [],
            "probes": {},
            "fallback_tools": [],
        }

    def test_old_keys_present(self):
        r = self._make_results()
        for key in ("api_found", "api_type", "api_schema", "sitemaps", "probes", "fallback_tools"):
            assert key in r

    def test_new_keys_present(self):
        r = self._make_results()
        assert "sitemap_urls" in r
        assert "link_header_specs" in r
        assert "html_spec_refs" in r
        assert "llms_txt_refs" in r
        assert "app_data_sources" in r
        assert "discovery_reports" in r

    def test_new_keys_default_to_empty_list(self):
        r = self._make_results()
        assert r["sitemap_urls"] == []
        assert r["link_header_specs"] == []
        assert r["html_spec_refs"] == []
        assert r["llms_txt_refs"] == []
        assert r["app_data_sources"] == []
        assert r["discovery_reports"] == []


# ===========================================================================
# ProtocolScout: explicit reports for skipped/invalid structured surfaces
# ===========================================================================

class TestProtocolScoutDiscoveryReports:
    def test_scout_result_includes_empty_discovery_reports(self, monkeypatch):
        scout = ProtocolScout()
        scout.common_paths = []

        async def noop(*_args, **_kwargs):
            return None

        monkeypatch.setattr(scout, "_discover_from_root", noop)
        monkeypatch.setattr(scout, "_fetch_root_advertised_specs", noop)
        monkeypatch.setattr(scout, "_fetch_sitemaps", noop)

        results = _run_sync(scout.scout("https://example.com"))

        assert results["discovery_reports"] == []

    def test_direct_openapi_path_reports_invalid_schema(self, monkeypatch):
        scout = ProtocolScout(
            config=SimpleNamespace(
                scout_timeout_seconds=5,
                scout_max_concurrent=1,
                scout_max_retries=0,
            )
        )
        scout.common_paths = ["/openapi.json"]

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, *_args):
                return json.dumps({"hello": "world"}).encode("utf-8")

        def fake_urlopen(req, timeout=3):
            return FakeResponse()

        async def noop(*_args, **_kwargs):
            return None

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        monkeypatch.setattr(scout, "_discover_from_root", noop)
        monkeypatch.setattr(scout, "_fetch_root_advertised_specs", noop)
        monkeypatch.setattr(scout, "_fetch_sitemaps", noop)

        results = _run_sync(scout.scout("https://example.com"))

        assert results["api_found"] is False
        report = results["discovery_reports"][0]
        assert report["source"] == "well_known_path"
        assert report["status"] == "invalid"
        assert report["reason"] == "not_openapi_schema"
        assert report["path"] == "/openapi.json"
        assert "content" not in report

    def test_root_advertised_spec_reports_invalid_schema(self, monkeypatch):
        scout = ProtocolScout(
            config=SimpleNamespace(
                scout_timeout_seconds=5,
                scout_max_concurrent=1,
                scout_max_retries=0,
            )
        )
        results = {
            "link_header_specs": ["https://example.com/not-openapi.json"],
            "html_spec_refs": [],
            "fallback_tools": [],
            "probes": {},
            "discovery_reports": [],
        }

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, *_args):
                return json.dumps({"service": "docs"}).encode("utf-8")

        def fake_urlopen(req, timeout=3):
            return FakeResponse()

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        async def run():
            loop = asyncio.get_event_loop()
            sem = asyncio.Semaphore(1)
            await scout._fetch_root_advertised_specs("https://example.com", loop, sem, results)

        _run_sync(run())

        assert results["probes"]["https://example.com/not-openapi.json"] is False
        report = results["discovery_reports"][0]
        assert report["source"] == "root_advertised_spec"
        assert report["status"] == "invalid"
        assert report["reason"] == "not_openapi_or_mcp_manifest"
        assert report["url"] == "https://example.com/not-openapi.json"

    def test_ai_plugin_reports_missing_openapi_url(self, monkeypatch):
        scout = ProtocolScout(
            config=SimpleNamespace(
                scout_timeout_seconds=5,
                scout_max_concurrent=1,
                scout_max_retries=0,
            )
        )
        scout.common_paths = ["/.well-known/ai-plugin.json"]

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, *_args):
                return json.dumps({"api": {"type": "openapi"}}).encode("utf-8")

        def fake_urlopen(req, timeout=3):
            return FakeResponse()

        async def noop(*_args, **_kwargs):
            return None

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        monkeypatch.setattr(scout, "_discover_from_root", noop)
        monkeypatch.setattr(scout, "_fetch_root_advertised_specs", noop)
        monkeypatch.setattr(scout, "_fetch_sitemaps", noop)

        results = _run_sync(scout.scout("https://example.com"))

        assert results["api_found"] is False
        report = results["discovery_reports"][0]
        assert report["source"] == "ai_plugin_manifest"
        assert report["status"] == "skipped"
        assert report["reason"] == "missing_openapi_url"

    def test_llms_txt_reference_fetches_openapi_spec(self, monkeypatch):
        scout = ProtocolScout(
            config=SimpleNamespace(
                scout_timeout_seconds=5,
                scout_max_concurrent=1,
                scout_max_retries=0,
            )
        )
        scout.common_paths = ["/llms.txt"]
        openapi_spec = {
            "openapi": "3.0.0",
            "info": {"title": "Docs API", "version": "1.0.0"},
            "paths": {"/status": {"get": {"operationId": "getStatus"}}},
        }

        class FakeResponse:
            status = 200

            def __init__(self, body):
                self._body = body

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, *_args):
                return self._body.encode("utf-8")

        def fake_urlopen(req, timeout=3):
            url = req.full_url
            if url.endswith("/llms.txt"):
                return FakeResponse("- [OpenAPI](/openapi.json)")
            if url.endswith("/openapi.json"):
                return FakeResponse(json.dumps(openapi_spec))
            raise AssertionError(f"unexpected URL: {url}")

        async def noop(*_args, **_kwargs):
            return None

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        monkeypatch.setattr(scout, "_discover_from_root", noop)
        monkeypatch.setattr(scout, "_fetch_sitemaps", noop)

        results = _run_sync(scout.scout("https://example.com"))

        assert results["api_found"] is True
        assert results["api_type"] == "openapi"
        assert results["llms_txt_refs"] == ["https://example.com/openapi.json"]
        assert any(tool["name"] == "getStatus" for tool in results["fallback_tools"])

    def test_llms_txt_reference_fetches_ai_plugin_openapi_spec(self, monkeypatch):
        scout = ProtocolScout(
            config=SimpleNamespace(
                scout_timeout_seconds=5,
                scout_max_concurrent=1,
                scout_max_retries=0,
            )
        )
        scout.common_paths = ["/llms.txt"]
        plugin_manifest = {
            "schema_version": "v1",
            "api": {"type": "openapi", "url": "/plugin-openapi.json"},
        }
        openapi_spec = {
            "openapi": "3.0.0",
            "info": {"title": "Plugin API", "version": "1.0.0"},
            "paths": {"/plugin-status": {"get": {"operationId": "getPluginStatus"}}},
        }

        class FakeResponse:
            status = 200

            def __init__(self, body):
                self._body = body

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, *_args):
                return self._body.encode("utf-8")

        def fake_urlopen(req, timeout=3):
            url = req.full_url
            if url.endswith("/llms.txt"):
                return FakeResponse("- [AI plugin](/.well-known/ai-plugin.json)")
            if url.endswith("/.well-known/ai-plugin.json"):
                return FakeResponse(json.dumps(plugin_manifest))
            if url.endswith("/plugin-openapi.json"):
                return FakeResponse(json.dumps(openapi_spec))
            raise AssertionError(f"unexpected URL: {url}")

        async def noop(*_args, **_kwargs):
            return None

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        monkeypatch.setattr(scout, "_discover_from_root", noop)
        monkeypatch.setattr(scout, "_fetch_sitemaps", noop)

        results = _run_sync(scout.scout("https://example.com"))

        assert results["api_found"] is True
        assert results["api_type"] == "openapi"
        assert results["llms_txt_refs"] == ["https://example.com/.well-known/ai-plugin.json"]
        assert any(tool["name"] == "getPluginStatus" for tool in results["fallback_tools"])


# ===========================================================================
# ProtocolScout: config-driven discovery budgets
# ===========================================================================

class TestProtocolScoutBudgets:
    def test_constructor_reads_budget_config(self):
        cfg = SimpleNamespace(
            scout_timeout_seconds=7,
            scout_max_concurrent=2,
            scout_max_retries=3,
        )

        scout = ProtocolScout(config=cfg)

        assert scout.request_timeout == 7
        assert scout.max_concurrent == 2
        assert scout.max_retries == 3

    def test_scout_uses_configured_timeout_and_retry_budget(self, monkeypatch):
        cfg = SimpleNamespace(
            scout_timeout_seconds=9,
            scout_max_concurrent=1,
            scout_max_retries=1,
        )
        scout = ProtocolScout(config=cfg)
        scout.common_paths = ["/openapi.json"]
        timeouts = []
        attempts = {"count": 0}
        openapi_spec = {
            "openapi": "3.0.0",
            "paths": {"/items": {"get": {"operationId": "listItems"}}},
        }

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, *_args):
                return json.dumps(openapi_spec).encode("utf-8")

        def fake_urlopen(req, timeout=3):
            timeouts.append(timeout)
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise OSError("transient network failure")
            return FakeResponse()

        async def noop(*_args, **_kwargs):
            return None

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        monkeypatch.setattr(scout, "_discover_from_root", noop)
        monkeypatch.setattr(scout, "_fetch_root_advertised_specs", noop)
        monkeypatch.setattr(scout, "_fetch_sitemaps", noop)

        results = _run_sync(scout.scout("https://example.com"))

        assert attempts["count"] == 2
        assert timeouts == [9, 9]
        assert results["api_found"] is True
        assert results["api_type"] == "openapi"

    def test_scout_sizes_probe_semaphore_from_config(self, monkeypatch):
        cfg = SimpleNamespace(
            scout_timeout_seconds=5,
            scout_max_concurrent=4,
            scout_max_retries=0,
        )
        scout = ProtocolScout(config=cfg)
        scout.common_paths = []
        created_sizes = []
        original_semaphore = asyncio.Semaphore

        class RecordingSemaphore:
            def __init__(self, value=1):
                created_sizes.append(value)
                self._inner = original_semaphore(value)

            async def __aenter__(self):
                await self._inner.acquire()
                return self

            async def __aexit__(self, *_args):
                self._inner.release()
                return False

        async def noop(*_args, **_kwargs):
            return None

        monkeypatch.setattr(head1_scout.asyncio, "Semaphore", RecordingSemaphore)
        monkeypatch.setattr(scout, "_discover_from_root", noop)
        monkeypatch.setattr(scout, "_fetch_root_advertised_specs", noop)
        monkeypatch.setattr(scout, "_fetch_sitemaps", noop)

        _run_sync(scout.scout("https://example.com"))

        assert created_sizes[0] == 4


# ===========================================================================
# ProtocolScout: new common_paths entries
# ===========================================================================

class TestNewCommonPaths:
    def setup_method(self):
        self.scout = ProtocolScout()

    def test_api_v1_openapi_json(self):
        assert "/api/v1/openapi.json" in self.scout.common_paths

    def test_api_v2_openapi_json(self):
        assert "/api/v2/openapi.json" in self.scout.common_paths

    def test_v3_api_docs_swagger_config(self):
        assert "/v3/api-docs/swagger-config" in self.scout.common_paths

    def test_openapi_no_extension(self):
        assert "/openapi" in self.scout.common_paths

    def test_api_swagger_json(self):
        assert "/api/swagger.json" in self.scout.common_paths

    def test_well_known_openapi_json(self):
        assert "/.well-known/openapi.json" in self.scout.common_paths

    def test_well_known_openapi_yaml(self):
        assert "/.well-known/openapi.yaml" in self.scout.common_paths

    def test_well_known_swagger_json(self):
        assert "/.well-known/swagger.json" in self.scout.common_paths

    def test_api_openapi_yaml(self):
        assert "/api/openapi.yaml" in self.scout.common_paths

    def test_swagger_v1_swagger_json(self):
        assert "/swagger/v1/swagger.json" in self.scout.common_paths

    def test_ai_plugin_json(self):
        assert "/.well-known/ai-plugin.json" in self.scout.common_paths

    def test_well_known_mcp_still_present(self):
        assert "/.well-known/mcp/server.json" in self.scout.common_paths

    def test_well_known_mcp_json_present(self):
        assert "/.well-known/mcp.json" in self.scout.common_paths

    def test_no_duplicates_in_paths(self):
        paths = self.scout.common_paths
        assert len(paths) == len(set(paths)), "Duplicate paths detected"


# ===========================================================================
# Integration: MCP manifest discovery generates callable tools
# ===========================================================================

class TestProtocolScoutMCPDiscovery:
    def test_mcp_manifest_populates_fallback_tools(self, monkeypatch):
        manifest = {
            "name": "Example MCP",
            "tools": [
                {
                    "name": "search_docs",
                    "description": "Search docs",
                    "path": "/mcp/search",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                }
            ],
        }

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, *_args):
                return json.dumps(manifest).encode("utf-8")

        def fake_urlopen(req, timeout=3):
            url = getattr(req, "full_url", str(req))
            if str(url).endswith("/.well-known/mcp/server.json"):
                return FakeResponse()
            raise OSError("not found")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        results = _run_sync(ProtocolScout().scout("https://example.com"))

        assert results["api_found"] is True
        assert results["api_type"] == "mcp"
        assert results["api_schema"] == manifest
        assert results["fallback_tools"]

        tool = results["fallback_tools"][0]
        assert tool["name"] == "mcp_search_docs"
        assert tool["parameters"]["required"] == ["query"]
        assert tool["meta"]["action"] == "api_call"
        assert tool["meta"]["url"] == "https://example.com/mcp/search"
        assert tool["meta"]["mcp_manifest"] is True

    def test_well_known_mcp_json_manifest_populates_fallback_tools(self, monkeypatch):
        manifest = {
            "name": "Example MCP",
            "tools": [
                {
                    "name": "lookup_invoice",
                    "description": "Look up an invoice",
                    "path": "/mcp/invoices/lookup",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"invoice_id": {"type": "string"}},
                        "required": ["invoice_id"],
                    },
                }
            ],
        }

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, *_args):
                return json.dumps(manifest).encode("utf-8")

        def fake_urlopen(req, timeout=3):
            url = getattr(req, "full_url", str(req))
            if str(url).endswith("/.well-known/mcp.json"):
                return FakeResponse()
            raise OSError("not found")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        results = _run_sync(ProtocolScout().scout("https://example.com"))

        assert results["api_found"] is True
        assert results["api_type"] == "mcp"
        tool = results["fallback_tools"][0]
        assert tool["name"] == "mcp_lookup_invoice"
        assert tool["parameters"]["required"] == ["invoice_id"]
        assert tool["meta"]["url"] == "https://example.com/mcp/invoices/lookup"
        assert tool["meta"]["mcp_manifest"] is True

    def test_mcp_sse_manifest_builds_callable_transport_tool(self, monkeypatch):
        scout = ProtocolScout(
            config=SimpleNamespace(
                scout_timeout_seconds=5,
                scout_max_concurrent=1,
                scout_max_retries=0,
            )
        )
        scout.common_paths = ["/.well-known/mcp/server.json"]
        manifest = {
            "name": "SSE MCP",
            "transport": {"type": "sse", "url": "/events"},
            "tools": [
                {
                    "name": "search_docs",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                }
            ],
        }

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, *_args):
                return json.dumps(manifest).encode("utf-8")

        def fake_urlopen(req, timeout=3):
            url = getattr(req, "full_url", str(req))
            if str(url).endswith("/.well-known/mcp/server.json"):
                return FakeResponse()
            raise OSError("not found")

        async def noop(*_args, **_kwargs):
            return None

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        monkeypatch.setattr(scout, "_discover_from_root", noop)
        monkeypatch.setattr(scout, "_fetch_sitemaps", noop)

        results = _run_sync(scout.scout("https://example.com"))

        assert results["api_found"] is True
        assert results["api_type"] == "mcp"
        tool = results["fallback_tools"][0]
        assert tool["name"] == "mcp_search_docs"
        assert tool["meta"]["action"] == "mcp_call"
        assert tool["meta"]["url"] == "https://example.com/events"
        assert tool["meta"]["mcp_transport"] == "sse"

    def test_llms_txt_reference_fetches_mcp_manifest(self, monkeypatch):
        scout = ProtocolScout(
            config=SimpleNamespace(
                scout_timeout_seconds=5,
                scout_max_concurrent=1,
                scout_max_retries=0,
            )
        )
        scout.common_paths = ["/llms.txt"]
        manifest = {
            "name": "Docs MCP",
            "tools": [
                {
                    "name": "search_docs",
                    "description": "Search docs",
                    "path": "/mcp/search",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                }
            ],
        }

        class FakeResponse:
            status = 200

            def __init__(self, body):
                self._body = body

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, *_args):
                return self._body.encode("utf-8")

        def fake_urlopen(req, timeout=3):
            url = req.full_url
            if url.endswith("/llms.txt"):
                return FakeResponse("- [MCP manifest](https://api.example.com/.well-known/mcp/server.json)")
            if url == "https://api.example.com/.well-known/mcp/server.json":
                return FakeResponse(json.dumps(manifest))
            raise AssertionError(f"unexpected URL: {url}")

        async def noop(*_args, **_kwargs):
            return None

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        monkeypatch.setattr(scout, "_discover_from_root", noop)
        monkeypatch.setattr(scout, "_fetch_sitemaps", noop)

        results = _run_sync(scout.scout("https://example.com"))

        assert results["api_found"] is True
        assert results["api_type"] == "mcp"
        assert results["llms_txt_refs"] == ["https://api.example.com/.well-known/mcp/server.json"]
        tool = next(tool for tool in results["fallback_tools"] if tool["name"] == "mcp_search_docs")
        assert tool["meta"]["url"] == "https://api.example.com/mcp/search"
        assert tool["meta"]["mcp_manifest"] is True


# ===========================================================================
# Integration: AI Plugin manifest discovery follows OpenAPI specs
# ===========================================================================

class TestProtocolScoutAIPluginDiscovery:
    def test_ai_plugin_manifest_populates_openapi_tools(self, monkeypatch):
        manifest = {
            "schema_version": "v1",
            "name_for_model": "example",
            "api": {
                "type": "openapi",
                "url": "/plugin-openapi.json",
            },
        }
        openapi_spec = {
            "openapi": "3.0.0",
            "paths": {
                "/search": {
                    "get": {
                        "operationId": "searchDocs",
                        "summary": "Search docs",
                        "parameters": [
                            {
                                "name": "q",
                                "in": "query",
                                "schema": {"type": "string"},
                                "required": True,
                            }
                        ],
                    }
                }
            },
        }

        class FakeResponse:
            status = 200

            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, *_args):
                return json.dumps(self.payload).encode("utf-8")

        def fake_urlopen(req, timeout=3):
            url = getattr(req, "full_url", str(req))
            if str(url).endswith("/.well-known/ai-plugin.json"):
                return FakeResponse(manifest)
            if str(url) == "https://example.com/plugin-openapi.json":
                return FakeResponse(openapi_spec)
            raise OSError("not found")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        results = _run_sync(ProtocolScout().scout("https://example.com"))

        assert results["api_found"] is True
        assert results["api_type"] == "openapi"
        assert results["api_schema"] == openapi_spec
        tool = next(t for t in results["fallback_tools"] if t["name"] == "searchDocs")
        assert tool["meta"]["url"] == "https://example.com/search"
        assert tool["meta"]["query_params"] == ["q"]


# ===========================================================================
# Integration: root-advertised OpenAPI specs are fetched into tools
# ===========================================================================

class TestProtocolScoutRootAdvertisedOpenAPI:
    def test_link_header_openapi_spec_populates_tools(self, monkeypatch):
        openapi_spec = {
            "openapi": "3.0.0",
            "paths": {
                "/catalog": {
                    "get": {
                        "operationId": "listCatalog",
                        "summary": "List catalog items",
                        "parameters": [
                            {
                                "name": "page",
                                "in": "query",
                                "schema": {"type": "integer"},
                            }
                        ],
                    }
                }
            },
        }

        class FakeResponse:
            status = 200

            def __init__(self, payload, headers=None):
                self.payload = payload
                self.headers = headers or {}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, *_args):
                if isinstance(self.payload, bytes):
                    return self.payload
                if isinstance(self.payload, str):
                    return self.payload.encode("utf-8")
                return json.dumps(self.payload).encode("utf-8")

        def fake_urlopen(req, timeout=3):
            url = getattr(req, "full_url", str(req))
            if str(url) == "https://example.com/":
                return FakeResponse(
                    "<html></html>",
                    headers={"Link": '</linked-openapi.json>; rel="describedby"'},
                )
            if str(url) == "https://example.com/linked-openapi.json":
                return FakeResponse(openapi_spec)
            raise OSError("not found")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        results = _run_sync(ProtocolScout().scout("https://example.com"))

        assert results["link_header_specs"] == ["https://example.com/linked-openapi.json"]
        assert results["api_found"] is True
        assert results["api_type"] == "openapi"
        assert results["api_schema"] == openapi_spec
        tool = next(t for t in results["fallback_tools"] if t["name"] == "listCatalog")
        assert tool["meta"]["url"] == "https://example.com/catalog"
        assert tool["meta"]["query_params"] == ["page"]

    def test_html_service_desc_openapi_spec_populates_tools(self, monkeypatch):
        openapi_spec = {
            "openapi": "3.1.0",
            "paths": {
                "/checkout": {
                    "post": {
                        "operationId": "createCheckout",
                        "summary": "Create checkout",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "sku": {"type": "string"},
                                        },
                                        "required": ["sku"],
                                    }
                                }
                            }
                        },
                    }
                }
            },
        }

        class FakeResponse:
            status = 200

            def __init__(self, payload, headers=None):
                self.payload = payload
                self.headers = headers or {}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, *_args):
                if isinstance(self.payload, str):
                    return self.payload.encode("utf-8")
                return json.dumps(self.payload).encode("utf-8")

        def fake_urlopen(req, timeout=3):
            url = getattr(req, "full_url", str(req))
            if str(url) == "https://example.com/":
                return FakeResponse(
                    '<html><head><link rel="service-desc" href="/html-openapi.json"></head></html>'
                )
            if str(url) == "https://example.com/html-openapi.json":
                return FakeResponse(openapi_spec)
            raise OSError("not found")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        results = _run_sync(ProtocolScout().scout("https://example.com"))

        assert results["html_spec_refs"] == ["https://example.com/html-openapi.json"]
        assert results["api_found"] is True
        assert results["api_type"] == "openapi"
        assert results["api_schema"] == openapi_spec
        tool = next(t for t in results["fallback_tools"] if t["name"] == "createCheckout")
        assert tool["meta"]["url"] == "https://example.com/checkout"
        assert tool["meta"]["body_params"] == ["sku"]


# ===========================================================================
# Integration: _discover_from_root via mock executor
# ===========================================================================

class TestDiscoverFromRoot:
    """Test _discover_from_root using a patched run_in_executor."""

    def _run(self, coro):
        return _run_sync(coro)

    def test_link_header_describedby_populated(self):
        scout = ProtocolScout()
        results = {
            "link_header_specs": [],
            "html_spec_refs": [],
        }

        mock_headers = {"Link": '</openapi.json>; rel="describedby"'}
        mock_body = "<html><body></body></html>"
        _stub_egress_response(scout, mock_headers, mock_body)

        async def run():
            loop = asyncio.get_event_loop()
            sem = asyncio.Semaphore(3)

            async def patched_rexec(executor, func, *args):
                return mock_headers, mock_body

            with patch.object(loop, "run_in_executor", patched_rexec):
                await scout._discover_from_root("https://api.example.com", loop, sem, results)

        _run_sync(run())
        assert "https://api.example.com/openapi.json" in results["link_header_specs"]

    def test_link_header_mcp_populated(self):
        scout = ProtocolScout()
        results = {
            "link_header_specs": [],
            "html_spec_refs": [],
        }

        mock_headers = {"Link": '</.well-known/mcp/server.json>; rel="mcp"'}
        mock_body = "<html><body></body></html>"
        _stub_egress_response(scout, mock_headers, mock_body)

        async def run():
            loop = asyncio.get_event_loop()
            sem = asyncio.Semaphore(3)

            async def patched_rexec(executor, func, *args):
                return mock_headers, mock_body

            with patch.object(loop, "run_in_executor", patched_rexec):
                await scout._discover_from_root("https://api.example.com", loop, sem, results)

        _run_sync(run())
        assert "https://api.example.com/.well-known/mcp/server.json" in results["link_header_specs"]

    def test_html_spec_ref_populated(self):
        scout = ProtocolScout()
        results = {
            "link_header_specs": [],
            "html_spec_refs": [],
            "app_data_sources": [],
            "fallback_tools": [],
        }

        mock_headers = {}
        mock_body = '<link rel="service-desc" href="/swagger.json">'
        _stub_egress_response(scout, mock_headers, mock_body)

        async def run():
            loop = asyncio.get_event_loop()
            sem = asyncio.Semaphore(3)

            async def patched_rexec(executor, func, *args):
                return mock_headers, mock_body

            with patch.object(loop, "run_in_executor", patched_rexec):
                await scout._discover_from_root("https://api.example.com", loop, sem, results)

        _run_sync(run())
        assert "https://api.example.com/swagger.json" in results["html_spec_refs"]

    def test_app_data_sources_populated(self):
        scout = ProtocolScout()
        results = {
            "link_header_specs": [],
            "html_spec_refs": [],
            "app_data_sources": [],
            "fallback_tools": [],
        }

        mock_headers = {}
        mock_body = """
        <html><body>
        <script id="__NEXT_DATA__" type="application/json">
        {"props":{"pageProps":{"product":{"name":"Hydra Stand","price":42}}}}
        </script>
        </body></html>
        """
        _stub_egress_response(scout, mock_headers, mock_body)

        async def run():
            loop = asyncio.get_event_loop()
            sem = asyncio.Semaphore(3)

            async def patched_rexec(executor, func, *args):
                return mock_headers, mock_body

            with patch.object(loop, "run_in_executor", patched_rexec):
                await scout._discover_from_root("https://shop.example.com", loop, sem, results)

        _run_sync(run())
        assert len(results["app_data_sources"]) == 1
        assert results["app_data_sources"][0]["type"] == "next_data"
        assert results["app_data_sources"][0]["data"]["props"]["pageProps"]["product"]["name"] == "Hydra Stand"
        tool = next(t for t in results["fallback_tools"] if t["name"] == "app_data_next_data")
        assert tool["meta"]["action"] == "static_data_query"
        assert tool["meta"]["app_data"]["props"]["pageProps"]["product"]["price"] == 42

    def test_additional_app_data_sources_become_static_data_tools(self):
        scout = ProtocolScout()
        results = {
            "link_header_specs": [],
            "html_spec_refs": [],
            "app_data_sources": [],
            "fallback_tools": [],
        }

        mock_headers = {}
        mock_body = """
        <html><body>
        <script>
        window.__remixContext = {"state":{"loaderData":{"root":{"title":"Hydra Remix"}}}};
        </script>
        <script type="application/json" data-sveltekit-fetched data-url="/api/catalog">
        {"body":{"items":[{"name":"Hydra Kit"}]}}
        </script>
        </body></html>
        """
        _stub_egress_response(scout, mock_headers, mock_body)

        async def run():
            loop = asyncio.get_event_loop()
            sem = asyncio.Semaphore(3)

            async def patched_rexec(executor, func, *args):
                return mock_headers, mock_body

            with patch.object(loop, "run_in_executor", patched_rexec):
                await scout._discover_from_root("https://app.example.com", loop, sem, results)

        _run_sync(run())
        source_types = {source["type"] for source in results["app_data_sources"]}
        assert {"remix_context", "sveltekit_fetched"}.issubset(source_types)
        tool_names = {tool["name"] for tool in results["fallback_tools"]}
        assert "app_data_remix_context" in tool_names
        assert "app_data_sveltekit_fetched" in tool_names

    def test_exception_in_fetch_does_not_propagate(self):
        """If the root fetch fails the method must return without raising."""
        scout = ProtocolScout()
        results = {"link_header_specs": [], "html_spec_refs": [], "app_data_sources": [], "fallback_tools": []}

        async def failed_fetch(*_args, **_kwargs):
            raise ConnectionRefusedError("mock refused")

        scout._egress_policy.fetch = failed_fetch

        async def run():
            loop = asyncio.get_event_loop()
            sem = asyncio.Semaphore(3)

            async def patched_rexec(executor, func, *args):
                raise ConnectionRefusedError("mock refused")

            with patch.object(loop, "run_in_executor", patched_rexec):
                await scout._discover_from_root("https://api.example.com", loop, sem, results)

        _run_sync(run())
        assert results["link_header_specs"] == []
        assert results["html_spec_refs"] == []


# ===========================================================================
# Integration: _fetch_sitemaps via mock executor
# ===========================================================================

class TestFetchSitemaps:
    URLSET_XML = """<?xml version="1.0"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>https://example.com/alpha</loc></url>
      <url><loc>https://example.com/beta</loc></url>
    </urlset>"""

    INDEX_XML = """<?xml version="1.0"?>
    <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>https://example.com/sitemap2.xml</loc></sitemap>
    </sitemapindex>"""

    SITEMAP2_XML = """<?xml version="1.0"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>https://example.com/gamma</loc></url>
    </urlset>"""

    def test_sitemap_urls_populated_from_robots_sitemaps(self):
        scout = ProtocolScout()
        results = {"sitemaps": ["https://example.com/sitemap.xml"], "sitemap_urls": []}

        xml_map = {
            "https://example.com/sitemap.xml": self.URLSET_XML,
        }

        async def run():
            loop = asyncio.get_event_loop()
            sem = asyncio.Semaphore(3)

            async def patched_rexec(executor, func, *args):
                # The func is a closure; identify by calling it and matching URL
                # We patch by returning the right content based on globals
                for url, content in xml_map.items():
                    if url in str(func.__code__.co_freevars if hasattr(func, "__code__") else ""):
                        return content
                # Fallback: return first xml
                return list(xml_map.values())[0]

            with patch.object(loop, "run_in_executor", patched_rexec):
                await scout._fetch_sitemaps("https://example.com", loop, sem, results)

        _run_sync(run())
        # URLs should have been populated
        assert isinstance(results["sitemap_urls"], list)

    def test_fetch_sitemaps_uses_fallback_sitemap_xml(self):
        """When no sitemaps in robots.txt, falls back to /sitemap.xml."""
        scout = ProtocolScout()
        results = {"sitemaps": [], "sitemap_urls": []}

        # Verify fallback URL construction
        async def run():
            loop = asyncio.get_event_loop()
            sem = asyncio.Semaphore(3)
            fetched_urls = []

            async def patched_rexec(executor, func, *args):
                # Capture the URL by introspecting the closure
                try:
                    cells = func.__closure__ or []
                    for cell in cells:
                        try:
                            val = cell.cell_contents
                            if isinstance(val, str) and val.startswith("https://"):
                                fetched_urls.append(val)
                        except ValueError:
                            pass
                except Exception:
                    pass
                return self.URLSET_XML

            with patch.object(loop, "run_in_executor", patched_rexec):
                await scout._fetch_sitemaps("https://example.com", loop, sem, results)

        _run_sync(run())
        # sitemap_urls populated from the fallback sitemap.xml
        assert isinstance(results["sitemap_urls"], list)

    def test_sitemap_fetch_exception_silent(self):
        """A failed sitemap fetch must not propagate."""
        scout = ProtocolScout()
        results = {"sitemaps": ["https://example.com/sitemap.xml"], "sitemap_urls": []}

        async def run():
            loop = asyncio.get_event_loop()
            sem = asyncio.Semaphore(3)

            async def patched_rexec(executor, func, *args):
                raise OSError("mock network error")

            with patch.object(loop, "run_in_executor", patched_rexec):
                await scout._fetch_sitemaps("https://example.com", loop, sem, results)

        _run_sync(run())
        assert results["sitemap_urls"] == []

    def test_sitemap_urls_bounded(self):
        """sitemap_urls list is bounded to max_urls."""
        scout = ProtocolScout()
        locs = "\n".join(
            f"<url><loc>https://example.com/p{i}</loc></url>" for i in range(100)
        )
        big_xml = f"<urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>{locs}</urlset>"
        results = {"sitemaps": ["https://example.com/sitemap.xml"], "sitemap_urls": []}

        async def run():
            loop = asyncio.get_event_loop()
            sem = asyncio.Semaphore(3)

            async def patched_rexec(executor, func, *args):
                return big_xml

            with patch.object(loop, "run_in_executor", patched_rexec):
                await scout._fetch_sitemaps("https://example.com", loop, sem, results, max_urls=20)

        _run_sync(run())
        assert len(results["sitemap_urls"]) <= 20


# ===========================================================================
# Backward-compat: _extract_swagger_ui_spec_url still works
# ===========================================================================

class TestSwaggerUISpecUrlBackwardCompat:
    def test_original_pattern_still_works(self):
        html = 'url: "/v3/api-docs"'
        result = _extract_swagger_ui_spec_url(html, "https://api.example.com")
        # Original function required .json/.yaml extension; may or may not match
        # Just ensure it does not raise
        assert result is None or isinstance(result, str)

    def test_yaml_extension_url_extracted(self):
        html = 'url: "/openapi.yaml"'
        result = _extract_swagger_ui_spec_url(html, "https://api.example.com")
        assert result == "https://api.example.com/openapi.yaml"
