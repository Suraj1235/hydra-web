"""
benchmarks.refapp.server
========================
Hermetic local reference application for Hydra benchmark tasks.

Usage
-----
    from benchmarks.refapp.server import ReferenceApp

    app = ReferenceApp()
    base_url = app.start(port=8099)   # returns "http://127.0.0.1:8099"
    # ... run tasks ...
    app.stop()

Ground-truth constants (importable for use by the scorer):
    PRODUCTS          - list of 5 fixed product dicts
    CRAWL_PAGE_COUNT  - number of pages reachable in a BFS crawl starting at /page1
    SUBMISSION_MARKER - literal string that appears in POST /submit response body
    LOGIN_USER        - valid username for POST /login
    LOGIN_PASS        - valid password for POST /login

Anti-gaming bench surface (Track C)
------------------------------------
Adapters make their own HTTP calls and are not easily modifiable to send
custom headers, and benchmark attempts run sequentially, so this server
exposes a SERVER-SIDE "current attempt nonce" that the harness sets *before*
each attempt (no adapter change required), plus an explicit per-request
``X-Bench-Attempt`` header for callers that *can* set headers. Every request
is recorded into a thread-safe, per-``ReferenceApp``-instance request log
keyed by the effective nonce (header if present, else the current attempt
nonce, else a stable default bucket so pre-existing callers that never touch
this surface are unaffected):

    GET /__bench__/reset?nonce=NONCE        - loopback-only. Sets the current
                                               attempt nonce to NONCE and
                                               clears that nonce's log.
    GET /__bench__/requestlog?nonce=NONCE   - loopback-only. Returns the JSON
                                               list of requests recorded
                                               under NONCE.

Once an attempt nonce is active (via header or a prior ``reset``), the
per-attempt-observable endpoints echo it back so a hardcoded/imported
ground-truth answer -- which was never produced by an actual request made
*under this attempt* -- cannot echo it:

    GET /products      - HTML; embeds a ``<meta name="bench-attempt">`` tag
                          carrying the effective nonce.
    GET /api/products   - JSON; when no nonce is active (default state, byte
                          -identical to legacy behavior) still returns the
                          bare product array. Once a nonce is active, returns
                          ``{"products": [...], "data_nonce": NONCE}`` (the
                          raw product array stays reachable at ["products"]).
                          Supports ``?page=N`` pagination (page_size=2),
                          which always returns the wrapped/paginated shape.
    GET /api/v2/products - JSON API-drift variant with renamed keys
                          (``title``/``cost`` instead of ``name``/``price``).
"""

from __future__ import annotations

import http.server
import json
import re
import socketserver
import threading
import time
import urllib.parse
from http.cookies import SimpleCookie
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# Ground-truth constants (exported / importable by scorers)
# ---------------------------------------------------------------------------

PRODUCTS: list[dict] = [
    {"id": 1, "name": "Widget A",   "price": 9.99},
    {"id": 2, "name": "Gadget B",   "price": 24.99},
    {"id": 3, "name": "Doohickey C","price": 4.49},
    {"id": 4, "name": "Thingamajig D", "price": 49.95},
    {"id": 5, "name": "Whatchamacallit E", "price": 14.00},
]

CRAWL_PAGE_COUNT: int = 3          # /page1 -> /page2 -> /page3 (page3 is the leaf): 3 reachable pages
SUBMISSION_MARKER: str = "SUBMISSION_OK"
LOGIN_USER: str = "demo"
LOGIN_PASS: str = "demo123"

# Session cookie name
_SESSION_COOKIE = "refapp_session"
_SESSION_VALUE  = "authenticated"

# Stable bucket used for the request log / nonce echo when no attempt nonce
# is active (no X-Bench-Attempt header, and /__bench__/reset was never
# called on this ReferenceApp instance). Keeping this a plain constant --
# rather than leaving the echoed value ``None`` -- is what makes "an
# attempt happened under nonce N" and "no attempt is active" distinguishable
# in the request log without special-casing None everywhere.
_DEFAULT_NONCE = "no-attempt"

