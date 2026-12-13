"""Lazy, bounded workers for optional local extraction upstreams.

The lock file decides whether an adapter is active. Dependency mode decides
whether an active optional accelerator may run. Missing, unhealthy, or
disabled packages return ``None`` and callers retain their built-in route.

Workers receive HTML or document bytes Hydra already acquired. Hydra does not
give them destination URLs or invoke their fetching/browser APIs, so the data
plane and H5 retain ownership. Model-backed packages may still require their
own locally provisioned assets. Every heavyweight import occurs inside
``health_probe``/``execute`` only.
"""

from __future__ import annotations

import importlib
import importlib.util
import io
import json
import os
import queue
import tempfile
import threading
from pathlib import Path
from typing import Any, Optional, Protocol, runtime_checkable

from .dependency_mode import DEPENDENCY_CLASSIFICATION, DependencyClass, DependencyMode

_LOCK_PATH = Path(__file__).resolve().parent.parent / "assets" / "upstreams.lock.json"
_ACTIVATABLE_STATES = frozenset({"shadow", "active"})

MAX_HTML_CHARS = 2_000_000
MAX_CONTENT_OUTPUT_CHARS = 2_000_000
MAX_DOCUMENT_BYTES = 25_000_000
MAX_DOCUMENT_PAGES = 100
MAX_OCR_OUTPUT_CHARS = 2_000_000


class UpstreamInputLimitError(ValueError):
    """An optional worker refused input outside Hydra's fixed budget."""


class UpstreamTimeoutError(TimeoutError):
    """An optional worker exceeded its caller-owned wall-clock budget."""


@runtime_checkable
class UpstreamWorker(Protocol):
    adapter_state: str

    def health_probe(self) -> bool:
        ...

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        ...


def load_lock_entry(name: str) -> dict:
    """Return one reviewed lock entry, raising on a missing entry/file."""

    with _LOCK_PATH.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    for entry in data.get("upstreams", []):
        if entry.get("name") == name:
            return entry
    raise KeyError(f"no upstreams.lock.json entry named {name!r}")


class _NotActivatedWorker:
    """Compatibility stand-in retained for rollback-contract tests."""

    adapter_state = "not_activated"

    def __init__(self, name: str) -> None:
        self._name = name

    def health_probe(self) -> bool:
        return False

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError(
            f"upstream adapter {self._name!r} is adapter_state='not_activated' "
            "and must never execute; use the existing eligible Hydra route"
        )


def _package_importable(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, ModuleNotFoundError):
        return False


def _import_module(name: str) -> Any:
    """Single lazy-import seam used by fake-module contract tests."""

    return importlib.import_module(name)


def _bounded_string(value: Any, limit: int) -> tuple[str, bool]:
    text = str(value or "")
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _bounded_html(html: str) -> str:
    value = str(html or "")
    if len(value) > MAX_HTML_CHARS:
        raise UpstreamInputLimitError(
            f"HTML input exceeds the {MAX_HTML_CHARS}-character adapter budget"
        )
    return value


def _bounded_document(content: bytes) -> bytes:
    value = bytes(content)
    if len(value) > MAX_DOCUMENT_BYTES:
        raise UpstreamInputLimitError(
            f"document exceeds the {MAX_DOCUMENT_BYTES}-byte adapter budget"
        )
    return value


class _LocalWorker:
    adapter_state = "active"
    package_name = ""

    def health_probe(self) -> bool:
        return _package_importable(self.package_name)

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError


class _TrafilaturaWorker(_LocalWorker):
    package_name = "trafilatura"

    def execute(self, html: str, base_url: str) -> dict[str, Any]:
        module = _import_module("trafilatura")
        markdown = module.extract(
            _bounded_html(html),
            url=str(base_url),
            output_format="markdown",
            include_comments=False,
            include_links=True,
            fast=True,
        )
        bounded, truncated = _bounded_string(markdown, MAX_CONTENT_OUTPUT_CHARS)
        return {"markdown": bounded, "truncated": truncated}


class _ScraplingWorker(_LocalWorker):
    package_name = "scrapling"

    def execute(self, html: str, base_url: str) -> dict[str, Any]:
        parser_module = _import_module("scrapling.parser")
        selector = parser_module.Selector(_bounded_html(html), url=str(base_url))
        text = selector.get_all_text(
            separator="\n", strip=True, ignore_tags=("script", "style", "noscript")
        )
        bounded, truncated = _bounded_string(text, MAX_CONTENT_OUTPUT_CHARS)
        return {"markdown": bounded, "truncated": truncated}


class _Crawl4AIWorker(_LocalWorker):
    package_name = "crawl4ai"

    def execute(self, html: str, base_url: str) -> dict[str, Any]:
        markdown_module = _import_module("crawl4ai.markdown_generation_strategy")
        try:
            generator = markdown_module.DefaultMarkdownGenerator(content_source="raw_html")
        except TypeError:
            # Crawl4AI versions before content_source support still expose the
            # same pure markdown generator. Never fall over to its crawler.
            generator = markdown_module.DefaultMarkdownGenerator()
        generated = generator.generate_markdown(
            _bounded_html(html), base_url=str(base_url)
        )
        markdown = getattr(generated, "raw_markdown", generated)
        if isinstance(markdown, dict):
            markdown = markdown.get("raw_markdown") or markdown.get("markdown") or ""
        bounded, truncated = _bounded_string(markdown, MAX_CONTENT_OUTPUT_CHARS)
        return {"markdown": bounded, "truncated": truncated}


