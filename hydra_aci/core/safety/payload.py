"""Read a request body exactly once, and refuse anything two parsers could read differently.

Why: a guard that reads a payload one way while the server reads it another is
bypassed without any injection (repeated JSON keys, case-variant names for
Go-style decoders, parameter pollution; "Oops!... I Parsed It Again",
arXiv:2611.30624, Nov 2026). Such bodies are held, never guessed.

GraphQL (§12.1.4): a mutation or subscription is never a read, and a document
that does not parse is not treated as GraphQL at all.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterator, Mapping
from email.parser import BytesParser
from email.policy import HTTP
from typing import Any
from urllib.parse import parse_qsl

MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_FIELDS = 2000


class Unreadable(ValueError):
    """A body the guard cannot read unambiguously."""


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: set[str] = set()
    for key, _ in pairs:
        folded = key.casefold()
        if folded in seen:
            raise Unreadable(f"the field {key!r} appears twice (ignoring case)")
        seen.add(folded)
    return dict(pairs)


def _no_constants(name: str) -> Any:
    raise Unreadable(f"{name} is not JSON")


def load_json(data: bytes) -> Any:
    try:
        text = data.decode("utf-8")
        return json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_no_constants)
    except Unreadable:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise Unreadable(f"not readable JSON: {type(error).__name__}") from error


def _fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Form pairs as a mapping; a repeated name becomes a list, case variants are refused."""

    if len(pairs) > MAX_FIELDS:
        raise Unreadable("too many form fields")
    out: dict[str, Any] = {}
    folded: dict[str, str] = {}
    for name, value in pairs:
        other = folded.setdefault(name.casefold(), name)
        if other != name:
            raise Unreadable(f"the fields {other!r} and {name!r} differ only in case")
        if name not in out:
            out[name] = value
        elif isinstance(out[name], list):
            out[name].append(value)
        else:
            out[name] = [out[name], value]
    return out


def _multipart(content_type: str, data: bytes) -> dict[str, Any]:
    head = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", errors="replace")
    message = BytesParser(policy=HTTP).parsebytes(head + data)
    if not message.is_multipart() or message.defects:
        raise Unreadable("malformed multipart body")
    pairs: list[tuple[str, Any]] = []
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not isinstance(name, str) or part.defects:
            raise Unreadable("a multipart part has no name")
        payload = part.get_payload(decode=True) or b""
        if not isinstance(payload, bytes):
            raise Unreadable(f"the field {name!r} is not a simple part")
        filename = part.get_filename()
        if filename is not None:
            pairs.append((name, {"filename": filename, "sha256": hashlib.sha256(payload).hexdigest()}))
        else:
            try:
                pairs.append((name, payload.decode("utf-8")))
            except UnicodeDecodeError as error:
                raise Unreadable(f"the field {name!r} is not UTF-8 text") from error
    return _fields(pairs)


def media_type(headers: Mapping[str, str]) -> str:
    value = next((str(v) for k, v in headers.items() if str(k).lower() == "content-type"), "")
    return value.split(";", 1)[0].strip().lower()


def read_body(headers: Mapping[str, str], body: bytes | None) -> Any:
    """The body as JSON-like data: ``{}`` when empty; raise :class:`Unreadable`."""

    if not body:
        return {}
    if len(body) > MAX_BODY_BYTES:
        raise Unreadable("the body is too large to check")
    encoding = next((str(v) for k, v in headers.items() if str(k).lower() == "content-encoding"), "")
    if encoding.strip().lower() not in ("", "identity"):
        raise Unreadable("a compressed request body cannot be checked")
    kind = media_type(headers)
    content_type = next((str(v) for k, v in headers.items() if str(k).lower() == "content-type"), "")
    charset = re.search(r"charset=\"?([\w.-]+)", content_type, re.I)
    if charset and charset.group(1).lower() not in ("utf-8", "utf8", "us-ascii"):
        raise Unreadable(f"charset {charset.group(1)} cannot be checked")
    if kind.endswith("json"):
        return load_json(body)
    if kind == "application/x-www-form-urlencoded":
        try:
            text = body.decode("ascii")
            pairs = parse_qsl(text, keep_blank_values=True, strict_parsing=True,
                              max_num_fields=MAX_FIELDS, errors="strict")
        except (UnicodeDecodeError, ValueError) as error:
            raise Unreadable(f"malformed form body: {error}") from error
        if ";" in text:
            raise Unreadable("a ';' in a form body is read as a separator by some servers")
        return _fields(pairs)
    if kind == "multipart/form-data":
        return _multipart(content_type, body)
    if kind in ("", "text/plain"):
        return load_json(body)  # some pages post JSON as text/plain
    raise Unreadable(f"a {kind} body cannot be checked")