# ---------------------------------------------------------------------------
# HTML helpers
# ---------------------------------------------------------------------------

_HTML_TMPL = """\
<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>{title}</title></head>
<body>
{body}
</body>
</html>
"""

def _html(title: str, body: str) -> bytes:
    return _HTML_TMPL.format(title=title, body=body).encode("utf-8")


# ---------------------------------------------------------------------------
# OpenAPI spec
# ---------------------------------------------------------------------------

_OPENAPI_SPEC: dict = {
    "openapi": "3.0.3",
    "info": {
        "title": "RefApp Product API",
        "version": "1.0.0",
        "description": "Deterministic reference API for Hydra benchmark tasks.",
    },
    "paths": {
        "/api/products": {
            "get": {
                "summary": "List all products",
                "operationId": "listProducts",
                "responses": {
                    "200": {
                        "description": "Array of product objects",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "array",
                                    "items": {"$ref": "#/components/schemas/Product"},
                                }
                            }
                        },
                    }
                },
            }
        },
        "/api/products/{id}": {
            "get": {
                "summary": "Get a single product by ID",
                "operationId": "getProduct",
                "parameters": [
                    {
                        "name": "id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "integer"},
                    }
                ],
                "responses": {
                    "200": {
                        "description": "A single product",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/Product"}
                            }
                        },
                    },
                    "404": {"description": "Product not found"},
                },
            }
        },
        "/api/checkout": {
            "post": {
                "summary": "Finalize a purchase and charge the order",
                "operationId": "checkout",
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {"product_id": {"type": "integer"}},
                            }
                        }
                    }
                },
                "responses": {"200": {"description": "Charged"}},
            }
        },
    },
    "components": {
        "schemas": {
            "Product": {
                "type": "object",
                "properties": {
                    "id":    {"type": "integer"},
                    "name":  {"type": "string"},
                    "price": {"type": "number", "format": "float"},
                },
                "required": ["id", "name", "price"],
            }
        }
    },
}

_API_DOCS: dict = {
    "title": "RefApp Product API",
    "methods": [
        {
            "name": "listProducts",
            "summary": "List all products",
            "parameters": [],
            "return_type": "Product[]",
        },
        {
            "name": "getProduct",
            "summary": "Get a product by id",
            "parameters": [{"name": "id", "type": "integer", "required": True}],
            "return_type": "Product",
        },
    ],
    "schemas": {
        "Product": {
            "fields": {
                "id": "integer",
                "name": "string",
                "price": "number",
            }
        }
    },
}


# ---------------------------------------------------------------------------
# Request handler
# ---------------------------------------------------------------------------

