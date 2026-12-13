"""Task 11: authenticated Streamable HTTP for hydra_aci.mcp_http_server.

``MCPHTTPHandler._request_authenticated()`` is called from
do_POST/do_GET/do_DELETE. With no ``HYDRA_MCP_HTTP_TOKEN`` configured
(the default), it always returns True -- today's Origin-allowlist-only
behavior (including loopback dev-mode) is unchanged. With a token configured,
a caller that presents an ``Authorization`` header must match
``Bearer <token>`` exactly (even a loopback caller), while a caller with no
``Authorization`` header at all is let through only if it is a genuine
loopback caller.
"""

import contextlib
import json
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace

from hydra_aci.mcp_http_server import MCPHTTPHandler, create_mcp_http_server


class _NoHeaders:
    """Stand-in for ``self.headers`` that never yields an Authorization value."""

    def get(self, _name, default=None):
        return default


class FakeEngine:
    def __init__(self):
        self.protocol_version = "2025-11-25"

    async def process_request(self, request):
        return [{"jsonrpc": "2.0", "id": request.get("id"), "result": {}}]

    async def shutdown(self):
        pass

    def poll_tool_catalog_events(self, after_revision=0):
        return []


@contextlib.contextmanager
def running_server(**kwargs):
    server = create_mcp_http_server(("127.0.0.1", 0), engine=FakeEngine(), **kwargs)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/mcp", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def post_json(url, payload, headers=None):
    request_headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    request_headers.update(headers or {})
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers=request_headers, method="POST")
    return urllib.request.urlopen(request, timeout=5)


def test_request_authenticated_stub_always_allows_today():
    """Wave-0 contract: the seam exists and preserves current behavior."""
    handler = MCPHTTPHandler.__new__(MCPHTTPHandler)
    assert handler._request_authenticated() is True


def test_non_loopback_request_without_bearer_token_is_rejected(monkeypatch):
    """A caller with no Authorization header and a non-loopback resolved
    address is rejected once a token is configured.

    This is exercised at the ``_request_authenticated`` unit level rather
    than over a real socket: any request that actually reaches this test
    process arrives over 127.0.0.1, so no HTTP round trip can genuinely
    simulate a remote caller. The unit call below fabricates a real
    non-loopback ``client_address`` (what the implementation actually reads)
    instead of the unreliable proxy of clearing ``allowed_origins`` (which
    only gates the Origin header, is already empty by default, and does not
    change the resolved address).
    """
    monkeypatch.setenv("HYDRA_MCP_HTTP_TOKEN", "s3cr3t")
    handler = MCPHTTPHandler.__new__(MCPHTTPHandler)
    handler.server = SimpleNamespace(http_token=None)
    handler.headers = _NoHeaders()
    handler.client_address = ("203.0.113.5", 51000)
    assert handler._request_authenticated() is False


def test_correct_bearer_token_is_accepted(monkeypatch):
    monkeypatch.setenv("HYDRA_MCP_HTTP_TOKEN", "s3cr3t")
    with running_server() as (url, server):
        response = post_json(
            url,
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": "Bearer s3cr3t"},
        )
        assert response.status == 200


def test_wrong_bearer_token_is_rejected(monkeypatch):
    monkeypatch.setenv("HYDRA_MCP_HTTP_TOKEN", "s3cr3t")
    with running_server() as (url, server):
        try:
            post_json(
                url,
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={"Authorization": "Bearer wrong-token"},
            )
        except urllib.error.HTTPError as exc:
            assert exc.code == 401
        else:
            raise AssertionError("expected HTTP 401 for an incorrect bearer token")


def test_loopback_dev_mode_still_works_without_a_token_by_default(monkeypatch):
    """HARD CONSTRAINT: loopback dev-mode must keep working by default even
    when HYDRA_MCP_HTTP_TOKEN is unset, matching the 14 existing
    test_mcp_http_server.py tests that POST to 127.0.0.1 with no auth
    header."""
    monkeypatch.delenv("HYDRA_MCP_HTTP_TOKEN", raising=False)
    with running_server() as (url, server):
        response = post_json(url, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert response.status == 200


def test_token_configured_but_loopback_request_still_allowed_without_header(monkeypatch):
    """Even with a token configured, a genuinely loopback request should not
    be locked out, per the hard constraint to keep loopback dev-mode
    working by default."""
    monkeypatch.setenv("HYDRA_MCP_HTTP_TOKEN", "s3cr3t")
    with running_server() as (url, server):
        response = post_json(url, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert response.status == 200