def leaves(value: Any, path: tuple[str | int, ...] = ()) -> Iterator[tuple[tuple[str | int, ...], Any]]:
    """Every scalar (and every empty container) with its path."""

    if isinstance(value, Mapping) and value and set(value) != {"filename", "sha256"}:
        for key, child in value.items():
            yield from leaves(child, path + (str(key),))
    elif isinstance(value, list) and value:
        for index, child in enumerate(value):
            yield from leaves(child, path + (index,))
    else:
        yield path, value


def show_path(path: tuple[str | int, ...]) -> str:
    out = "$"
    for part in path:
        if isinstance(part, int):
            out += f"[{part}]"
        elif re.fullmatch(r"[\w-]+", part):
            out += f".{part}"
        else:
            out += "[" + json.dumps(part, ensure_ascii=False) + "]"
    return out


def number(value: Any) -> float | None:
    """A finite number written as a number or a plain decimal string, else None."""

    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, str) and re.fullmatch(r"\s*-?\d{1,15}(\.\d{1,6})?\s*", value):
        return float(value)
    return None


# --- GraphQL ------------------------------------------------------------------

_GQL_TOKEN = re.compile(
    r'(?P<skip>[\s,\ufeff]+|#[^\n\r]*)|(?P<block>"""(?:\\"""|(?!""").)*""")|(?P<string>"(?:\\.|[^"\\\n\r])*")'
    r"|(?P<name>[_A-Za-z][_0-9A-Za-z]*)|(?P<number>-?\d+(\.\d+)?([eE][+-]?\d+)?)|(?P<punct>\.\.\.|[!$&():=@\[\]{}|])",
    re.S,
)


def graphql_operations(document: str) -> list[tuple[str, str | None]] | None:
    """``[(type, name)]`` of every operation in ``document``; None if it is not GraphQL."""

    tokens: list[tuple[str, str]] = []
    position = 0
    while position < len(document):
        match = _GQL_TOKEN.match(document, position)
        if not match:
            return None
        position = match.end()
        kind = match.lastgroup or ""
        if kind != "skip":
            tokens.append((kind, match.group()))
    operations: list[tuple[str, str | None]] = []
    index = 0
    while index < len(tokens):
        kind, text = tokens[index]
        if kind in ("string", "block"):
            index += 1  # a description (GraphQL, September 2025)
            continue
        if text == "{":
            operations.append(("query", None))
        elif kind == "name" and text in ("query", "mutation", "subscription", "fragment"):
            following = tokens[index + 1] if index + 1 < len(tokens) else ("", "")
            if text != "fragment":
                operations.append((text, following[1] if following[0] == "name" else None))
        else:
            return None
        depth = 0  # skip the definition: up to the brace that closes its selection set
        parens = 0
        opened = False
        while index < len(tokens):
            char = tokens[index][1]
            if char == "(":
                parens += 1
            elif char == ")":
                parens -= 1
            elif char == "{" and not parens:
                depth += 1
                opened = True
            elif char == "}" and not parens:
                depth -= 1
            index += 1
            if opened and depth == 0:
                break
        if depth != 0 or parens != 0 or not opened:
            return None
    return operations or None


def graphql_request_operations(payload: Any) -> list[str] | None:
    """Operation types a GraphQL request body asks for; None when it is not GraphQL."""

    if isinstance(payload, list):
        parts = [graphql_request_operations(item) for item in payload]
        if not parts or any(p is None for p in parts):
            return None
        return [t for p in parts for t in p or []]
    if not isinstance(payload, Mapping):
        return None
    document = payload.get("query")
    if not isinstance(document, str):
        return None  # persisted queries are opaque, so never treated as reads
    if set(payload) - {"query", "variables", "operationName", "extensions"}:
        return None
    operations = graphql_operations(document)
    return None if operations is None else [kind for kind, _ in operations]
