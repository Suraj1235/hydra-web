"""Lazy optional-upstream worker contracts."""
from __future__ import annotations

import pytest

from hydra_aci.runtime import upstreams
from hydra_aci.runtime.dependency_mode import DependencyMode


def _activate(monkeypatch, name, modules):
    monkeypatch.setattr(
        upstreams,
        "load_lock_entry",
        lambda requested: {"name": requested, "adapter_state": "active"},
    )
    monkeypatch.setattr(upstreams, "_package_importable", lambda requested: requested == name)
    monkeypatch.setattr(upstreams, "_import_module", lambda requested: modules[requested])


def test_absent_or_off_upstream_returns_none_never_raises():
    # Docling is active in the lock but absent from the test environment;
    # builtin mode must return None without importing or raising.
    worker = upstreams.worker_for("docling", DependencyMode.BUILTIN)
    assert worker is None


def test_builtin_mode_never_returns_optional_accelerator_worker_even_if_installed(monkeypatch):
    # Simulate docling/onnxruntime/paddleocr all being importable.
    monkeypatch.setattr(upstreams, "_package_importable", lambda name: True)

    for name in ("docling", "onnxruntime", "paddleocr"):
        assert upstreams.worker_for(name, DependencyMode.BUILTIN) is None

    assert upstreams.worker_for("docling", DependencyMode.AUGMENTED) is not None
    assert upstreams.worker_for("paddleocr", DependencyMode.AUGMENTED) is not None
    # No worker landed for ONNX in this slice, so changing mode/importability
    # alone cannot activate it ahead of its reviewed implementation.
    assert upstreams.worker_for("onnxruntime", DependencyMode.AUGMENTED) is None


def test_not_activated_worker_health_probe_false_and_execute_never_called():
    worker = upstreams._NotActivatedWorker("docling")
    assert worker.adapter_state == "not_activated"
    assert worker.health_probe() is False
    with pytest.raises(AssertionError):
        worker.execute()


def test_load_lock_entry_reports_only_landed_workers_active():
    for name in ("docling", "paddleocr", "trafilatura", "scrapling", "crawl4ai"):
        entry = upstreams.load_lock_entry(name)
        assert entry["adapter_state"] == "active"
    assert upstreams.load_lock_entry("onnxruntime")["adapter_state"] == "not_activated"


def test_load_lock_entry_missing_name_raises_key_error():
    with pytest.raises(KeyError):
        upstreams.load_lock_entry("does-not-exist-upstream")


def test_worker_for_missing_lock_entry_returns_none_not_raise():
    assert upstreams.worker_for("does-not-exist-upstream", DependencyMode.BUILTIN) is None


def test_trafilatura_worker_wraps_only_local_extraction(monkeypatch):
    calls = []

    class _Trafilatura:
        @staticmethod
        def extract(html, **kwargs):
            calls.append((html, kwargs))
            return "# Clean article"

    _activate(monkeypatch, "trafilatura", {"trafilatura": _Trafilatura})

    worker = upstreams.worker_for("trafilatura", DependencyMode.AUGMENTED)
    assert worker is not None
    result = worker.execute("<article>raw</article>", "https://example.com/post")

    assert result["markdown"] == "# Clean article"
    assert calls[0][1]["output_format"] == "markdown"
    assert calls[0][1]["url"] == "https://example.com/post"


def test_scrapling_worker_parses_supplied_html_without_fetcher(monkeypatch):
    calls = []

    class _Selector:
        def __init__(self, html, url=""):
            calls.append((html, url))

        def get_all_text(self, **kwargs):
            calls.append(kwargs)
            return "Clean Scrapling text"

    class _ParserModule:
        Selector = _Selector

    _activate(monkeypatch, "scrapling", {"scrapling.parser": _ParserModule})

    worker = upstreams.worker_for("scrapling", DependencyMode.AUGMENTED)
    assert worker is not None
    result = worker.execute("<main>raw</main>", "https://example.com")

    assert result["markdown"] == "Clean Scrapling text"
    assert calls[0] == ("<main>raw</main>", "https://example.com")


def test_crawl4ai_worker_uses_markdown_algorithm_without_browser(monkeypatch):
    calls = []

    class _MarkdownResult:
        raw_markdown = "# Crawl4AI markdown"

    class _Generator:
        def __init__(self, **kwargs):
            calls.append(("init", kwargs))

        def generate_markdown(self, html, base_url=""):
            calls.append((html, base_url))
            return _MarkdownResult()

    class _MarkdownModule:
        DefaultMarkdownGenerator = _Generator

    _activate(
        monkeypatch,
        "crawl4ai",
        {"crawl4ai.markdown_generation_strategy": _MarkdownModule},
    )

    worker = upstreams.worker_for("crawl4ai", DependencyMode.AUGMENTED)
    assert worker is not None
    result = worker.execute("<main>raw</main>", "https://example.com")

    assert result["markdown"] == "# Crawl4AI markdown"
    assert not any("AsyncWebCrawler" in repr(call) for call in calls)


def test_docling_worker_converts_bounded_in_memory_stream(monkeypatch):
    calls = []

    class _Document:
        pages = {1: object(), 2: object()}

        def export_to_markdown(self):
            return "# Converted document"

    class _Converter:
        def convert(self, stream, **kwargs):
            calls.append((stream, kwargs))
            return type("Result", (), {"document": _Document()})()

    class _DocumentConverterModule:
        DocumentConverter = _Converter

    class _DocumentStream:
        def __init__(self, name, stream):
            self.name = name
            self.stream = stream

    class _BaseModelsModule:
        DocumentStream = _DocumentStream

    _activate(
        monkeypatch,
        "docling",
        {
            "docling.document_converter": _DocumentConverterModule,
            "docling.datamodel.base_models": _BaseModelsModule,
        },
    )

    worker = upstreams.worker_for("docling", DependencyMode.AUGMENTED)
    assert worker is not None
    result = worker.execute(b"%PDF-fake", "application/pdf")

    assert result["markdown"] == "# Converted document"
    assert result["page_count"] == 2
    assert calls[0][1]["max_file_size"] == upstreams.MAX_DOCUMENT_BYTES
    assert calls[0][1]["max_num_pages"] == upstreams.MAX_DOCUMENT_PAGES


def test_paddleocr_worker_supports_predict_result_contract(monkeypatch):
    calls = []

    class _OCRResult:
        json = {"res": {"rec_texts": ["First line", "Second line"]}}

    class _Model:
        def predict(self, input):
            calls.append(input)
            return [_OCRResult()]

    class _PaddleModule:
        @staticmethod
        def PaddleOCR(**kwargs):
            calls.append(kwargs)
            return _Model()

    _activate(monkeypatch, "paddleocr", {"paddleocr": _PaddleModule})

    worker = upstreams.worker_for("paddleocr", DependencyMode.AUGMENTED)
    assert worker is not None
    result = worker.execute(b"%PDF-scanned", "application/pdf")

    assert result["text"] == "First line\nSecond line"
    assert result["low_text_density"] is False


def test_execute_bounded_reports_timeout_without_waiting_for_worker():
    import time

    class _SlowWorker:
        def execute(self):
            time.sleep(0.5)

    started = time.monotonic()
    with pytest.raises(upstreams.UpstreamTimeoutError):
        upstreams.execute_bounded(_SlowWorker(), timeout_seconds=0.01)
    assert time.monotonic() - started < 0.2
