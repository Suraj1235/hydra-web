"""Tests for the refapp anti-gaming bench surface (Track C, Agent A).

benchmarks/harness/tasks.py scorers only look at what an adapter *claims* to
have returned, and the ground-truth constants they compare against
(PRODUCTS, CRAWL_PAGE_COUNT, SUBMISSION_MARKER, ...) are directly importable
from benchmarks/refapp/server.py. That means a literal string containing the
known answer passes those scorers having made zero HTTP calls
(tests/benchmarks/test_cheating_stub_scores_zero.py pins this down).

This module tests the server-side surface that makes that exploit provable:
a per-attempt nonce the harness activates via ``/__bench__/reset`` (no
adapter changes required, since attempts already run sequentially), an
explicit ``X-Bench-Attempt`` header for callers that *can* set headers, a
per-nonce request log, and per-attempt-observable endpoints
(``/products``, ``/api/products``) that echo the *active* nonce so a
hardcoded/imported answer -- which was never fetched under this attempt --
cannot echo it.

Wiring an independent verifier that *consumes* this surface
(RequestLogVerifier / NonceEchoVerifier in benchmarks/harness/verifiers.py)
is a later Track C wave/agent's job; this file only proves the server-side
surface itself is correct.
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request

import pytest

from benchmarks.refapp.server import PRODUCTS, ReferenceApp, _RefAppHandler


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@pytest.fixture
def refapp():
    app = ReferenceApp()
    base_url = app.start(port=_free_port())
    try:
        yield base_url
    finally:
        app.stop()


def _get(base_url: str, path: str, headers: dict | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(base_url + path, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _reset(base_url: str, nonce: str) -> None:
    status, _ = _get(base_url, f"/__bench__/reset?nonce={nonce}")
    assert status == 200


def _requestlog(base_url: str, nonce: str) -> list:
    status, body = _get(base_url, f"/__bench__/requestlog?nonce={nonce}")
    assert status == 200
    return json.loads(body)


# ---------------------------------------------------------------------------
# Default state: byte-identical to pre-anti-gaming behavior
# ---------------------------------------------------------------------------


def test_default_state_api_products_is_bare_array(refapp):
    """No reset() has been called and no header was sent: /api/products must
    stay a plain top-level array (existing consumers -- including the
    OpenAPI-declared schema and hydra_aci's replay-equivalence verifier --
    depend on this shape and are out of this track's scope to change).
    """
    status, body = _get(refapp, "/api/products")
    assert status == 200
    products = json.loads(body)
    assert isinstance(products, list)
    assert len(products) == 5
    assert products == PRODUCTS


def test_default_state_products_html_still_contains_product_names(refapp):
    status, body = _get(refapp, "/products")
    assert status == 200
    assert b"Widget A" in body


# ---------------------------------------------------------------------------
# Per-attempt nonce: server-side "current attempt" mechanism
# ---------------------------------------------------------------------------


def test_reset_activates_a_nonce_and_api_products_echoes_it(refapp):
    _reset(refapp, "attempt-1")

    status, body = _get(refapp, "/api/products")
    assert status == 200
    payload = json.loads(body)
    assert payload["data_nonce"] == "attempt-1"
    # Raw product array stays reachable so existing data consumers work.
    assert payload["products"] == PRODUCTS


def test_reset_activates_a_nonce_and_products_html_embeds_it(refapp):
    _reset(refapp, "attempt-html-1")

    status, body = _get(refapp, "/products")
    assert status == 200
    assert b'content="attempt-html-1"' in body


def test_different_attempts_get_different_echoed_nonces(refapp):
    _reset(refapp, "attempt-a")
    _, body_a = _get(refapp, "/api/products")
    _reset(refapp, "attempt-b")
    _, body_b = _get(refapp, "/api/products")

    assert json.loads(body_a)["data_nonce"] == "attempt-a"
    assert json.loads(body_b)["data_nonce"] == "attempt-b"


def test_a_hardcoded_answer_cannot_echo_the_current_attempt_nonce(refapp):
    """Pins down the actual anti-gaming property: a literal string built
    from the ground-truth product names (exactly the cheating-stub exploit
    in test_cheating_stub_scores_zero.py) never contains the live nonce,
    because it was never fetched under this attempt.
    """
    _reset(refapp, "attempt-unforgeable")
    cheating_result = " ".join(p["name"] for p in PRODUCTS)  # zero HTTP calls

    assert "attempt-unforgeable" not in cheating_result

    # Whereas a real fetch under this attempt does carry it.
    _, body = _get(refapp, "/api/products")
    assert json.loads(body)["data_nonce"] == "attempt-unforgeable"


# ---------------------------------------------------------------------------
# Explicit X-Bench-Attempt header (the robust per-request variant)
# ---------------------------------------------------------------------------


def test_explicit_header_overrides_the_current_attempt_nonce(refapp):
    _reset(refapp, "server-side-current")

    status, body = _get(
        refapp, "/api/products", headers={"X-Bench-Attempt": "header-wins"}
    )
    assert status == 200
    assert json.loads(body)["data_nonce"] == "header-wins"


def test_explicit_header_works_even_with_no_prior_reset(refapp):
    status, body = _get(
        refapp, "/api/products", headers={"X-Bench-Attempt": "no-reset-needed"}
    )
    assert status == 200
    assert json.loads(body)["data_nonce"] == "no-reset-needed"


# ---------------------------------------------------------------------------
# Request log
# ---------------------------------------------------------------------------


def test_request_carrying_header_appears_in_that_nonces_requestlog(refapp):
    _get(refapp, "/api/products", headers={"X-Bench-Attempt": "logged-attempt"})

    entries = _requestlog(refapp, "logged-attempt")
    assert any(
        e["method"] == "GET" and e["path"] == "/api/products" for e in entries
    )


def test_reset_clears_that_nonces_log(refapp):
    _reset(refapp, "clear-me")
    _get(refapp, "/api/products")
    assert _requestlog(refapp, "clear-me") != []

    _reset(refapp, "clear-me")  # re-reset the same nonce
    assert _requestlog(refapp, "clear-me") == []


def test_resetting_one_nonce_does_not_clear_a_different_nonces_log(refapp):
    _reset(refapp, "keep-me")
    _get(refapp, "/api/products", headers={"X-Bench-Attempt": "keep-me"})
    assert _requestlog(refapp, "keep-me") != []

    _reset(refapp, "someone-else")
    _get(refapp, "/page1", headers={"X-Bench-Attempt": "someone-else"})

    assert _requestlog(refapp, "keep-me") != []
    assert _requestlog(refapp, "someone-else") != []


def test_requestlog_for_unknown_nonce_is_empty(refapp):
    assert _requestlog(refapp, "never-seen-nonce") == []


def test_bench_endpoints_require_a_nonce_query_param(refapp):
    status, _ = _get(refapp, "/__bench__/reset")
    assert status == 400
    status, _ = _get(refapp, "/__bench__/requestlog")
    assert status == 400


# ---------------------------------------------------------------------------
# Loopback-only guard
# ---------------------------------------------------------------------------


def test_bench_meta_endpoints_reject_non_loopback_clients():
    class _FakeSelf:
        client_address = ("203.0.113.5", 12345)

    assert _RefAppHandler._is_loopback_client(_FakeSelf()) is False


def test_bench_meta_endpoints_accept_loopback_clients():
    class _FakeSelf:
        client_address = ("127.0.0.1", 12345)

    assert _RefAppHandler._is_loopback_client(_FakeSelf()) is True


# ---------------------------------------------------------------------------
# Richer verifiable surfaces
# ---------------------------------------------------------------------------


def test_paginated_products_endpoint(refapp):
    status, body = _get(refapp, "/api/products?page=1")
    assert status == 200
    page1 = json.loads(body)
    assert page1["page"] == 1
    assert page1["total"] == 5
    assert page1["products"] == PRODUCTS[: page1["page_size"]]

    status, body = _get(refapp, "/api/products?page=2")
    page2 = json.loads(body)
    assert page2["products"] == PRODUCTS[page1["page_size"]: page1["page_size"] * 2]


def test_api_v2_products_drift_variant_renames_keys(refapp):
    status, body = _get(refapp, "/api/v2/products")
    assert status == 200
    payload = json.loads(body)
    for item, product in zip(payload["items"], PRODUCTS):
        assert item["title"] == product["name"]
        assert item["cost"] == product["price"]
        # Old field names must NOT be present -- this is what makes it a
        # genuine drift fixture rather than just an alias.
        assert "name" not in item
        assert "price" not in item


def test_protected_endpoint_still_requires_session_cookie(refapp):
    status, body = _get(refapp, "/protected")
    assert status == 401


# ---------------------------------------------------------------------------
# No cross-instance state leakage
# ---------------------------------------------------------------------------


def test_fresh_reference_app_instance_does_not_inherit_a_prior_instances_nonce():
    app1 = ReferenceApp()
    base1 = app1.start(port=_free_port())
    try:
        _reset(base1, "leaked-if-global")
        status, body = _get(base1, "/api/products")
        assert json.loads(body)["data_nonce"] == "leaked-if-global"
    finally:
        app1.stop()

    app2 = ReferenceApp()
    base2 = app2.start(port=_free_port())
    try:
        status, body = _get(base2, "/api/products")
        products = json.loads(body)
        assert isinstance(products, list) and len(products) == 5
    finally:
        app2.stop()
