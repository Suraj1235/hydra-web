"""Bounded local HTML extraction adapters.

Hydra owns acquisition and egress. These adapters receive already-fetched
HTML and may only run local extraction algorithms. The built-in parser is
always available; explicitly requested optional engines run lazily in
augmented mode and fall back with typed, non-secret status metadata.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..runtime import upstreams
from ..runtime.dependency_mode import DependencyMode
from .fetch_ladder import _HTMLToMarkdown

_OPTIONAL_BACKENDS = ("trafilatura", "scrapling", "crawl4ai")
CONTENT_ADAPTER_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class ContentExtractionResult:
    markdown: str
    links: List[str] = field(default_factory=list)
    title: str = ""
    description: str = ""
    backend: str = "builtin"
    requested_backend: str = "builtin"
    adapter_state: str = "builtin"
    fallback_reason: Optional[str] = None
    truncated: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {
            "markdown": self.markdown,
            "links": list(self.links),
            "title": self.title,
            "description": self.description,
            "backend": self.backend,
            "requested_backend": self.requested_backend,
            "adapter_state": self.adapter_state,
            "fallback_reason": self.fallback_reason,
            "truncated": self.truncated,
        }


def _extract_builtin(html: str, base_url: str) -> ContentExtractionResult:
    parser = _HTMLToMarkdown(base_url=base_url)
    parser.feed(html)
    parser.close()
    return ContentExtractionResult(
        markdown=parser.markdown,
        links=list(parser.links),
        title=parser.title.strip(),
        description=parser.description,
    )


def _fallback(
    builtin: ContentExtractionResult,
    requested_backend: str,
    reason: str,
) -> ContentExtractionResult:
    return ContentExtractionResult(
        markdown=builtin.markdown,
        links=builtin.links,
        title=builtin.title,
        description=builtin.description,
        backend="builtin",
        requested_backend=requested_backend,
        adapter_state="fallback",
        fallback_reason=reason,
    )


def extract_content(
    html: str,
    base_url: str,
    *,
    backend: str = "builtin",
    mode: DependencyMode = DependencyMode.BUILTIN,
) -> ContentExtractionResult:
    """Extract content without performing network or browser operations."""

    if backend not in ("builtin",) + _OPTIONAL_BACKENDS:
        raise ValueError(f"unknown content-extraction backend: {backend!r}")

    builtin = _extract_builtin(html, base_url)
    if backend == "builtin":
        return builtin

    worker = upstreams.worker_for(backend, mode)
    if worker is None:
        return _fallback(builtin, backend, "upstream_unavailable")
    try:
        if not worker.health_probe():
            return _fallback(builtin, backend, "upstream_unhealthy")
        raw = upstreams.execute_bounded(
            worker,
            html,
            base_url,
            timeout_seconds=CONTENT_ADAPTER_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 - type only, never upstream detail
        return _fallback(builtin, backend, f"upstream_failed:{type(exc).__name__}")

    if not isinstance(raw, dict):
        return _fallback(builtin, backend, "upstream_invalid_result")
    markdown = str(raw.get("markdown") or "").strip()
    if not markdown:
        return _fallback(builtin, backend, "upstream_empty_output")
    return ContentExtractionResult(
        markdown=markdown,
        links=builtin.links,
        title=builtin.title,
        description=builtin.description,
        backend=backend,
        requested_backend=backend,
        adapter_state="used",
        fallback_reason=None,
        truncated=bool(raw.get("truncated")),
    )


def health_probe(backend: str) -> bool:
    """Report whether a named adapter is active and locally importable."""

    if backend == "builtin":
        return True
    if backend not in _OPTIONAL_BACKENDS:
        return False
    worker = upstreams.worker_for(backend, DependencyMode.AUGMENTED)
    if worker is None:
        return False
    try:
        return bool(worker.health_probe())
    except Exception:
        return False


def shadow_compare(html: str, base_url: str) -> Dict[str, Any]:
    """Compare available adapters against the same frozen HTML input."""

    return {
        name: extract_content(
            html,
            base_url,
            backend=name,
            mode=DependencyMode.AUGMENTED,
        ).as_dict()
        for name in ("builtin",) + _OPTIONAL_BACKENDS
    }
