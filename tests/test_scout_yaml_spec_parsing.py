"""API-02: a YAML OpenAPI spec must never fail without saying why.

`_load_openapi_schema_document` used to do a bare ``import yaml`` inside a
blanket ``except Exception: return None``.  On a clean install (PyYAML was
NOT in the built distribution's Requires-Dist) that made EVERY YAML OpenAPI
spec on the web silently invisible: the scout reported ``parse_failed``,
indistinguishable from a genuinely malformed document, and nothing anywhere
named the missing parser.

Two guarantees are pinned here:

1. PyYAML is a base runtime dependency (pyproject ``[project] dependencies``
   and the compatibility ``requirements.txt``), so a stranger who clones the
   repo can read YAML specs with no human intervention.
2. Even so, a YAML document that cannot be parsed because the parser is
   absent reports the NAMED reason ``yaml_parser_unavailable`` -- never the
   generic ``parse_failed``, never silence.
"""

import asyncio
import builtins
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import hydra_aci.heads.head1_scout as head1_scout
from hydra_aci.heads.head1_scout import (
    ProtocolScout,
    _parse_openapi_schema_document,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]

# A minimal but real-shaped OpenAPI 3 YAML document (the same shape
# petstore3.swagger.io serves at /api/v3/openapi.yaml).
_YAML_SPEC = """
openapi: 3.0.4
info:
  title: Swagger Petstore - OpenAPI 3.0
  version: 1.0.27
servers:
  - url: /api/v3
paths:
  /pet/findByStatus:
    get:
      summary: Finds Pets by status.
      operationId: findPetsByStatus
      responses:
        '200':
          description: successful operation
"""


def _run_sync(coro):
    loop = getattr(_run_sync, "_loop", None)
    if loop is None or loop.is_closed():
        loop = asyncio.new_event_loop()
        setattr(_run_sync, "_loop", loop)
    asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


def _mask_pyyaml(monkeypatch):
    """Make ``import yaml`` raise ImportError, exactly as on a clean install."""
    monkeypatch.delitem(sys.modules, "yaml", raising=False)
    real_import = builtins.__import__

    def blocked(name, *args, **kwargs):
        if name == "yaml" or name.startswith("yaml."):
            raise ImportError("No module named 'yaml'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)


class TestPyYamlIsARuntimeDependency:
    def test_pyproject_lists_pyyaml_in_base_dependencies(self):
        data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        deps = data["project"]["dependencies"]
        assert any(
            dep.lower().replace("-", "").startswith("pyyaml") for dep in deps
        ), f"PyYAML missing from base dependencies: {deps}"

    def test_requirements_txt_lists_pyyaml(self):
        text = (_REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
        assert "pyyaml" in text

    def test_yaml_is_classified_as_a_dependency(self):
        from hydra_aci.runtime.dependency_mode import DependencyClass, assert_classified

        assert assert_classified("pyyaml") is DependencyClass.CORE_LOCAL


class TestYamlParseFailureIsNamed:
    def test_parse_returns_no_reason_on_success(self):
        schema, reason = _parse_openapi_schema_document(_YAML_SPEC)
        assert reason == ""
        assert isinstance(schema, dict)
        assert schema["openapi"].startswith("3.")

    def test_json_still_parses_without_yaml(self, monkeypatch):
        _mask_pyyaml(monkeypatch)
        schema, reason = _parse_openapi_schema_document('{"openapi": "3.0.0"}')
        assert reason == ""
        assert schema == {"openapi": "3.0.0"}

    def test_missing_parser_is_named_not_parse_failed(self, monkeypatch):
        _mask_pyyaml(monkeypatch)
        schema, reason = _parse_openapi_schema_document(_YAML_SPEC)
        assert schema is None
        assert reason == "yaml_parser_unavailable"

    def test_malformed_yaml_still_reports_parse_failed(self):
        schema, reason = _parse_openapi_schema_document("openapi: [3.0.0\n  bad: : :")
        assert schema is None
        assert reason == "parse_failed"

    def test_empty_document_is_named(self):
        assert _parse_openapi_schema_document("") == (None, "empty_document")

    def test_non_mapping_document_is_named(self):
        schema, reason = _parse_openapi_schema_document("- a\n- b\n")
        assert schema is None
        assert reason == "not_a_mapping"

    def test_every_scout_call_site_uses_the_reasoned_form(self):
        """No caller may fall back to a schema-only parse that loses the reason.

        The old ``_load_openapi_schema_document`` wrapper is deleted rather
        than kept as a convenience: a second, reason-less entry point is how
        the silent failure comes back.
        """
        source = (
            _REPO_ROOT / "hydra_aci" / "heads" / "head1_scout.py"
        ).read_text(encoding="utf-8")
        assert "_load_openapi_schema_document" not in source
        assert source.count("_parse_openapi_schema_document(") >= 7


class TestScoutSurfacesTheReason:
    """The named reason must reach the caller-visible discovery_reports."""

    def _scout_a_yaml_path(self, monkeypatch):
        scout = ProtocolScout(
            config=SimpleNamespace(
                scout_timeout_seconds=5,
                scout_max_concurrent=1,
                scout_max_retries=0,
            )
        )
        scout.common_paths = ["/openapi.yaml"]

        async def fake_fetch(url, *_args, **_kwargs):
            assert url.endswith("/openapi.yaml")
            return _YAML_SPEC

        async def noop(*_args, **_kwargs):
            return None

        monkeypatch.setattr(scout, "_fetch_text", fake_fetch)
        monkeypatch.setattr(scout, "_discover_from_root", noop)
        monkeypatch.setattr(scout, "_fetch_root_advertised_specs", noop)
        monkeypatch.setattr(scout, "_fetch_sitemaps", noop)
        return _run_sync(scout.scout("https://example.com"))

    def test_yaml_spec_is_found_when_the_parser_is_installed(self, monkeypatch):
        results = self._scout_a_yaml_path(monkeypatch)
        assert results["api_found"] is True
        assert results["api_type"] == "openapi"

    def test_missing_parser_surfaces_a_named_report(self, monkeypatch):
        _mask_pyyaml(monkeypatch)
        results = self._scout_a_yaml_path(monkeypatch)

        assert results["api_found"] is False
        reasons = [r.get("reason") for r in results["discovery_reports"]]
        assert "yaml_parser_unavailable" in reasons, reasons
        assert "parse_failed" not in reasons, reasons

    def test_missing_parser_is_logged(self, monkeypatch, caplog):
        _mask_pyyaml(monkeypatch)
        head1_scout._YAML_UNAVAILABLE_WARNED.clear()
        with caplog.at_level("WARNING", logger="hydra_aci.heads.head1"):
            _parse_openapi_schema_document(_YAML_SPEC)
        assert any("pyyaml" in rec.getMessage().lower() for rec in caplog.records)
