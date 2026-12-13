"""Built-in and lazy optional content-extraction adapter contracts."""
from __future__ import annotations

import sys

from hydra_aci.data import content_backends
from hydra_aci.data.fetch_ladder import _HTMLToMarkdown
from hydra_aci.runtime.dependency_mode import DependencyMode

_FIXTURE_HTML = """
<html>
<head>
<title>Example Page</title>
<meta name="description" content="An example page for testing.">
</head>
<body>
<h1>Welcome</h1>
<p>This is a <a href="/about">link</a> to somewhere.</p>
<ul><li>First item</li><li>Second item</li></ul>
</body>
</html>
"""
_BASE_URL = "https://example.com/page"


def test_builtin_backend_matches_existing_html_to_markdown_output_byte_for_byte():
    reference = _HTMLToMarkdown(base_url=_BASE_URL)
    reference.feed(_FIXTURE_HTML)
    reference.close()

    result = content_backends.extract_content(_FIXTURE_HTML, _BASE_URL, backend="builtin")

    assert result.markdown == reference.markdown
    assert result.links == reference.links
    assert result.title == reference.title.strip()
    assert result.description == reference.description


def test_unavailable_backend_health_probe_is_false_and_never_imports_the_package():
    for name in ("trafilatura", "scrapling", "crawl4ai"):
        sys.modules.pop(name, None)
        # These are not installed in the base test environment.
        assert content_backends.health_probe(name) is False
        assert name not in sys.modules


def test_health_probe_builtin_always_true():
    assert content_backends.health_probe("builtin") is True


def test_health_probe_unknown_backend_is_false():
    assert content_backends.health_probe("not-a-real-backend") is False


def test_content_backend_never_fetches_a_url_itself():
    import inspect

    source = inspect.getsource(content_backends)
    for banned in ("httpx", "urllib.request", "requests."):
        assert banned not in source


def test_shadow_compare_returns_one_entry_per_backend_without_network():
    comparison = content_backends.shadow_compare(_FIXTURE_HTML, _BASE_URL)
    assert set(comparison.keys()) == {"builtin", "trafilatura", "scrapling", "crawl4ai"}
    for entry in comparison.values():
        assert "markdown" in entry


def test_unknown_backend_name_raises_value_error():
    import pytest

    with pytest.raises(ValueError):
        content_backends.extract_content(_FIXTURE_HTML, _BASE_URL, backend="not-a-real-backend")


def test_named_optional_backend_executes_worker_and_reports_actual_backend(monkeypatch):
    class _Worker:
        adapter_state = "active"

        def health_probe(self):
            return True

        def execute(self, html, base_url):
            assert html == _FIXTURE_HTML
            assert base_url == _BASE_URL
            return {"markdown": "# Extracted by Trafilatura", "truncated": False}

    monkeypatch.setattr(
        content_backends.upstreams,
        "worker_for",
        lambda name, mode: _Worker()
        if name == "trafilatura" and mode is DependencyMode.AUGMENTED
        else None,
    )
    monkeypatch.setattr(
        content_backends.upstreams,
        "execute_bounded",
        lambda worker, *args, **kwargs: worker.execute(*args),
    )

    result = content_backends.extract_content(
        _FIXTURE_HTML,
        _BASE_URL,
        backend="trafilatura",
        mode=DependencyMode.AUGMENTED,
    )

    assert result.markdown == "# Extracted by Trafilatura"
    assert result.backend == "trafilatura"
    assert result.requested_backend == "trafilatura"
    assert result.adapter_state == "used"
    assert result.fallback_reason is None


def test_unavailable_optional_backend_falls_back_honestly(monkeypatch):
    monkeypatch.setattr(content_backends.upstreams, "worker_for", lambda name, mode: None)

    result = content_backends.extract_content(
        _FIXTURE_HTML,
        _BASE_URL,
        backend="crawl4ai",
        mode=DependencyMode.AUGMENTED,
    )

    assert result.backend == "builtin"
    assert result.requested_backend == "crawl4ai"
    assert result.adapter_state == "fallback"
    assert result.fallback_reason == "upstream_unavailable"
    assert "Welcome" in result.markdown


def test_optional_backend_stays_disabled_in_default_builtin_mode(monkeypatch):
    requested_modes = []

    def _worker_for(name, mode):
        requested_modes.append((name, mode))
        return None

    monkeypatch.setattr(content_backends.upstreams, "worker_for", _worker_for)

    result = content_backends.extract_content(
        _FIXTURE_HTML,
        _BASE_URL,
        backend="trafilatura",
    )

    assert requested_modes == [("trafilatura", DependencyMode.BUILTIN)]
    assert result.backend == "builtin"
    assert result.fallback_reason == "upstream_unavailable"


def test_failing_optional_backend_falls_back_without_leaking_exception_text(monkeypatch):
    class _Worker:
        adapter_state = "active"

        def health_probe(self):
            return True

    monkeypatch.setattr(content_backends.upstreams, "worker_for", lambda name, mode: _Worker())

    def _fail(*args, **kwargs):
        raise RuntimeError("secret-shaped upstream detail")

    monkeypatch.setattr(content_backends.upstreams, "execute_bounded", _fail)

    result = content_backends.extract_content(
        _FIXTURE_HTML,
        _BASE_URL,
        backend="scrapling",
        mode=DependencyMode.AUGMENTED,
    )

    assert result.backend == "builtin"
    assert result.fallback_reason == "upstream_failed:RuntimeError"
    assert "secret-shaped" not in result.fallback_reason
