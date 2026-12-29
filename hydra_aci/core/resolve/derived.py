"""Where a run-time token comes from, and reading it again when the command runs.

Why (§12.2.2, §15.2; ``DerivedValue``): CSRF tokens, public search keys and ids
from an earlier response must be fetched fresh and never stored. The templater
records only the source (a meta tag, hidden input, cookie, storage key, page
state path or producing request); :func:`extract` reads it at run time.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Literal

from ..schema import DerivedValue, json_path_values

TokenOrigin = Literal["meta", "hidden_input", "cookie", "storage", "page_state"]


class _Fields(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.hidden: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {k: v or "" for k, v in attrs}
        if tag == "meta" and values.get("content"):
            key = values.get("name") or values.get("property")
            if key:
                self.meta.setdefault(key, values["content"])
        elif tag == "input" and values.get("type", "").lower() == "hidden" and values.get("name"):
            self.hidden.setdefault(values["name"], values.get("value", ""))


@dataclass(frozen=True)
class PageSources:
    """The places a token can live on the current page. Values are never stored."""

    meta: Mapping[str, str] = field(default_factory=dict)
    hidden_inputs: Mapping[str, str] = field(default_factory=dict)
    cookies: Mapping[str, str] = field(default_factory=dict)
    storage: Mapping[str, str] = field(default_factory=dict)
    state: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_html(cls, html: str, *, state: Mapping[str, Any] | None = None,
                  cookies: Mapping[str, str] | None = None, storage: Mapping[str, str] | None = None) -> PageSources:
        parser = _Fields()
        try:
            parser.feed(html or "")
            parser.close()
        except (ValueError, AssertionError):
            pass
        return cls(meta=parser.meta, hidden_inputs=parser.hidden, cookies=cookies or {}, storage=storage or {},
                   state=state or {})


def value_path(data: Any, value: str, path: str = "$", depth: int = 0) -> str | None:
    """The first JSON path whose leaf equals ``value`` (as text)."""

    if depth > 16:
        return None
    if isinstance(data, Mapping):
        items: list[tuple[str, Any]] = [
            (f"{path}.{k}" if re.fullmatch(r"[\w-]+", str(k)) else f"{path}['{k}']", v) for k, v in data.items()
            if "'" not in str(k)]
    elif isinstance(data, (list, tuple)):
        items = [(f"{path}[{i}]", v) for i, v in enumerate(data)]
    else:
        return path if not isinstance(data, bool) and str(data) == value and data is not None else None
    for child_path, child in items:
        found = value_path(child, value, child_path, depth + 1)
        if found:
            return found
    return None


def _named(values: Mapping[str, str], value: str, hint: str) -> str | None:
    keys = [k for k, v in values.items() if v == value]
    if not keys:
        return None
    wanted = re.sub(r"[^a-z]", "", hint.lower())
    return next((k for k in keys if wanted and re.sub(r"[^a-z]", "", k.lower()) in wanted
                 or "csrf" in k.lower() or "token" in k.lower()), keys[0])


def find_source(value: str, sources: PageSources, *, hint: str = "") -> tuple[TokenOrigin, str] | None:
    """``(origin, selector)`` of the page place holding ``value``."""

    if not value:
        return None
    groups: tuple[tuple[TokenOrigin, Mapping[str, str]], ...] = (
        ("meta", sources.meta), ("hidden_input", sources.hidden_inputs), ("cookie", sources.cookies),
        ("storage", sources.storage))
    for origin, values in groups:
        key = _named(values, value, hint)
        if key is not None:
            return origin, key
    path = value_path(sources.state, value)
    return ("page_state", path) if path else None


def extract(spec: DerivedValue, sources: PageSources, *, response_body: bytes | None = None) -> str | None:
    """The token's current value, or ``None`` when its source no longer has it.

    For ``origin="response"`` pass the body of ``spec.request``'s response.
    """

    if spec.origin == "response":
        if response_body is None:
            return None
        try:
            data = json.loads(response_body)
        except ValueError:
            return None
        found = json_path_values(data, spec.selector)
    elif spec.origin == "page_state":
        found = json_path_values(sources.state, spec.selector)
    else:
        values = {"meta": sources.meta, "hidden_input": sources.hidden_inputs, "cookie": sources.cookies,
                  "storage": sources.storage}[spec.origin]
        found = [values[spec.selector]] if spec.selector in values else []
    if not found or isinstance(found[0], (dict, list, bool)) or found[0] is None:
        return None
    return str(found[0])
