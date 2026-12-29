"""Fill a request binding's template with bound values (§14.4, §11.3).

Why strict: a value is percent-encoded where it lands, so it can neither add a
path segment nor a query parameter; hosts are never templated; a missing
required value stops the send; an optional one drops its slot; and a secret is
never part of the record kept of the request.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote, unquote, urlencode, urlsplit, urlunsplit

from ..ports import FetchRequest, Purpose
from ..schema import (BodyPath, Encoding, GraphQlBinding, HttpBinding, IdentityMode, Method, Param, QueryParam, SourcePolicy,
                      UrlToken, jsonable, parse_json_path, template_placeholders, thaw_json)
from .tables import parse_date

__all__ = ["BuildError", "BuiltRequest", "build_graphql", "build_http", "set_path", "wire"]

_PLACEHOLDER = re.compile(r"\{([^{}\s]+)\}")
_AUTH_TEMPLATE = re.compile(r"^\s*(?:bearer|token)?\s*\{((?:secret|vault|h6):[^{}]+)\}\s*$", re.I)
_MISSING: Any = object()
Place = Literal["path", "query", "header", "body"]


class BuildError(ValueError):
    """The request cannot be built from these values; nothing is sent."""


@dataclass(frozen=True)
class BuiltRequest:
    request: FetchRequest
    body_data: Any  # the body before encoding, for arming the gate exactly
    record_url: str  # the URL with secrets removed


def _plain(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (Mapping, list, tuple)):
        return json.dumps(value, separators=(",", ":"), default=str)
    return str(value)


def wire(value: Any, encoding: Encoding | None, name: str) -> str:
    """One scalar as it is written on the wire."""

    if encoding is None or (encoding.kind == "raw" and encoding.format is None):
        return _plain(value)
    from ..resolve.widget import encode

    if encoding.kind == "date" and isinstance(value, str):
        value = parse_date(value) or value  # 18.01.2027 is one date; 03/04/2027 stays refused
    text = encode(value, encoding)
    if text is None:
        raise BuildError(f"{name}={_plain(value)[:80]!r} cannot be written as {encoding.kind}")
    return str(text)


def _encoding(param: Param | None, place: Place, key: str | None, formats: Mapping[str, str]) -> Encoding | None:
    """The learned encoding for where the value lands; a format the site asked for wins."""

    if param is None:
        return None
    if param.name in formats:
        return Encoding(kind="date", format=formats[param.name])
    if place == "path":
        return next((m.encoding for m in param.maps_to if isinstance(m, UrlToken)), None)
    if place == "query":
        found = [m for m in param.maps_to if isinstance(m, QueryParam)]
        chosen = next((m for m in found if m.key == key), found[0] if found else None)
        return chosen.encoding if chosen else None
    return None


@dataclass(frozen=True)
class _Values:
    params: Mapping[str, Param]
    values: Mapping[str, Any]  # bound values by parameter name (secrets already released)
    derived: Mapping[str, str]
    secrets: Mapping[str, str]  # vault handle -> value
    formats: Mapping[str, str]  # parameter -> a date format the site asked for

    def get(self, name: str) -> Any:
        if name.startswith(("secret:", "vault:")):
            if name not in self.secrets:
                raise BuildError(f"the vault did not release {name}")
            return self.secrets[name]
        if name in self.derived:
            return self.derived[name]
        value = self.values.get(name)
        if value is None:
            param = self.params.get(name)
            if param is not None and not param.required:
                if param.source_policy is SourcePolicy.PAGE_OPTION and "default" in param.ty:
                    return param.ty["default"]  # what the page itself sends when nothing is chosen
                return _MISSING
            raise BuildError(f"no value for {name}")
        return value

    def text(self, name: str, place: Place, key: str | None = None) -> Any:
        value = self.get(name)
        if value is _MISSING:
            return _MISSING
        encoding = _encoding(self.params.get(name), place, key, self.formats)
        if isinstance(value, (list, tuple)):
            return [wire(v, encoding, name) for v in value]
        return wire(value, encoding, name)

    def fill_text(self, template: str, place: Place, key: str | None = None, *, quoted: bool = False) -> Any:
        """A template string with every slot filled, or ``_MISSING`` when an optional slot is empty."""

        out = []
        last = 0
        for match in _PLACEHOLDER.finditer(template):
            value = self.text(match.group(1), place, key)
            if value is _MISSING:
                return _MISSING
            if isinstance(value, list):
                value = ",".join(value)
            out.append(template[last: match.start()])
            out.append(quote(value, safe="") if quoted else value)
            last = match.end()
        out.append(template[last:])
        return "".join(out)

    def fill_json(self, node: Any) -> Any:
        if isinstance(node, str):
            exact = _PLACEHOLDER.fullmatch(node)
            if exact:  # keep the value's JSON type
                name = exact.group(1)
                value = self.get(name)
                if value is _MISSING or name not in self.formats:
                    return value if value is _MISSING else jsonable(value)
                return self.text(name, "body")
            return self.fill_text(node, "body") if _PLACEHOLDER.search(node) else node
        if isinstance(node, Mapping):
            filled = {k: self.fill_json(v) for k, v in node.items()}
            return {k: v for k, v in filled.items() if v is not _MISSING}
        if isinstance(node, (list, tuple)):
            return [v for v in (self.fill_json(v) for v in node) if v is not _MISSING]
        return node


def set_path(data: Any, path: str, value: Any) -> Any:
    """``data`` with ``value`` at a concrete JSON path, creating objects on the way."""

    segments = parse_json_path(path)
    if not segments:
        return value
    if "*" in segments:
        raise BuildError(f"{path} names many places")
    head, rest = segments[0], segments[1:]
    tail = "$" + "".join(f"[{s}]" if isinstance(s, int) else f"['{s}']" for s in rest)
    if isinstance(head, int):
        items = list(data) if isinstance(data, (list, tuple)) else []
        while len(items) <= head:
            items.append(None)
        items[head] = set_path(items[head], tail, value)
        return items
    out = dict(data) if isinstance(data, Mapping) else {}
    out[head] = set_path(out.get(head), tail, value)
    return out


def _url(binding_url: str, values: _Values, params: Sequence[Param], query_overrides: Mapping[str, str]) -> str:
    parts = urlsplit(binding_url)
    segments: list[str] = []
    for segment in parts.path.split("/"):
        if _PLACEHOLDER.search(segment):
            filled = values.fill_text(segment, "path", quoted=True)
            if filled is not _MISSING and filled and _PLACEHOLDER.fullmatch(segment):
                # A row that names itself by address: this route takes only the part after its own prefix.
                under = f"{parts.scheme}://{parts.netloc}{'/'.join(segments)}/"
                if unquote(filled).startswith(under) and (tail := unquote(filled)[len(under):]) and \
                        not set(tail) & set("/?#"):
                    filled = quote(tail, safe="")
            if filled is _MISSING or filled == "":
                raise BuildError(f"the path needs a value for {', '.join(template_placeholders(segment))}")
            if unquote(filled) in (".", ".."):
                raise BuildError("a path value cannot be a dot segment")
            segments.append(filled)
        else:
            segments.append(segment)
    used = set(template_placeholders(parts.query))
    pieces: list[tuple[str, str]] = []  # (key, encoded pair)
    for piece in parts.query.split("&") if parts.query else []:
        key, sep, template = piece.partition("=")
        name = unquote(key)
        if not _PLACEHOLDER.search(piece):
            pieces.append((name, piece))
            continue
        exact = _PLACEHOLDER.fullmatch(template)
        value = values.text(exact.group(1), "query", name) if exact else values.fill_text(template, "query", name,
                                                                                        quoted=True)
        if value is _MISSING:
            continue
        if exact:
            for item in value if isinstance(value, list) else [value]:
                pieces.append((name, f"{key}={quote(item, safe='')}"))
        else:
            pieces.append((name, f"{key}{sep}{value}"))
    for param in params:  # optional inputs the template does not carry are added when given
        if param.name in used or values.values.get(param.name) is None:
            continue
        for ref in param.maps_to:
            if isinstance(ref, QueryParam) and ref.key not in {k for k, _ in pieces}:
                value = values.text(param.name, "query", ref.key)
                for item in value if isinstance(value, list) else [value]:
                    pieces.append((ref.key, f"{quote(ref.key, safe='[]')}={quote(item, safe='')}"))
                break
    for key, value in query_overrides.items():
        pieces = [(k, p) for k, p in pieces if k != key]
        pieces.append((key, f"{quote(key, safe='[]')}={quote(value, safe='')}"))
    return urlunsplit((parts.scheme, parts.netloc, "/".join(segments), "&".join(p for _, p in pieces), ""))


def _record(url: str, secrets: Mapping[str, str]) -> str:
    for value in secrets.values():
        if value:
            url = url.replace(value, "[REDACTED]").replace(quote(value, safe=""), "[REDACTED]")
    return url


def _encode_body(content_type: str, data: Any) -> bytes:
    kind = content_type.split(";")[0].strip().lower()
    if kind == "application/json" or kind.endswith("+json"):
        return json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    if kind == "application/x-www-form-urlencoded":
        if not isinstance(data, Mapping):
            raise BuildError("a form body needs named fields")
        pairs = [(str(k), _plain(item)) for k, v in data.items() if v is not None
                 for item in (v if isinstance(v, (list, tuple)) else [v])]
        return urlencode(pairs).encode()
    if kind.startswith("text/") and isinstance(data, str):
        return data.encode()
    raise BuildError(f"a {kind or 'binary'} body cannot be built")


def build_http(binding: HttpBinding, params: Sequence[Param], values: Mapping[str, Any], *,
               derived: Mapping[str, str] | None = None, secrets: Mapping[str, str] | None = None,
               formats: Mapping[str, str] | None = None, identity: IdentityMode = IdentityMode.AGENT,
               purpose: Purpose = Purpose.READ, intent_id: str | None = None,
               query: Mapping[str, str] | None = None, body_values: Mapping[str, Any] | None = None,
               url: str | None = None) -> BuiltRequest:
    """The request for this binding; ``url`` overrides it (a site's own next-page link)."""

    secrets = secrets or {}
    bound = _Values({p.name: p for p in params}, values, derived or {}, secrets, formats or {})
    target = url or _url(binding.url, bound, params, query or {})
    headers: dict[str, str] = {}
    credential = None
    for name, template in binding.headers.items():
        auth = _AUTH_TEMPLATE.match(template) if name.lower() == "authorization" else None
        if auth:
            credential = auth.group(1)  # the egress layer attaches the token; it is never here
            continue
        value = bound.fill_text(template, "header")
        if value is _MISSING:
            continue
        if any(c in value for c in "\r\n\0"):
            raise BuildError(f"the header {name} would hold a line break")
        headers[name] = value
    if not any(k.lower() == "accept" for k in headers):
        headers["Accept"] = "application/json"
    data: Any = None
    body = None
    if binding.method not in (Method.GET, Method.HEAD):
        content_type = binding.body.content_type if binding.body is not None else "application/json"
        data = bound.fill_json(thaw_json(binding.body.template)) if binding.body is not None else None
        data = None if data is _MISSING else data
        used = set()
        if binding.body is not None:
            used = {n for n in template_placeholders(json.dumps(thaw_json(binding.body.template), default=str))}
        for param in params:
            if param.name in used or values.get(param.name) is None:
                continue
            for ref in param.maps_to:
                if isinstance(ref, BodyPath):
                    data = set_path(data, ref.path, jsonable(values[param.name]))
        for path, value in (body_values or {}).items():
            data = set_path(data, path, value)
        if data is not None:
            body = _encode_body(content_type, data)
            headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}
            headers["Content-Type"] = content_type
    request = FetchRequest(url=target, method=binding.method.value, headers=headers, body=body, identity=identity,
                           purpose=purpose, intent_id=intent_id, credential=credential)
    return BuiltRequest(request=request, body_data=data, record_url=_record(target, secrets))


