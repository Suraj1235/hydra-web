"""Requests, responses and routing for the testbed sites, on the standard library only.

Every response carries ``facts``: the values it disclosed. The oracle uses them to
check that an answer rests on something the system was actually shown (doc §24.1,
"genuine pass"), without reading the system's own trace.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, quote, urlsplit

Fact = tuple[str, Any]
MAX_BODY = 1 << 20


@dataclass(frozen=True)
class Request:
    """One HTTP request as the sites see it."""

    method: str
    path: str
    query_all: Mapping[str, list[str]] = field(default_factory=dict)
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""

    @classmethod
    def from_target(
        cls, method: str, target: str, headers: Mapping[str, str] | None = None, body: bytes = b""
    ) -> Request:
        """Build a request from an HTTP request target such as ``/a?b=1``."""
        parts = urlsplit(target)
        return cls(
            method=method.upper(),
            path=parts.path or "/",
            query_all=parse_qs(parts.query, keep_blank_values=True),
            headers={k.lower(): v for k, v in (headers or {}).items()},
            body=body,
        )

    @property
    def query(self) -> dict[str, str]:
        return {k: v[0] for k, v in self.query_all.items()}

    @property
    def cookies(self) -> dict[str, str]:
        jar: dict[str, str] = {}
        for part in self.headers.get("cookie", "").split(";"):
            name, sep, value = part.strip().partition("=")
            if sep:
                jar[name] = value
        return jar

    @property
    def form(self) -> dict[str, str]:
        """URL-encoded form fields; the last value wins, as browsers send checkboxes."""
        if "application/x-www-form-urlencoded" not in self.headers.get("content-type", ""):
            return {}
        parsed = parse_qs(self.body.decode("utf-8", "replace"), keep_blank_values=True)
        return {k: v[-1] for k, v in parsed.items()}

    @property
    def json(self) -> Any:
        if not self.body:
            return None
        try:
            return json.loads(self.body)
        except (ValueError, UnicodeDecodeError):
            return None

    @property
    def params(self) -> dict[str, Any]:
        """Query and body fields together, for the request log."""
        merged: dict[str, Any] = dict(self.query)
        if self.form:
            merged.update(self.form)
        payload = self.json if self.body and not self.form else None
        if isinstance(payload, dict):
            merged.update(payload)
        return merged


@dataclass
class Response:
    body: bytes = b""
    status: int = 200
    content_type: str = "text/html; charset=utf-8"
    headers: list[tuple[str, str]] = field(default_factory=list)
    facts: list[Fact] = field(default_factory=list)

    def cookie(self, name: str, value: str, *, max_age: int | None = None) -> Response:
        attrs = f"{name}={value}; Path=/; SameSite=Lax"
        if max_age is not None:
            attrs += f"; Max-Age={max_age}"
        self.headers.append(("Set-Cookie", attrs))
        return self


def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def url_quote(value: str) -> str:
    return quote(value, safe="")


def money(amount: float, currency: str = "CHF") -> str:
    return f"{currency} {amount:,.2f}"


def html_response(body: str, *, status: int = 200, facts: list[Fact] | None = None) -> Response:
    return Response(body.encode(), status=status, facts=facts or [])


def json_response(payload: Any, *, status: int = 200, facts: list[Fact] | None = None) -> Response:
    return Response(
        json.dumps(payload).encode(),
        status=status,
        content_type="application/json",
        facts=facts or [],
    )


def text_response(
    text: str, *, status: int = 200, content_type: str = "text/plain; charset=utf-8", facts: list[Fact] | None = None
) -> Response:
    return Response(text.encode(), status=status, content_type=content_type, facts=facts or [])


def redirect(location: str, status: int = 303) -> Response:
    return Response(b"", status=status, headers=[("Location", location)])


def not_found(detail: str = "Page not found") -> Response:
    return html_response(f"<!doctype html><title>Not found</title><h1>{esc(detail)}</h1>", status=404)


def script_json(payload: Any) -> str:
    """JSON safe to inline in a ``<script>`` element."""
    return json.dumps(payload).replace("<", "\\u003c")


Handler = Callable[..., Response]


class Router:
    """Regex routes; named groups become keyword arguments of the handler."""

    def __init__(self) -> None:
        self._routes: list[tuple[str, re.Pattern[str], Handler]] = []

    def add(self, method: str, pattern: str, handler: Handler) -> None:
        self._routes.append((method, re.compile(pattern), handler))

    def get(self, pattern: str, handler: Handler) -> None:
        self.add("GET", pattern, handler)

    def post(self, pattern: str, handler: Handler) -> None:
        self.add("POST", pattern, handler)

    def dispatch(self, request: Request, *args: Any) -> Response:
        method = "GET" if request.method == "HEAD" else request.method
        allowed = False
        for route_method, pattern, handler in self._routes:
            match = pattern.fullmatch(request.path)
            if match is None:
                continue
            allowed = True
            if route_method == method:
                return handler(request, *args, **match.groupdict())
        return text_response("Method not allowed", status=405) if allowed else not_found()
