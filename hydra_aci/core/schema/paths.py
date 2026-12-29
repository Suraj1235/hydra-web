"""JSON paths and URL patterns, with one meaning everywhere.

Why shared: capture binds values to paths, postconditions check one field of a
response, and drift compares field-path sets. Three parsers would give three
answers. The JSON path subset is ``$``, ``.name``, ``['name']``, ``[n]``,
``[*]`` and ``.*``. URL patterns use ``*`` (any run of characters) and
``{name}`` (one path segment or query value).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from functools import lru_cache
from typing import Annotated, Any
from urllib.parse import parse_qsl, urlsplit

from pydantic import AfterValidator

_TOKEN = re.compile(r"""\.(\*|[^.\[\]]+)|\[(\*|-?\d+|'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")\]""")
WILDCARD = "*"


class BadPath(ValueError):
    """A JSON path outside the supported subset."""


@lru_cache(maxsize=1024)
def parse_json_path(path: str) -> tuple[str | int, ...]:
    """Split a path into segments: names, integer indexes, or ``*``."""

    if not path.startswith("$") or len(path) > 1024:
        raise BadPath(f"JSON path must start with '$': {path[:80]!r}")
    segments: list[str | int] = []
    position = 1
    while position < len(path):
        match = _TOKEN.match(path, position)
        if not match:
            raise BadPath(f"unsupported JSON path syntax at {position}: {path!r}")
        name, bracket = match.group(1), match.group(2)
        if name is not None:
            segments.append(name)
        elif bracket == WILDCARD:
            segments.append(WILDCARD)
        elif bracket[0] in "'\"":
            segments.append(re.sub(r"\\(.)", r"\1", bracket[1:-1]))
        else:
            segments.append(int(bracket))
        position = match.end()
    return tuple(segments)


def _check_path(path: str) -> str:
    parse_json_path(path)
    return path


JsonPath = Annotated[str, AfterValidator(_check_path)]


def json_path_values(data: Any, path: str) -> list[Any]:
    """All values ``path`` selects in ``data`` (empty when nothing matches)."""

    current = [data]
    for segment in parse_json_path(path):
        nxt: list[Any] = []
        for node in current:
            if segment == WILDCARD:
                if isinstance(node, Mapping):
                    nxt.extend(node.values())
                elif isinstance(node, (list, tuple)):
                    nxt.extend(node)
            elif isinstance(segment, int):
                if isinstance(node, (list, tuple)) and -len(node) <= segment < len(node):
                    nxt.append(node[segment])
            elif isinstance(node, Mapping) and segment in node:
                nxt.append(node[segment])
        current = nxt
    return current


def field_paths(data: Any, *, limit: int = 2_000) -> frozenset[str]:
    """The response's shape: every leaf path, list indexes folded to ``[*]`` (§15.4)."""

    found: set[str] = set()
    stack: list[tuple[Any, str]] = [(data, "$")]
    while stack and len(found) < limit:
        node, path = stack.pop()
        if isinstance(node, Mapping) and node:
            for key, child in node.items():
                safe = f".{key}" if re.fullmatch(r"[\w-]+", str(key)) else f"['{key}']"
                stack.append((child, path + safe))
        elif isinstance(node, (list, tuple)) and node:
            stack.extend((child, path + "[*]") for child in node)
        else:
            found.add(path)
    return frozenset(found)


def _segment_regex(text: str) -> str:
    out = []
    for part in re.split(r"(\{[^{}]+\}|\*)", text):
        if part == "*":
            out.append(".*")
        elif part.startswith("{") and part.endswith("}"):
            out.append(r"[^/?&#]+")
        else:
            out.append(re.escape(part))
    return "".join(out)


def url_matches(pattern: str, url: str) -> bool:
    """Match a URL against a pattern.

    A pattern without a scheme matches the path (and query) only. Query
    parameters named in the pattern must be present with a matching value, in
    any order; extra parameters are allowed. A ``#`` fragment is matched only
    if the pattern has one.
    """

    want = urlsplit(pattern)
    got = urlsplit(url)
    if want.scheme:
        base = f"{got.scheme}://{got.netloc}"
        if not re.fullmatch(_segment_regex(f"{want.scheme}://{want.netloc}"), base, re.I):
            return False
    path = got.path or "/"
    wanted_path = want.path or ("/" if want.scheme else "")
    if wanted_path and not re.fullmatch(_segment_regex(wanted_path), path):
        return False
    if want.query:
        have = parse_qsl(got.query, keep_blank_values=True)
        for key, value in parse_qsl(want.query, keep_blank_values=True):
            rx = _segment_regex(value)
            if not any(k == key and re.fullmatch(rx, v) for k, v in have):
                return False
    if want.fragment and not re.fullmatch(_segment_regex(want.fragment), got.fragment):
        return False
    return True


UrlPattern = Annotated[str, AfterValidator(lambda v: v if 0 < len(v) <= 4096 else _bad_pattern(v))]


def _bad_pattern(value: str) -> str:
    raise ValueError(f"URL pattern must be 1..4096 characters, got {len(value)}")


def template_placeholders(template: str) -> tuple[str, ...]:
    """Names inside ``{...}`` in a URL, header or body template, in order."""

    return tuple(re.findall(r"\{([^{}\s]+)\}", template))