def build_graphql(binding: GraphQlBinding, params: Sequence[Param], values: Mapping[str, Any], *,
                  derived: Mapping[str, str] | None = None, secrets: Mapping[str, str] | None = None,
                  formats: Mapping[str, str] | None = None, identity: IdentityMode = IdentityMode.AGENT,
                  purpose: Purpose = Purpose.READ, intent_id: str | None = None,
                  overrides: Mapping[str, Any] | None = None) -> BuiltRequest:
    secrets = secrets or {}
    bound = _Values({p.name: p for p in params}, values, derived or {}, secrets, formats or {})
    variables = bound.fill_json(thaw_json(binding.variables))
    variables = {} if variables is _MISSING else dict(variables)
    for param in params:  # optional variables are added when given
        value = values.get(param.name)
        if value is None or param.name in {n for n in template_placeholders(json.dumps(thaw_json(binding.variables)))}:
            continue
        for ref in param.maps_to:
            if isinstance(ref, BodyPath):
                segments = parse_json_path(ref.path)
                tail = segments[1:] if segments[:1] == ("variables",) else segments
                variables = set_path(variables, "$" + "".join(f"['{s}']" for s in tail), jsonable(value))
    variables.update(overrides or {})
    headers = {name: value for name, template in binding.headers.items()
               if (value := bound.fill_text(template, "header")) is not _MISSING}
    headers.setdefault("Accept", "application/json")
    headers["Content-Type"] = "application/json"
    data = {"query": binding.document, "variables": variables}
    request = FetchRequest(url=binding.endpoint, method="POST", headers=headers,
                           body=json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode(),
                           identity=identity, purpose=purpose, intent_id=intent_id)
    return BuiltRequest(request=request, body_data=data, record_url=_record(binding.endpoint, secrets))