def _document_name(content_type: str) -> str:
    normalized = str(content_type or "").lower()
    if "wordprocessingml" in normalized:
        return "document.docx"
    if "spreadsheetml" in normalized:
        return "document.xlsx"
    return "document.pdf"


class _DoclingWorker(_LocalWorker):
    package_name = "docling"

    def execute(self, content: bytes, content_type: str) -> dict[str, Any]:
        converter_module = _import_module("docling.document_converter")
        base_models = _import_module("docling.datamodel.base_models")
        payload = _bounded_document(content)
        source = base_models.DocumentStream(
            name=_document_name(content_type), stream=io.BytesIO(payload)
        )
        result = converter_module.DocumentConverter().convert(
            source,
            max_num_pages=MAX_DOCUMENT_PAGES,
            max_file_size=MAX_DOCUMENT_BYTES,
        )
        document = getattr(result, "document", None)
        if document is None:
            raise RuntimeError("docling returned no document")
        markdown, truncated = _bounded_string(
            document.export_to_markdown(), MAX_CONTENT_OUTPUT_CHARS
        )
        pages = getattr(document, "pages", None)
        try:
            page_count = len(pages) if pages is not None else None
        except TypeError:
            page_count = None
        density_divisor = max(1, int(page_count or 1))
        return {
            "text": markdown,
            "markdown": markdown,
            "page_count": page_count,
            "low_text_density": (len(markdown) / density_divisor) < 40,
            "truncated": truncated,
        }


def _collect_ocr_text(value: Any, output: list[str]) -> None:
    if value is None:
        return
    if isinstance(value, dict):
        for key in ("rec_texts", "texts"):
            texts = value.get(key)
            if isinstance(texts, (list, tuple)):
                output.extend(str(item) for item in texts if str(item).strip())
        for key in ("rec_text", "text"):
            text = value.get(key)
            if isinstance(text, str) and text.strip():
                output.append(text)
        for key in ("res", "ocr_res", "overall_ocr_res", "result"):
            if key in value:
                _collect_ocr_text(value[key], output)
        return
    json_value = getattr(value, "json", None)
    if json_value is not None:
        if callable(json_value):
            json_value = json_value()
        _collect_ocr_text(json_value, output)
        return
    if isinstance(value, (list, tuple)):
        if (
            len(value) >= 2
            and isinstance(value[1], (list, tuple))
            and value[1]
            and isinstance(value[1][0], str)
        ):
            output.append(value[1][0])
            return
        for item in value:
            _collect_ocr_text(item, output)


def _new_paddle_model(module: Any) -> Any:
    try:
        return module.PaddleOCR(
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
        )
    except TypeError:
        try:
            return module.PaddleOCR(use_angle_cls=False, show_log=False)
        except TypeError:
            return module.PaddleOCR()


class _PaddleOCRWorker(_LocalWorker):
    package_name = "paddleocr"

    def execute(self, content: bytes, content_type: str) -> dict[str, Any]:
        module = _import_module("paddleocr")
        payload = _bounded_document(content)
        suffix = Path(_document_name(content_type)).suffix
        path = ""
        try:
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as handle:
                handle.write(payload)
                path = handle.name
            model = _new_paddle_model(module)
            predict = getattr(model, "predict", None)
            if callable(predict):
                raw = predict(input=path)
            else:
                ocr = getattr(model, "ocr", None)
                if not callable(ocr):
                    raise RuntimeError("PaddleOCR exposes neither predict nor ocr")
                raw = ocr(path, cls=False)
        finally:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass

        lines: list[str] = []
        _collect_ocr_text(raw, lines)
        text, truncated = _bounded_string("\n".join(lines), MAX_OCR_OUTPUT_CHARS)
        return {
            "text": text,
            "markdown": text,
            "page_count": None,
            "low_text_density": not bool(text.strip()),
            "truncated": truncated,
        }


_WORKER_FACTORIES = {
    "trafilatura": _TrafilaturaWorker,
    "scrapling": _ScraplingWorker,
    "crawl4ai": _Crawl4AIWorker,
    "docling": _DoclingWorker,
    "paddleocr": _PaddleOCRWorker,
}


def execute_bounded(
    worker: UpstreamWorker,
    *args: Any,
    timeout_seconds: float,
    **kwargs: Any,
) -> Any:
    """Run a synchronous optional adapter behind a daemon-thread wall bound."""

    timeout = max(0.001, float(timeout_seconds))
    result_queue: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

    def _run() -> None:
        try:
            result_queue.put((True, worker.execute(*args, **kwargs)))
        except Exception as exc:  # noqa: BLE001 - mapped to a typed fallback by callers
            result_queue.put((False, exc))

    thread = threading.Thread(target=_run, name="hydra-upstream-worker", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise UpstreamTimeoutError(
            f"upstream worker exceeded its {timeout_seconds}-second budget"
        )
    ok, payload = result_queue.get_nowait()
    if ok:
        return payload
    raise payload


def worker_for(name: str, mode: DependencyMode) -> Optional[UpstreamWorker]:
    """Return an eligible real worker, or ``None`` without raising."""

    try:
        entry = load_lock_entry(name)
    except (KeyError, OSError, ValueError):
        return None
    if entry.get("adapter_state") not in _ACTIVATABLE_STATES:
        return None
    classification = DEPENDENCY_CLASSIFICATION.get(name)
    if mode is DependencyMode.BUILTIN and classification is DependencyClass.OPTIONAL_ACCELERATOR:
        return None
    if not _package_importable(name):
        return None
    factory = _WORKER_FACTORIES.get(name)
    return factory() if factory is not None else None