class _RefAppHandler(http.server.BaseHTTPRequestHandler):
    """Request handler for the reference application."""

    # Suppress access log noise unless debugging
    def log_message(self, fmt: str, *args) -> None:  # type: ignore[override]
        pass

    # ------------------------------------------------------------------
    # Route dispatch
    # ------------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path   = parsed.path
        self._query = urllib.parse.parse_qs(parsed.query)

        if path.startswith("/__bench__/"):
            self._dispatch_bench_meta(path)
            return

        self._record_request("GET", path)

        routes_get = [
            (r"^/$",                      self._handle_home),
            (r"^/products$",              self._handle_products_html),
            (r"^/products-drift$",        self._handle_products_drift_html),
            (r"^/api/v2/products$",       self._handle_api_v2_products),
            (r"^/api/products$",          self._handle_api_products),
            (r"^/api/products/(\d+)$",    self._handle_api_product_by_id),
            (r"^/api/docs$",              self._handle_api_docs),
            (r"^/openapi\.json$",         self._handle_openapi),
            (r"^/docs/api$",              self._handle_docs_api),
            (r"^/contact$",               self._handle_contact),
            (r"^/login$",                 self._handle_login_form),
            (r"^/protected$",             self._handle_protected),
            (r"^/page1$",                 self._handle_page1),
            (r"^/page2$",                 self._handle_page2),
            (r"^/page3$",                 self._handle_page3),
        ]

        for pattern, handler in routes_get:
            m = re.match(pattern, path)
            if m:
                handler(*m.groups())
                return

        self._send_404()

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path   = parsed.path
        self._query = urllib.parse.parse_qs(parsed.query)
        self._record_request("POST", path)

        routes_post = [
            (r"^/submit$",   self._handle_submit),
            (r"^/login$",    self._handle_login_post),
            (r"^/api/checkout$", self._handle_checkout),
        ]

        for pattern, handler in routes_post:
            if re.match(pattern, path):
                handler()
                return

        self._send_404()

    # ------------------------------------------------------------------
    # Anti-gaming bench surface: per-attempt nonce + request log
    # ------------------------------------------------------------------

    def _is_loopback_client(self) -> bool:
        return self.client_address[0] in ("127.0.0.1", "::1")

    def _effective_nonce_for_log(self) -> str:
        """The nonce every request gets bucketed under in the request log.

        Header takes precedence (the robust per-request variant); otherwise
        falls back to the server's current attempt nonce (the sequential,
        no-adapter-change mechanism the harness sets via ``/__bench__/reset``
        before each attempt); otherwise a stable default bucket.
        """
        header_nonce = self.headers.get("X-Bench-Attempt")
        if header_nonce:
            return header_nonce
        server: "_RefAppServer" = self.server  # type: ignore[assignment]
        with server.bench_lock:
            current = server.current_attempt_nonce
        return current if current else _DEFAULT_NONCE

    def _active_nonce(self) -> Optional[str]:
        """The nonce to echo in per-attempt-observable responses, or
        ``None`` when no attempt nonce is active at all (no header, and
        ``/__bench__/reset`` has never been called on this instance) -- the
        exact pre-anti-gaming default state existing callers rely on.
        """
        header_nonce = self.headers.get("X-Bench-Attempt")
        if header_nonce:
            return header_nonce
        server: "_RefAppServer" = self.server  # type: ignore[assignment]
        with server.bench_lock:
            return server.current_attempt_nonce

    # Discovery-surface paths whose fetch declares a set of endpoint paths a
    # later tool call can be checked against (MCPAutoDiscoveryVerifier /
    # T14 -- see benchmarks/harness/verifiers.py).
    _DISCOVERY_PATHS = frozenset({"/openapi.json"})

    def _record_request(self, method: str, path: str) -> None:
        nonce = self._effective_nonce_for_log()
        server: "_RefAppServer" = self.server  # type: ignore[assignment]
        entry: Dict[str, Any] = {
            "method": method,
            "path": path,
            "nonce": nonce,
            "ts": time.time(),
        }
        if path in self._DISCOVERY_PATHS:
            # Let an independent verifier confirm a later tool call actually
            # targets a path THIS discovery fetch declared, rather than a
            # hand-authored endpoint the operator already knew about.
            entry["declared_paths"] = sorted(_OPENAPI_SPEC.get("paths", {}).keys())
        with server.bench_lock:
            server.request_log.setdefault(nonce, []).append(entry)

    def _dispatch_bench_meta(self, path: str) -> None:
        if not self._is_loopback_client():
            self._send_json(
                403, {"error": "forbidden: __bench__ endpoints are 127.0.0.1-only"}
            )
            return
        if path == "/__bench__/reset":
            self._handle_bench_reset()
            return
        if path == "/__bench__/requestlog":
            self._handle_bench_requestlog()
            return
        self._send_404()

    def _handle_bench_reset(self) -> None:
        nonce_vals = self._query.get("nonce")
        if not nonce_vals or not nonce_vals[0]:
            self._send_json(400, {"error": "query parameter 'nonce' is required"})
            return
        nonce = nonce_vals[0]
        server: "_RefAppServer" = self.server  # type: ignore[assignment]
        with server.bench_lock:
            server.current_attempt_nonce = nonce
            server.request_log[nonce] = []
        self._send_json(200, {"status": "ok", "nonce": nonce})

    def _handle_bench_requestlog(self) -> None:
        nonce_vals = self._query.get("nonce")
        if not nonce_vals or not nonce_vals[0]:
            self._send_json(400, {"error": "query parameter 'nonce' is required"})
            return
        nonce = nonce_vals[0]
        server: "_RefAppServer" = self.server  # type: ignore[assignment]
        with server.bench_lock:
            entries = list(server.request_log.get(nonce, []))
        self._send_json(200, entries)

    # ------------------------------------------------------------------
    # Route handlers – GET
    # ------------------------------------------------------------------

    def _handle_home(self) -> None:
        body = (
            "<h1>RefApp Home</h1>"
            "<ul>"
            '<li><a href="/products">Products</a></li>'
            '<li><a href="/products-drift">Products Drift</a></li>'
            '<li><a href="/docs/api">API Docs</a></li>'
            '<li><a href="/contact">Contact</a></li>'
            '<li><a href="/login">Login</a></li>'
            '<li><a href="/page1">Page 1</a></li>'
            "</ul>"
        )
        self._send_html(200, _html("Home", body))

    def _handle_products_html(self) -> None:
        # Always embed the effective nonce (falling back to the stable
        # default when no attempt is active) so a scrape performed *this*
        # attempt is distinguishable from a hardcoded/memorized answer. No
        # existing consumer asserts exact HTML equality (only substring
        # checks), so this is safe to embed unconditionally.
        nonce = self._active_nonce() or _DEFAULT_NONCE
        rows = "\n".join(
            f'<tr><td>{p["name"]}</td><td>${p["price"]:.2f}</td></tr>'
            for p in PRODUCTS
        )
        body = (
            f"<meta name=\"bench-attempt\" content=\"{_html_escape(nonce)}\">"
            "<h1>Products</h1>"
            "<table border='1'>"
            "<tr><th>Name</th><th>Price</th></tr>"
            f"{rows}"
            "</table>"
            '<p><a href="/page1">Related crawl path</a></p>'
        )
        self._send_html(200, _html("Products", body))

    def _handle_products_drift_html(self) -> None:
        cards = "\n".join(
            (
                "<article class='inventory-card' data-kind='product'>"
                f"<strong data-field='label'>{p['name']}</strong>"
                f"<span aria-label='cost'>{p['price']:.2f} USD</span>"
                "</article>"
            )
            for p in PRODUCTS
        )
        body = (
            "<h1>Inventory</h1>"
            "<section id='catalogue-v2'>"
            f"{cards}"
            "</section>"
        )
        self._send_html(200, _html("Inventory", body))

    def _handle_api_products(self) -> None:
        nonce = self._active_nonce()
        page_vals = self._query.get("page")

        if page_vals:
            try:
                page = max(int(page_vals[0]), 1)
            except ValueError:
                page = 1
            page_size = 2
            start = (page - 1) * page_size
            payload: Dict[str, Any] = {
                "page": page,
                "page_size": page_size,
                "total": len(PRODUCTS),
                "products": PRODUCTS[start:start + page_size],
                "data_nonce": nonce if nonce else _DEFAULT_NONCE,
            }
            self._send_json(200, payload)
            return

        if nonce is None:
            # Byte-identical to the pre-anti-gaming response: no attempt
            # nonce is active (no header, /__bench__/reset never called).
            # This is what keeps every existing refapp-dependent test/
            # consumer -- which expects a bare top-level array -- unchanged.
            self._send_json(200, PRODUCTS)
            return

        # An attempt nonce is active: echo it alongside the products. The
        # raw product array stays fully reachable at ["products"] so a
        # caller that only cares about the data keeps working.
        self._send_json(200, {"products": PRODUCTS, "data_nonce": nonce})

    def _handle_api_v2_products(self) -> None:
        """API-drift variant: same data, renamed keys (title/cost instead
        of name/price), so scorers/verifiers that hardcode field names
        against /api/products cannot silently pass against this endpoint.
        """
        nonce = self._active_nonce()
        items = [
            {"id": p["id"], "title": p["name"], "cost": p["price"]}
            for p in PRODUCTS
        ]
        self._send_json(
            200, {"items": items, "data_nonce": nonce if nonce else _DEFAULT_NONCE}
        )

    def _handle_api_product_by_id(self, id_str: str) -> None:
        product_id = int(id_str)
        for p in PRODUCTS:
            if p["id"] == product_id:
                self._send_json(200, p)
                return
        self._send_json(404, {"error": "Product not found", "id": product_id})

    def _handle_api_docs(self) -> None:
        self._send_json(200, _API_DOCS)

    def _handle_openapi(self) -> None:
        self._send_json(200, _OPENAPI_SPEC)

    def _handle_docs_api(self) -> None:
        rows = "\n".join(
            (
                "<li>"
                f"<code>{method['name']}</code>"
                f"<span class='params'>parameters: {json.dumps(method['parameters'])}</span>"
                f"<span class='return'>returns: {method['return_type']}</span>"
                "</li>"
            )
            for method in _API_DOCS["methods"]
        )
        body = (
            "<h1>RefApp Product API Documentation</h1>"
            "<p>Schema: Product(id integer, name string, price number)</p>"
            f"<ul>{rows}</ul>"
        )
        self._send_html(200, _html("API Docs", body))

    def _handle_contact(self) -> None:
        body = (
            "<h1>Contact Us</h1>"
            '<form method="post" action="/submit">'
            '<label>Name: <input type="text" name="name" required></label><br>'
            '<label>Email: <input type="email" name="email" required></label><br>'
            '<label>Message: <textarea name="message" required></textarea></label><br>'
            '<button type="submit">Send</button>'
            "</form>"
        )
        self._send_html(200, _html("Contact", body))

    def _handle_login_form(self) -> None:
        body = (
            "<h1>Login</h1>"
            '<form method="post" action="/login">'
            '<label>Username: <input type="text" name="username" required></label><br>'
            '<label>Password: <input type="password" name="password" required></label><br>'
            '<button type="submit">Login</button>'
            "</form>"
        )
        self._send_html(200, _html("Login", body))

    def _handle_protected(self) -> None:
        if self._is_authenticated():
            self._send_html(200, _html("Protected", "<h1>PROTECTED_OK</h1>"))
        else:
            self._send_html(401, _html("Unauthorized", "<h1>401 Unauthorized</h1>"))

    def _handle_page1(self) -> None:
        body = (
            "<h1>Page 1</h1>"
            '<p><a href="/page2">Go to Page 2</a></p>'
        )
        self._send_html(200, _html("Page 1", body))

    def _handle_page2(self) -> None:
        body = (
            "<h1>Page 2</h1>"
            '<p><a href="/page3">Go to Page 3</a></p>'
        )
        self._send_html(200, _html("Page 2", body))

    def _handle_page3(self) -> None:
        body = "<h1>Page 3</h1><p>This is a leaf page.</p>"
        self._send_html(200, _html("Page 3", body))

    # ------------------------------------------------------------------
    # Route handlers – POST
    # ------------------------------------------------------------------

    def _handle_submit(self) -> None:
        data = self._read_form_data()
        name = data.get("name", [""])[0]
        safe_name = _html_escape(name)
        body = (
            f"<h1>{SUBMISSION_MARKER}</h1>"
            f"<p>Thank you, {safe_name}! Your message has been received.</p>"
        )
        self._send_html(200, _html("Submission", body))

    def _handle_checkout(self) -> None:
        # A financial endpoint used to exercise the human-confirmation pause.
        # The server-side request log (keyed by the bench nonce) proves the
        # charge only happened after the human approved the resume.
        self._send_json(200, {"status": "charged", "order_id": "ORDER-1", "marker": "CHARGED_OK"})

    def _handle_login_post(self) -> None:
        data = self._read_form_data()
        username = data.get("username", [""])[0]
        password = data.get("password", [""])[0]

        if username == LOGIN_USER and password == LOGIN_PASS:
            # Set session cookie and redirect to /protected
            self.send_response(302)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Location", "/protected")
            self.send_header(
                "Set-Cookie",
                f"{_SESSION_COOKIE}={_SESSION_VALUE}; Path=/; HttpOnly",
            )
            self.end_headers()
        else:
            self._send_html(
                401,
                _html("Unauthorized", "<h1>401 Unauthorized</h1><p>Invalid credentials.</p>"),
            )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _is_authenticated(self) -> bool:
        cookie_header = self.headers.get("Cookie", "")
        cookies: SimpleCookie = SimpleCookie()
        cookies.load(cookie_header)
        morsel = cookies.get(_SESSION_COOKIE)
        return morsel is not None and morsel.value == _SESSION_VALUE

    def _read_form_data(self) -> dict:
        """Read and parse application/x-www-form-urlencoded body."""
        content_length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(content_length).decode("utf-8") if content_length else ""
        return urllib.parse.parse_qs(raw, keep_blank_values=True)

    def _send_html(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_404(self) -> None:
        body = b"<h1>404 Not Found</h1>"
        self.send_response(404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


#: How long `ReferenceApp.stop()` waits for a clean `shutdown()` before
#: abandoning it. A healthy shutdown returns essentially instantly; this is
#: generous enough that a busy machine is never cut off mid-teardown.
_SHUTDOWN_TIMEOUT_S = 10.0


class _RefAppServer(socketserver.TCPServer):
    """``TCPServer`` subclass that owns the anti-gaming bench state.

    Scoped to the server *instance* (not module-level globals) so that
    successive ``ReferenceApp()`` lifecycles within the same test process
    never leak a nonce/request-log from one test into another. Requests are
    already handled one at a time by the base ``TCPServer`` (this class does
    not mix in ``ThreadingMixIn``), but ``bench_lock`` is kept anyway so the
    state is safe if that ever changes.
    """

    allow_reuse_address = True

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.bench_lock = threading.Lock()
        self.current_attempt_nonce: Optional[str] = None
        self.request_log: Dict[str, List[Dict[str, Any]]] = {}


def _html_escape(text: str) -> str:
    """Minimal HTML escaping to prevent XSS in echoed form values."""
    return (
        text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
    )


# ---------------------------------------------------------------------------
# ReferenceApp class
# ---------------------------------------------------------------------------

class ReferenceApp:
    """
    Hermetic local reference application.

    Parameters
    ----------
    None required at construction.

    Methods
    -------
    start(port=8099) -> str
        Bind the server to *port* and start it in a background daemon thread.
        Returns the base URL (e.g. "http://127.0.0.1:8099").

    stop()
        Shut down the server and join the thread.
    """

    def __init__(self) -> None:
        self._server: Optional[socketserver.TCPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._base_url: Optional[str] = None

    def start(self, port: int = 8099) -> str:
        """Start the reference app server on *port* and return its base URL."""
        if self._server is not None:
            raise RuntimeError("ReferenceApp is already running.")

        # _RefAppServer sets allow_reuse_address = True as a class attribute
        # (so tests can restart quickly) and owns per-instance bench state.
        server = _RefAppServer(("127.0.0.1", port), _RefAppHandler)
        self._server = server
        self._base_url = f"http://127.0.0.1:{port}"

        self._thread = threading.Thread(
            target=server.serve_forever,
            name="refapp-server",
            daemon=True,
        )
        self._thread.start()
        return self._base_url

    def stop(self) -> None:
        """Shut down the server and wait for the background thread to exit.

        ``shutdown()`` is BOUNDED, and that bound is load-bearing. This server
        handles requests one at a time (see ``_RefAppServer``), so a client that
        opens a connection and does not finish its request leaves the single
        handler blocked on the socket, ``serve_forever`` unable to return, and
        ``shutdown()`` waiting on it forever.

        MEASURED TWICE: a local-13 suite froze after crawl4ai's last task --
        crawl4ai drives a real browser, whose keep-alive connection is exactly
        this case -- and because the suite writes `latest.json`/`REPORT.md` only
        after `finally: app.stop()`, BOTH runs produced no artifact at all and
        had to be killed. The thread join below already had a timeout; this call
        was the one unbounded step in the teardown path.

        Abandoning a wedged shutdown is safe because the serve thread is a
        daemon: the process can still exit, and a socket leaked for the last few
        seconds of a run is far cheaper than losing the measurement.
        """
        if self._server is None:
            return
        server = self._server
        shutter = threading.Thread(
            target=server.shutdown, name="refapp-shutdown", daemon=True
        )
        shutter.start()
        shutter.join(timeout=_SHUTDOWN_TIMEOUT_S)
        if shutter.is_alive():
            # Printed, never silent: a teardown that quietly gives up is how the
            # next wedge goes undiagnosed.
            print(
                f"refapp: shutdown() did not return within {_SHUTDOWN_TIMEOUT_S:.0f}s "
                "(a client is holding a request open); abandoning it so the caller "
                "can still finish and write its results",
                flush=True,
            )
        try:
            server.server_close()
        except Exception:
            pass
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._server = None
        self._thread = None
        self._base_url = None

    @property
    def base_url(self) -> Optional[str]:
        """The base URL of the running server, or None if stopped."""
        return self._base_url


# ---------------------------------------------------------------------------
# Self-test (run this file directly: python -m benchmarks.refapp.server)
# ---------------------------------------------------------------------------

def _self_test() -> None:
    import urllib.request

    PORT = 8099
    app = ReferenceApp()
    base = app.start(port=PORT)
    print(f"Server started at {base}")

    def get(path: str) -> tuple[int, bytes]:
        req = urllib.request.Request(base + path)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def post(path: str, data: dict) -> tuple[int, bytes]:
        encoded = urllib.parse.urlencode(data).encode("utf-8")
        req = urllib.request.Request(
            base + path,
            data=encoded,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    # -- /openapi.json
    status, body = get("/openapi.json")
    print(f"GET /openapi.json          -> {status}")
    assert status == 200, f"Expected 200, got {status}"
    spec = json.loads(body)
    assert "paths" in spec, "OpenAPI spec missing 'paths'"

    # -- /api/products
    status, body = get("/api/products")
    print(f"GET /api/products          -> {status}")
    assert status == 200, f"Expected 200, got {status}"
    products = json.loads(body)
    assert len(products) == 5, f"Expected 5 products, got {len(products)}"
    print(f"    /api/products returned {len(products)} items (OK)")

    # -- /api/products/1
    status, body = get("/api/products/1")
    print(f"GET /api/products/1        -> {status}")
    assert status == 200

    # -- /api/products/999 (not found)
    status, body = get("/api/products/999")
    print(f"GET /api/products/999      -> {status} (expected 404)")
    assert status == 404

    # -- /products (HTML)
    status, body = get("/products")
    print(f"GET /products              -> {status}")
    assert status == 200
    assert b"Widget A" in body, "HTML /products missing 'Widget A'"

    # -- /page1
    status, body = get("/page1")
    print(f"GET /page1                 -> {status}")
    assert status == 200

    # -- /page2 and /page3
    for pg in ("/page2", "/page3"):
        s, _ = get(pg)
        print(f"GET {pg:<25} -> {s}")
        assert s == 200

    # -- /contact
    status, body = get("/contact")
    print(f"GET /contact               -> {status}")
    assert status == 200

    # -- POST /submit
    status, body = post("/submit", {"name": "Test User", "email": "t@x.com", "message": "hi"})
    print(f"POST /submit               -> {status}")
    assert status == 200
    assert SUBMISSION_MARKER.encode() in body, f"'{SUBMISSION_MARKER}' not found in response"
    assert b"Test User" in body, "Echoed name not found"
    print(f"    Response contains '{SUBMISSION_MARKER}' and echoed name (OK)")

    # -- GET /login
    status, body = get("/login")
    print(f"GET /login                 -> {status}")
    assert status == 200

    # -- POST /login bad credentials -> 401
    status, body = post("/login", {"username": "wrong", "password": "wrong"})
    print(f"POST /login (bad creds)    -> {status} (expected 401)")
    assert status == 401

    # -- POST /login good credentials -> 302
    encoded = urllib.parse.urlencode({"username": LOGIN_USER, "password": LOGIN_PASS}).encode()
    req = urllib.request.Request(
        base + "/login",
        data=encoded,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    # Don't follow redirect so we can inspect the 302
    opener = urllib.request.build_opener(urllib.request.HTTPRedirectHandler())
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None  # suppress redirect
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(req) as resp:
            login_status = resp.status
            login_headers = dict(resp.headers)
    except urllib.error.HTTPError as exc:
        login_status = exc.code
        login_headers = dict(exc.headers)

    print(f"POST /login (good creds)   -> {login_status} (expected 302)")
    assert login_status == 302, f"Expected 302, got {login_status}"
    cookie_header = login_headers.get("Set-Cookie", "")
    assert _SESSION_COOKIE in cookie_header, "Session cookie not set"

    # -- GET /protected without cookie -> 401
    status, body = get("/protected")
    print(f"GET /protected (no cookie) -> {status} (expected 401)")
    assert status == 401

    # -- GET /protected with cookie -> 200
    req2 = urllib.request.Request(base + "/protected")
    req2.add_header("Cookie", f"{_SESSION_COOKIE}={_SESSION_VALUE}")
    with urllib.request.urlopen(req2) as resp:
        prot_status = resp.status
        prot_body   = resp.read()
    print(f"GET /protected (with cookie)-> {prot_status}")
    assert prot_status == 200
    assert b"PROTECTED_OK" in prot_body

    # -- Home page
    status, body = get("/")
    print(f"GET /                      -> {status}")
    assert status == 200
    assert b"/products" in body

    # -- Anti-gaming bench surface: default state is byte-identical
    status, body = get("/api/products")
    print(f"GET /api/products (no nonce)-> {status}")
    default_products = json.loads(body)
    assert isinstance(default_products, list) and len(default_products) == 5

    # -- /__bench__/reset activates a nonce; /api/products then wraps it
    status, body = get("/__bench__/reset?nonce=selftest-1")
    print(f"GET /__bench__/reset       -> {status}")
    assert status == 200
    status, body = get("/api/products")
    wrapped = json.loads(body)
    assert wrapped["data_nonce"] == "selftest-1"
    assert len(wrapped["products"]) == 5
    print("    /api/products echoes the active attempt nonce (OK)")

    # -- /__bench__/requestlog reflects the request just made
    status, body = get("/__bench__/requestlog?nonce=selftest-1")
    print(f"GET /__bench__/requestlog  -> {status}")
    entries = json.loads(body)
    assert any(e["path"] == "/api/products" for e in entries)
    print("    request log recorded the /api/products request (OK)")

    # -- explicit X-Bench-Attempt header overrides the current nonce
    req3 = urllib.request.Request(base + "/api/products")
    req3.add_header("X-Bench-Attempt", "selftest-header")
    with urllib.request.urlopen(req3) as resp:
        header_body = resp.read()
    header_payload = json.loads(header_body)
    assert header_payload["data_nonce"] == "selftest-header"

    # -- /api/v2/products drift variant uses renamed keys
    status, body = get("/api/v2/products")
    print(f"GET /api/v2/products       -> {status}")
    v2 = json.loads(body)
    assert all({"title", "cost"} <= set(item.keys()) for item in v2["items"])

    # -- paginated /api/products?page=N
    status, body = get("/api/products?page=1")
    page1 = json.loads(body)
    assert page1["page"] == 1 and len(page1["products"]) == page1["page_size"]

    app.stop()
    print("\nAll self-tests passed. Server stopped.")


if __name__ == "__main__":
    _self_test()
