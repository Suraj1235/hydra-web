"""Hermetic XHR fixture for the Task 8 browser-as-probe tests.

Provides a ``FakePage`` that fires recorded request/response events into an
H3 :class:`~hydra_aci.heads.head3_sniffer.NetworkSniffer`'s *live* listeners
-- the same ``page.on("request", handler)`` / ``page.on("response", handler)``
registration production code performs via ``NetworkSniffer.attach(page)``
(head3_sniffer.py:320-324) -- so a test can make H3 observe e.g.
``GET /api/products`` from a fake SPA page without launching a real browser.

This mirrors the ``page.on(event_name, handler)`` listener-registration
pattern already used by the ``MockPage`` double in
``tests/test_hydra_cases.py`` (:75-119) and ``MockPageWithAriaSnapshot`` in
``tests/test_head2_prose.py`` (:344), but the fired request/response payloads
are *not* raw dicts -- they carry the exact attributes
``NetworkSniffer._handle_request`` / ``_handle_response`` read directly:
``resource_type``, ``url``, ``method``, ``headers``, ``post_data`` on the
request (head3_sniffer.py:341-380), and ``request``, ``url``, ``status``,
``headers``, an awaitable ``json()`` on the response (head3_sniffer.py:
382-419). That attribute contract is exercised directly (via ``mock.Mock()``)
in ``tests/test_hydra_cases.py`` cases 027-030 (:432-500); this fixture packages
the same shapes behind an ``.attach()``-compatible page so probe-loop tests
can drive H3's real listeners end-to-end instead of calling
``_handle_request``/``_handle_response`` directly.

No Playwright / real browser dependency. Deterministic. Safe for CI.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple


class FakeRequest:
    """Minimal stand-in for a Playwright ``Request``.

    Carries only the attributes ``NetworkSniffer._handle_request`` reads
    (head3_sniffer.py:341-380): ``resource_type``, ``url``, ``method``,
    ``headers``, ``post_data``.
    """

    def __init__(
        self,
        method: str,
        url: str,
        *,
        resource_type: str = "xhr",
        headers: Optional[Dict[str, str]] = None,
        post_data: Optional[str] = None,
    ) -> None:
        self.method = method
        self.url = url
        self.resource_type = resource_type
        self.headers: Dict[str, str] = dict(headers or {})
        self.post_data = post_data


class FakeResponse:
    """Minimal stand-in for a Playwright ``Response``.

    Carries only the attributes ``NetworkSniffer._handle_response`` reads
    (head3_sniffer.py:382-419): ``request``, ``url``, ``status``,
    ``headers``, and an awaitable ``json()``.
    """

    def __init__(
        self,
        request: FakeRequest,
        *,
        status: int = 200,
        body: Any = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.request = request
        self.url = request.url
        self.status = status
        self.headers: Dict[str, str] = dict(headers or {"content-type": "application/json"})
        self._body = body

    async def json(self) -> Any:
        return self._body


class FakePage:
    """Fires recorded request/response events into H3's live listeners.

    A test attaches a real ``NetworkSniffer`` to this page exactly as
    production code does::

        sniffer = NetworkSniffer()
        page = FakePage()
        sniffer.attach(page)  # registers page.on("request"/"response", ...)

    Then calls :meth:`fire_xhr` (or the ``fire_get_json`` convenience) to make
    the sniffer observe one request/response pair as if a real single-page
    app had issued it -- e.g. ``GET /api/products`` from an SPA that has no
    server-rendered markup for the sniffer to see any other way.
    """

    def __init__(self, url: str = "https://spa.example/app") -> None:
        self.url = url
        self._listeners: Dict[str, Any] = {}

    def on(self, event_name: str, handler: Any) -> None:
        self._listeners[event_name] = handler

    async def fire_xhr(
        self,
        method: str,
        url: str,
        *,
        resource_type: str = "xhr",
        request_headers: Optional[Dict[str, str]] = None,
        post_data: Optional[str] = None,
        status: int = 200,
        response_body: Any = None,
        response_headers: Optional[Dict[str, str]] = None,
    ) -> FakeResponse:
        """Fire one request/response pair through the attached listeners.

        Invokes the same ``_handle_request`` then ``_handle_response``
        coroutines ``NetworkSniffer.attach`` registered, in the same order a
        real browser would emit them. Returns the ``FakeResponse`` so callers
        may assert on it directly.
        """

        request = FakeRequest(
            method,
            url,
            resource_type=resource_type,
            headers=request_headers,
            post_data=post_data,
        )
        response = FakeResponse(
            request, status=status, body=response_body, headers=response_headers
        )

        request_handler = self._listeners.get("request")
        if request_handler is not None:
            await request_handler(request)

        response_handler = self._listeners.get("response")
        if response_handler is not None:
            await response_handler(response)

        return response

    async def fire_get_json(
        self, url: str, response_body: Any, *, status: int = 200
    ) -> FakeResponse:
        """Convenience: fire a bodyless ``GET`` that returns a JSON body."""

        return await self.fire_xhr("GET", url, status=status, response_body=response_body)

    async def replay(
        self, recorded: List[Tuple[str, Dict[str, Any]]]
    ) -> List[FakeResponse]:
        """Replay a list of ``(method, url_or_kwargs)``-style recordings.

        Each entry is ``(method, {"url": ..., **fire_xhr kwargs})``. Provided
        for parity with the recorded-events shape documented in
        ``tests/probe/test_probe_acceptance.py``.
        """

        results: List[FakeResponse] = []
        for method, spec in recorded:
            spec = dict(spec)
            url = spec.pop("url")
            results.append(await self.fire_xhr(method, url, **spec))
        return results
