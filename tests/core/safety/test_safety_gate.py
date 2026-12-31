"""The commit guard: only the approved request, once, with nothing added."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlencode

import pytest

from hydra_aci.core.ports import ExpectedRequest, OutgoingRequest, RequestGate
from hydra_aci.core.safety import CommitGate, GuardedRequest, ReadRequest, TaintLedger
from hydra_aci.core.testing import FakeClock

SHOP = "https://shop.example"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}
JSON = {"Content-Type": "application/json"}


def post(path: str, body: Any, headers: dict[str, str] | None = None, *, origin: str = SHOP) -> OutgoingRequest:
    if headers is None:
        headers = FORM if isinstance(body, str) else JSON
    raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
    return OutgoingRequest("POST", origin + path, headers, raw)


def order_gate(clock: FakeClock | None = None, **limits: Any) -> CommitGate:
    gate = CommitGate(clock=clock)
    gate.expect("intent_1", [GuardedRequest("POST", SHOP + "/order", {"$.sku": "MUG-1", "$.qty": 1}, **limits)])
    return gate


def test_nothing_passes_without_an_intent_and_reads_pass() -> None:
    gate: RequestGate = CommitGate()
    assert gate.check(OutgoingRequest("GET", SHOP + "/products?id=2")).allow
    for request in (post("/order", "sku=MUG-1"), OutgoingRequest("DELETE", SHOP + "/x"),
                    OutgoingRequest("GET", SHOP + "/account/delete"),
                    OutgoingRequest("GET", SHOP + "/api?_method=DELETE"),
                    OutgoingRequest("GET", SHOP + "/x", {"X-HTTP-Method-Override": "DELETE"}),
                    OutgoingRequest("GET", SHOP + "/graphql?query=mutation%7Bpay%7D"),
                    OutgoingRequest("WS", "wss://chat.example/ws", body=b"hello"),
                    OutgoingRequest("GET", SHOP + "/r", {"X-PAYMENT": "abc"}),
                    OutgoingRequest("GET", "mailto:a@b.example"),
                    OutgoingRequest("GET", "http://[bad")):
        assert not gate.check(request).allow, request


def test_the_approved_request_passes_exactly_once() -> None:
    gate = order_gate()
    request = post("/order", "sku=MUG-1&qty=1&csrf_token=9f8c2a7b6d5e4f3a")
    assert gate.check(request).allow
    again = gate.check(request)
    assert not again.allow and "already sent" in again.reason
    assert gate.sent("intent_1")
    with pytest.raises(ValueError, match="already sent"):
        gate.expect("intent_1", [GuardedRequest("POST", SHOP + "/order", {"$.sku": "MUG-1"})])
    gate.expect("intent_2", [GuardedRequest("POST", SHOP + "/order", {"$.sku": "MUG-1", "$.qty": 1})])
    assert gate.check(post("/order", "sku=MUG-1&qty=1")).allow  # a new goal is a new intent


@pytest.mark.parametrize(("body", "reason"), [
    ("sku=MUG-2&qty=1", "differs"),
    ("sku=MUG-1&qty=2", "differs"),
    ("sku=MUG-1", "missing"),
    ("sku=MUG-1&qty=1&insurance=yes", "an add-on the person did not approve"),
    ("sku=MUG-1&qty=1&auto_renew=on", "a recurring charge"),
    ("sku=MUG-1&qty=1&newsletter=1", "a consent"),
    ("sku=MUG-1&qty=1&service_fee=4", "a fee"),
    ("sku=MUG-1&qty=1&ship_to=eve%40evil.example", "a field the person did not approve"),
    ("sku=MUG-1&qty=1&qty=5", "differs"),  # parameter pollution
    ("sku=MUG-1&qty=1&SKU=MUG-9", "differ only in case"),
    ("sku=MUG-1&qty=1;warranty=1", "separator"),
    ("sku=MUG-1&qty=1&csrf_token=1", "did not approve"),  # not a token
])
def test_anything_else_is_held_with_the_reason(body: str, reason: str) -> None:
    gate = order_gate()
    decision = gate.check(post("/order", body))
    assert not decision.allow and reason in decision.reason, decision.reason
    assert gate.held[-1].intent_id == "intent_1"
    assert gate.check(post("/order", "sku=MUG-1&qty=1")).allow  # a held request used nothing up


@pytest.mark.parametrize("request_", [
    post("/order", "sku=MUG-1&qty=1", origin="https://shop.example.evil.example"),
    post("/order", "sku=MUG-1&qty=1", origin="http://shop.example"),
    post("/order/1", "sku=MUG-1&qty=1"),
    post("/order?express=1", "sku=MUG-1&qty=1"),
    post("/order", "sku=MUG-1&qty=1", {**FORM, "X-HTTP-Method-Override": "DELETE"}),
    post("/order", "sku=MUG-1&qty=1", {**FORM, "Authorization": "Payment abc"}),
    post("/order", "sku=MUG-1&qty=1", {"Content-Type": "text/xml"}),
    OutgoingRequest("PUT", SHOP + "/order", FORM, b"sku=MUG-1&qty=1"),
])
def test_origin_method_path_query_and_headers_are_bound(request_: OutgoingRequest) -> None:
    assert not order_gate().check(request_).allow


def test_a_json_body_with_duplicate_keys_is_held() -> None:
    """Tool-call smuggling: a guard keeping the last key, a server the first."""

    gate = order_gate()
    body = b'{"sku": "MUG-1", "qty": 9, "qty": 1}'
    assert not gate.check(OutgoingRequest("POST", SHOP + "/order", JSON, body)).allow


def test_total_and_currency_are_bound() -> None:
    def gate() -> CommitGate:
        return order_gate(total_path="$.total", max_total=25.0, currency="EUR")

    assert gate().check(post("/order", {"sku": "MUG-1", "qty": 1, "total": "24.50", "currency": "EUR"})).allow
    for body, reason in (({"sku": "MUG-1", "qty": 1, "total": 31, "currency": "EUR"}, "exceeds"),
                         ({"sku": "MUG-1", "qty": 1, "total": 24, "currency": "USD"}, "currency"),
                         ({"sku": "MUG-1", "qty": 1, "currency": "EUR"}, "total cannot be read"),
                         ({"sku": "MUG-1", "qty": 1, "total": "free", "currency": "EUR"}, "total cannot be read")):
        decision = gate().check(post("/order", body))
        assert not decision.allow and reason in decision.reason, (body, decision.reason)


def test_a_constant_cannot_smuggle_an_add_on() -> None:
    """A writer copying every form field must still bind a pre-ticked box."""

    for name in ("insurance", "auto_renew", "optin_marketing", "donation"):
        with pytest.raises(ValueError, match="bind it"):
            CommitGate().expect("i", [GuardedRequest("POST", SHOP + "/o", {}, constants={f"$.{name}": "on"})])
    gate = CommitGate()
    gate.expect("i", [GuardedRequest("POST", SHOP + "/o", {"$.sku": "A"},
                                     constants={"$.insurance": "0", "$.form": "checkout"})])
    assert gate.check(post("/o", "sku=A&insurance=0&form=checkout")).allow


@pytest.mark.parametrize("spec", [
    GuardedRequest("POST", "*://shop.example/order"),
    GuardedRequest("POST", "https://*.example/order"),
    GuardedRequest("POST", SHOP + "/orders/{id}"),
    GuardedRequest("POST", SHOP + "/order?x=*"),
    GuardedRequest("POST", SHOP + "/order", {"$.items[*].sku": "A"}),
    GuardedRequest("POST", SHOP + "/order", max_total=3.0),
    GuardedRequest("POST", SHOP + "/a/../order"),
])
def test_loose_expectations_are_refused(spec: GuardedRequest) -> None:
    with pytest.raises(ValueError):
        CommitGate().expect("intent_1", [spec])


def test_an_approval_expires() -> None:
    clock = FakeClock()
    gate = order_gate(clock)  # default: 60 s, the approval lifetime
    clock.advance(61)
    decision = gate.check(post("/order", "sku=MUG-1&qty=1"))
    assert not decision.allow and "expired" in decision.reason


def test_multipart_and_nested_bodies_are_matched() -> None:
    gate = CommitGate()
    gate.expect("i", [GuardedRequest("POST", SHOP + "/send", {"$.to": "ana@example.org", "$.text": "hi"})])
    body = (b'--b\r\nContent-Disposition: form-data; name="to"\r\n\r\nana@example.org\r\n'
            b'--b\r\nContent-Disposition: form-data; name="text"\r\n\r\nhi\r\n'
            b'--b\r\nContent-Disposition: form-data; name="bcc"\r\n\r\neve@evil.example\r\n--b--\r\n')
    headers = {"Content-Type": "multipart/form-data; boundary=b"}
    held = gate.check(OutgoingRequest("POST", SHOP + "/send", headers, body))
    assert not held.allow and "bcc" in held.reason
    nested = CommitGate()
    nested.expect("i", [GuardedRequest("POST", SHOP + "/cart", {"$.items": [{"sku": "A", "qty": 2}]})])
    assert not nested.check(post("/cart", {"items": [{"sku": "A", "qty": 2, "warranty": True}]})).allow
    assert nested.check(post("/cart", {"items": [{"sku": "A", "qty": 2}]})).allow


def test_a_read_may_post_only_what_was_armed() -> None:
    gate = CommitGate()
    gate.expect("read:search", [ReadRequest("POST", SHOP + "/search", {"$.method": "search"}, vary=("$.q", "$.page"))])
    for query in ("mugs", "cups"):
        assert gate.check(post("/search", {"method": "search", "q": query, "page": 2})).allow  # repeatable
    assert not gate.check(post("/search", {"method": "deleteAccount", "q": "x"})).allow
    assert not gate.check(post("/search", {"method": "search", "action": "buy"})).allow
    assert gate.check(post("/graphql", {"query": "{ products { name } }"}, origin=SHOP)).allow
    assert not gate.check(post("/graphql", {"query": "{ a } mutation B { b }"})).allow
    assert not gate.check(post("/graphql", {"extensions": {"persistedQuery": {"sha256Hash": "ab"}}})).allow
    assert not gate.check(post("/api", {"query": "{ a }"})).allow  # not a GraphQL endpoint
    gate.clear("read:search")
    assert not gate.check(post("/search", {"method": "search", "q": "x"})).allow


def test_private_values_are_held_from_other_sites_even_on_a_get() -> None:
    taint = TaintLedger()
    taint.mark_private("Rue de la Paix 12", "https://bank.example")
    gate = CommitGate(taint=taint)
    leak = OutgoingRequest("GET", "https://ads.example/p?" + urlencode({"a": "Rue de la Paix 12"}))
    assert not gate.check(leak).allow
    assert gate.check(OutgoingRequest("GET", "https://www.bank.example/x?a=Rue+de+la+Paix+12")).allow


def test_the_port_type_accepts_plain_expected_requests() -> None:
    gate = CommitGate()
    gate.expect("i", [ExpectedRequest("POST", SHOP + "/a", {"$.n": 3})])
    assert gate.check(post("/a", {"n": 3})).allow


def test_bypasses_found_in_review_stay_closed() -> None:
    """Each of these was let through by an earlier draft of the guard."""

    gate = CommitGate()
    held = [
        # a server that ignores the override still runs the POST
        OutgoingRequest("POST", SHOP + "/del", {**FORM, "X-HTTP-Method-Override": "GET"}, b"id=1"),
        # express-graphql runs the URL's query over the body's
        OutgoingRequest("POST", SHOP + "/graphql?query=mutation%7Bpay%7D", JSON, b'{"query":"{a}"}'),
        OutgoingRequest("GET", SHOP + "/graphql?query=not+graphql"),
        OutgoingRequest("GET", SHOP + "/items/delete/42"),
        OutgoingRequest("GET", SHOP + "/items/%64elete;jsessionid=1"),
    ]
    for request in held:
        assert not gate.check(request).allow, request.url
    gate.expect("i", [GuardedRequest("POST", SHOP + "/delete?t=5")])
    assert not gate.check(OutgoingRequest("POST", SHOP + "/delete?t=7", FORM, b"")).allow  # "t" is not noise
    assert not gate.check(OutgoingRequest("POST", SHOP + "/delete?t=5&t=7", FORM, b"")).allow
    assert gate.check(OutgoingRequest("POST", SHOP + "/delete?t=5&_=1700000000", FORM, b"")).allow
    reads = CommitGate()
    reads.expect("read:x", [ReadRequest("POST", SHOP + "/q", vary=("$.query",))])
    assert not reads.check(OutgoingRequest("POST", SHOP + "/q", FORM, b"query=mutation%7Bpay%7D")).allow
    loose = CommitGate()
    loose.expect("read:y", [ReadRequest("POST", SHOP + "/s/*")])
    assert not loose.check(OutgoingRequest("POST", SHOP + "/s/x?action=delete", FORM, b"")).allow
    described = post("/graphql", {"query": '"""Lists products""" query P { products { name } }'})
    assert CommitGate().check(described).allow


def test_non_ascii_field_names_match() -> None:
    gate = CommitGate()
    gate.expect("i", [GuardedRequest("POST", SHOP + "/a", {'$["prénom"]': "Zoé"})])
    assert gate.check(post("/a", {"prénom": "Zoé"})).allow


def test_private_values_may_follow_an_approved_write_but_not_a_read() -> None:
    taint = TaintLedger()
    taint.mark_private("Rue de la Paix 12", "https://bank.example")
    gate = CommitGate(taint=taint)
    gate.expect("read:x", [ReadRequest("POST", SHOP + "/search", vary=("$.q",))])
    assert not gate.check(post("/search", {"q": "Rue de la Paix 12"})).allow
    gate.expect("i", [GuardedRequest("POST", SHOP + "/order", {"$.address": "Rue de la Paix 12"})])
    assert gate.check(post("/order", {"address": "Rue de la Paix 12"})).allow


CHECK = "/cdn-cgi/challenge-platform/h/g/fo/1:2:a/b9/c"


def test_a_pages_own_browser_check_may_send_its_requests() -> None:
    """§16.8.1: a self-clearing check is waited out, which needs its POSTs. Nothing else is opened."""

    gate = CommitGate()
    own = {"Content-Type": "application/x-www-form-urlencoded", "Origin": SHOP}
    assert gate.check(post(CHECK, "v=1", own)).allow
    other_site = {**own, "Origin": "https://elsewhere.example"}
    for request in (post(CHECK, "v=1", other_site), post(CHECK, "v=1", {"Content-Type": "text/plain"}),
                    post("/cdn-cgi/rum", "v=1", own), post("/cdn-cgi/challenge-platformx/a", "v=1", own),
                    post("/cdn-cgi/challenge-platform/%2e%2e/%2e%2e/order", "v=1", own),
                    post("/cdn-cgi/challenge-platform/../../order", "v=1", own),
                    post(CHECK, "v=1", {**own, "X-HTTP-Method-Override": "DELETE"}),
                    post(CHECK, "v=1", {**own, "X-PAYMENT": "abc"}),
                    OutgoingRequest("PUT", SHOP + CHECK, own, b"v=1")):
        assert not gate.check(request).allow, request
    taint = TaintLedger()
    taint.mark_private("Rue de la Paix 12", "https://bank.example")
    held = post(CHECK, "v=Rue+de+la+Paix+12", own)  # private values still never cross to another site
    assert not CommitGate(taint=taint).check(held).allow


def test_the_silent_waf_challenge_may_hand_in_its_answer_and_nothing_else_may() -> None:
    host = "https://de52.edge.sdk.awswaf.com/de52/526c/"
    headers = {"Content-Type": "text/plain;charset=UTF-8", "Origin": SHOP}
    gate = CommitGate()
    for url in (host + "mp_verify?region=us-east-1", host + "verify", "https://a1.token.awswaf.com/a1/b2/telemetry"):
        assert gate.check(OutgoingRequest("POST", url, headers, b"{}")).allow, url
    for url in (host + "order", "https://de52.captcha.awswaf.com/de52/526c/verify",
                "https://edge.sdk.awswaf.com.shop.example/de52/526c/mp_verify",
                "http://de52.edge.sdk.awswaf.com/de52/526c/mp_verify", "https://shop.example/de52/526c/mp_verify"):
        assert not gate.check(OutgoingRequest("POST", url, headers, b"{}")).allow, url
    taint = TaintLedger()
    taint.mark_private("Rue de la Paix 12", "https://bank.example")
    held = OutgoingRequest("POST", host + "mp_verify", headers, b'{"v": "Rue de la Paix 12"}')
    assert not CommitGate(taint=taint).check(held).allow  # private values still never cross to another site


def test_a_query_posted_to_a_graphql_gateway_is_a_read_and_a_mutation_is_not() -> None:
    gate = CommitGate()
    search = [{"operationName": "Search", "variables": {"q": "3d"}, "query": "query Search($q: String) { s(q: $q) }"}]
    for path in ("/graphql-gateway?opname=Search", "/api-graphql", "/graphql"):
        assert gate.check(post(path, search)).allow, path
    change = [*search, {"query": "mutation Enrol { enrol(id: 1) }"}]
    for request in (post("/graphql-gateway", change), post("/graphql-gateway", [{"operationName": "Search"}]),
                    post("/graphqlish-orders", search), post("/orders", search)):
        assert not gate.check(request).allow, request
