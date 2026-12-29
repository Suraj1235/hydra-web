"""L3 request templating: parameters, producers, derived tokens, bindings, safety."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote, urlsplit

import pytest

from hydra_aci.core.ports import CapturedRequest, ElementCandidate, FetchRequest, Snapshot
from hydra_aci.core.resolve.derived import PageSources, extract
from hydra_aci.core.resolve.template import TemplateContext, TrafficTemplater, skip_reason
from hydra_aci.core.schema import (DerivedValue, DescriptorState, ElementDescriptor, GraphQlBinding, HttpBinding,
                                   IdentityMode, PageState, PauseKind, SideEffect, SourcePolicy, Trust, Use,
                                   ValidationKind)
from resolve_support import LocalEgress

pytestmark = pytest.mark.asyncio


def captured(url: str, response: Any = None, *, method: str = "GET", body: Any = None, rid: str = "r1",
             headers: dict[str, str] | None = None, resource_type: str = "fetch", status: int = 200) -> CapturedRequest:
    sent = dict(headers or {})
    raw = None
    if body is not None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        sent.setdefault("Content-Type", "application/json")
    return CapturedRequest(
        id=rid, method=method, url=url, status=status, request_headers=sent, request_body=raw,
        response_headers={"content-type": "application/json"},
        response_body=None if response is None else json.dumps(response).encode(), resource_type=resource_type)


def rows(url: str, shown: list[dict[str, str]]) -> Snapshot:
    elements = tuple(
        ElementCandidate(handle=f"{i}-{name}", text=text, descriptor=ElementDescriptor(
            role="cell", name=text, row_key=str(i), attrs={"data-field": name}))
        for i, row in enumerate(shown) for name, text in row.items())
    return Snapshot(url=url, title="Find a flight", epoch=1, state=PageState.LOADED, elements=elements)


async def get_json(url: str) -> Any:
    response = await LocalEgress().fetch(FetchRequest(url))
    return json.loads(response.body), response.body


async def run_read(binding: HttpBinding, values: dict[str, str]) -> Any:
    """What the executor will do with a learned read: producers first, then the request."""

    filled = dict(values)
    for derived in binding.derived:
        url = derived.request.url
        for name, value in values.items():
            url = url.replace("{" + name + "}", quote(value))
        _, raw = await get_json(url)
        filled[derived.name] = extract(derived, PageSources(), response_body=raw)
    url = binding.url
    for name, value in filled.items():
        url = url.replace("{" + name + "}", quote(str(value)))
    data, _ = await get_json(url)
    return data


async def test_the_flight_search_compiles_and_works_for_values_it_never_saw(testbed: dict[str, str]) -> None:
    """SCH-65, LRN-39, the §15.2.2 chain: lookups become producers, cents bind to the shown price."""

    base = testbed["flights"]
    _, zur = await get_json(base + "api/airports?q=Zur")
    _, barc = await get_json(base + "api/airports?q=Barc")
    search_url = base + "api/search?from=ZRH&to=BCN&date=2027-02-19&adults=1"
    search, _ = await get_json(search_url)
    lookups = [captured(base + "api/airports?q=Zur", json.loads(zur), rid="r1"),
               captured(base + "api/airports?q=Barc", json.loads(barc), rid="r2")]
    shown = [{"number": r["flight"], "price": f"CHF {r['price_cents'] / 100:.2f}"} for r in search["results"]]
    inputs = {"origin": "Zurich", "destination": "Barcelona", "depart_on": "2027-02-19", "adults": 1}

    command = TrafficTemplater().template(
        captured(search_url, search, rid="r3"), snapshot=rows(base, shown), inputs=inputs,
        context=TemplateContext(earlier=tuple(lookups)))

    assert command is not None
    assert str(command.op_key).endswith("read search Flight") and command.trust is Trust.LEARNED
    assert command.validation.state is DescriptorState.CANDIDATE
    assert command.validation.kind is ValidationKind.LEARNED_READ
    assert [p.name for p in command.params] == ["origin", "destination", "depart_on", "adults"]
    assert all(p.source_policy is SourcePolicy.GOAL for p in command.params)
    binding = command.binding
    assert isinstance(binding, HttpBinding)
    assert "ZRH" not in binding.url and "BCN" not in binding.url and "2027" not in binding.url
    assert {d.origin for d in binding.derived} == {"response"}
    assert binding.derived[0].request.url.endswith("/api/airports?q={origin}")
    assert command.output.source_paths == ("$.results[*].flight", "$.results[*].price_cents")
    assert command.output.scale.factor == 100
    echo = command.expected.response
    assert echo.path == "$.date" and echo.predicate.ref.name == "depart_on"
    # it runs for values the run never typed
    replay = await run_read(binding, {"origin": "Geneva", "destination": "London", "depart_on": "2027-03-02",
                                      "adults": "2"})
    assert (replay["from"], replay["to"], replay["date"]) == ("GVA", "LHR", "2027-03-02") and replay["results"]


async def test_a_value_with_no_explanation_is_never_kept_as_a_constant() -> None:
    """SCH-09: Without the lookup that turned "Zurich" into ZRH, a constant would ignore the input: abstain."""

    request = captured("http://127.0.0.1:1/api/search?from=ZRH&date=2027-02-19", {"results": [{"id": 1}]})
    command, reason = TrafficTemplater().explain(request, snapshot=None,
                                                 inputs={"origin": "Zurich", "depart_on": "2027-02-19"})
    assert command is None and "origin" in reason


async def test_tokens_are_fetched_at_run_time_and_never_stored() -> None:
    """SCH-65: CSRF and public keys become derived values; an unfindable credential makes no command."""

    page = PageSources.from_html('<meta name="csrf-token" content="Zx91kQ7mWc3PtY0a8">',
                                 state={"__CONFIG__": {"searchKey": "pk_9f8e7d6c5b4a3f2e1d0c"}})
    request = captured("https://shop.example/api/search", {"items": [{"title": "Mug"}]}, method="POST",
                       body={"query": "mug"}, headers={"X-CSRF-Token": "Zx91kQ7mWc3PtY0a8",
                                                       "x-api-key": "pk_9f8e7d6c5b4a3f2e1d0c",
                                                       "x-request-id": "abc", "Referer": "https://shop.example/"})
    command = TrafficTemplater().template(request, snapshot=None, inputs={"query": "mug"},
                                          context=TemplateContext(sources=page))
    assert command is not None and command.side_effect is SideEffect.READ  # a posting search (LRN-14)
    derived = {d.name: d for d in command.binding.derived}
    assert command.binding.headers["X-CSRF-Token"] == "{X_CSRF_Token}"
    assert derived["X_CSRF_Token"] == DerivedValue(name="X_CSRF_Token", origin="meta", selector="csrf-token",
                                                   one_time=True)
    assert derived["x_api_key"].origin == "page_state" and derived["x_api_key"].selector == "$.__CONFIG__.searchKey"
    assert set(command.binding.headers) == {"X-CSRF-Token", "x-api-key"}
    stored = command.to_json().decode()
    assert "Zx91" not in stored and "pk_9f8" not in stored
    assert extract(derived["X_CSRF_Token"], page) == "Zx91kQ7mWc3PtY0a8"

    command, reason = TrafficTemplater().explain(request, snapshot=None, inputs={"query": "mug"})
    assert command is None and "cannot be fetched again" in reason


async def test_a_learned_write_is_never_a_read_and_pauses() -> None:
    """SCH-44: A POST that changes something is a write: person identity, learned-act validation, never read-used."""

    pay = captured("https://shop.example/api/checkout", {"order_id": "A-7781", "status": "paid"}, method="POST",
                   body={"cart_id": "c_81", "email": "maya@example.org"}, status=201)
    command = TrafficTemplater().template(pay, snapshot=None, inputs={})
    assert command is not None and command.side_effect is SideEffect.FINANCIAL
    assert command.pause.kind is PauseKind.FINANCIAL and command.identity is IdentityMode.PERSON_SESSION
    assert command.validation.kind is ValidationKind.LEARNED_ACT and not command.may_use(Use.READ)
    assert command.binding.body.template["email"] == "{email}"  # a personal value is never a constant
    assert command.redaction.sensitive_params == ("email",)
    assert "maya@example.org" not in command.to_json().decode()


async def test_graphql_queries_template_their_variables_and_mutations_stay_writes() -> None:
    """§12.1.1, §12.2: a mutation is never a read; inlined literal values abstain."""

    query = "query FindEvents($city: String) { events(city: $city) { title price } }"
    request = captured("https://t.example/graphql", {"data": {"events": [{"title": "Jazz", "price": 30}]}},
                       method="POST", body={"query": query, "variables": {"city": "Basel"},
                                            "operationName": "FindEvents"})
    command = TrafficTemplater().template(request, snapshot=None, inputs={"city": "Basel"})
    assert command is not None and command.side_effect is SideEffect.READ
    assert isinstance(command.binding, GraphQlBinding) and command.binding.variables["city"] == "{city}"
    assert str(command.op_key).endswith("read search Event")

    mutation = captured("https://t.example/graphql", {"data": {"cancel": {"ok": True}}}, method="POST",
                        body={"query": "mutation M($id: ID!) { cancelBooking(id: $id) { ok } }",
                              "variables": {"id": "TH123"}})
    write = TrafficTemplater().template(mutation, snapshot=None, inputs={})
    assert write is not None and write.side_effect is SideEffect.DESTRUCTIVE and write.binding.is_mutation

    inline = captured("https://t.example/graphql", {"data": {"events": []}}, method="POST",
                      body={"query": 'query { events(city: "Basel") { title } }'})
    assert TrafficTemplater().template(inline, snapshot=None, inputs={"city": "Basel"}) is None


async def test_ids_become_choices_and_dates_keep_the_sites_encoding() -> None:
    """SCH-65: identifiers become parameters; a value is written the way the site writes it."""

    request = captured("https://h.example/api/hotels/4471/rooms?checkin=19-02-2027&currency=CHF",
                       {"rooms": [{"name": "Double", "price": 180}]})
    command = TrafficTemplater().template(request, snapshot=None, inputs={"check_in": "2027-02-19"})
    assert command is not None
    assert urlsplit(command.binding.url).path == "/api/hotels/{hotel_id}/rooms"
    by_name = {p.name: p for p in command.params}
    assert by_name["hotel_id"].source_policy is SourcePolicy.PAGE_OPTION
    assert by_name["check_in"].maps_to[0].encoding.format == "%d-%m-%Y"
    assert command.binding.url.endswith("checkin={check_in}&currency=CHF")  # a constant stays
    assert str(command.op_key).endswith("read search Accommodation")  # the vocabulary: room -> Accommodation


@pytest.mark.parametrize("url,kwargs,why", [
    ("https://www.google-analytics.com/collect?v=1", {}, "tracker"),
    ("https://s.example/static/app.js", {}, "static"),
    ("https://s.example/api/x", {"status": 500}, "500"),
    ("https://s.example/api/x", {"resource_type": "image"}, "image"),
    ("https://s.example/api/x", {"method": "OPTIONS"}, "OPTIONS"),
])
async def test_noise_is_not_a_capability(url: str, kwargs: dict[str, Any], why: str) -> None:
    """SCH-64: Ported denoising (first Hydra sniffer; APICARV filters): static, tracker and failed traffic."""

    request = captured(url, {"a": 1}, **kwargs)
    assert why in (skip_reason(request) or "") and TrafficTemplater().template(request, snapshot=None, inputs={}) is None


async def test_another_sites_request_needs_evidence_on_the_page() -> None:
    """§12.2, §16.7: A cross-site call is only a command when the page shows its data."""

    request = captured("https://search.cdn-api.example/1/q?term=mug", {"hits": [{"name": "Blue mug"}]})
    page = TemplateContext(page_url="https://shop.example/")
    assert TrafficTemplater().template(request, snapshot=None, inputs={"query": "mug"}, context=page) is None
    shown = rows("https://shop.example/", [{"name": "Blue mug"}])
    command = TrafficTemplater().template(request, snapshot=shown, inputs={"query": "mug"}, context=page)
    assert command is not None and command.site == "shop.example"
    assert command.provenance.origins == ("https://search.cdn-api.example",)


async def test_a_pinned_name_is_reused() -> None:
    """SCH-38: the first mapping admitted for a site label wins."""

    request = captured("https://a.example/api/fares?dep=BSL&day=2027-03-01", {"fares": [{"price": 1}]})
    command = TrafficTemplater().template(
        request, snapshot=None, inputs={"from_city": "BSL", "when": "2027-03-01"},
        context=TemplateContext(pins={"dep": "origin", "day": "depart_on"}))
    assert command is not None and sorted(p.name for p in command.params) == ["depart_on", "origin"]


async def test_a_token_from_its_own_endpoint_is_fetched_again_and_check_in_is_a_write() -> None:
    """SCH-65: A CSRF endpoint needs no input to be a producer; "check_in" is never a read."""

    token = captured("https://a.example/api/session/token", {"csrf": "q7Tm2Xw9Lp4Rz8Kd"}, rid="t")
    post = captured("https://a.example/api/check_in", {"status": "ok"}, method="POST",
                    body={"booking": "B-2201", "csrf": "q7Tm2Xw9Lp4Rz8Kd"})
    command = TrafficTemplater().template(post, snapshot=None, inputs={}, context=TemplateContext(earlier=(token,)))
    assert command is not None and command.side_effect.is_write and command.kind.value == "act"
    [derived] = command.binding.derived
    assert derived.origin == "response" and derived.request.url == "https://a.example/api/session/token"
    assert "q7Tm2Xw9" not in command.to_json().decode()


async def test_a_typeaheads_keystrokes_compile_to_one_lookup_command(testbed: dict[str, str]) -> None:
    """SCH-65: Each prefix is the same operation: one command with one parameter, never q=Z stored."""

    base = testbed["flights"]
    typed = []
    for i, prefix in enumerate(("L", "Lo", "Lon", "London")):
        data, _ = await get_json(base + "api/airports?q=" + prefix)
        typed.append(captured(base + "api/airports?q=" + prefix, data, rid=f"k{i}"))
    commands = TrafficTemplater().template_all(typed, snapshot=None, inputs={"destination": "London"})
    [command] = commands
    assert command.binding.url.endswith("/api/airports?q={query}") and [p.name for p in command.params] == ["query"]


async def test_a_value_that_two_inputs_share_is_not_guessed() -> None:
    """§14.6 "never guesses": a literal would silently ignore one of the inputs, so no command."""

    request = captured("https://h.example/api/stay?people_x=2&hotel=a", {"rooms": [{"name": "D"}]})
    command, reason = TrafficTemplater().explain(request, snapshot=None, inputs={"adults": 2, "nights": 2})
    assert command is None and "could be any of adults, nights" in reason
    paged = captured("https://h.example/api/stay?page=1&q=x", {"rooms": [{"name": "D"}]})
    command = TrafficTemplater().template(paged, snapshot=None, inputs={"adults": 1, "nights": 1, "query": "x"})
    assert command is not None and "page=1" in command.binding.url  # the site's constant stays


async def test_words_for_the_same_count_bind_even_small_numbers() -> None:
    """SCH-65."""
    request = captured("https://h.example/api/search?guests=2", {"results": [{"name": "Sea view"}]})
    command = TrafficTemplater().template(request, snapshot=None, inputs={"adults": 2})
    assert command is not None and command.binding.url.endswith("guests={adults}")


async def test_record_ids_in_a_query_are_inputs_and_session_ids_are_not_stored() -> None:
    """§12.2.2: identifiers become parameters; a session-like value is never kept."""

    record = "3f2a9c1e-7b4d-4e8a-9c10-2d5e6f7a8b9c"
    request = captured(f"https://h.example/api/offers?property={record}&session={record[::-1]}",
                       {"offers": [{"rate": 90}]})
    command = TrafficTemplater().template(request, snapshot=None, inputs={})
    assert command is not None and command.binding.url == "https://h.example/api/offers?property={property}"
    assert command.params[0].source_policy is SourcePolicy.PAGE_OPTION
    assert record not in command.to_json().decode()
    listed = captured("https://h.example/api/reviews?hotel=4471", {"reviews": [{"id": 9}], "hotel": {"id": 4471}})
    command = TrafficTemplater().template(listed, snapshot=None, inputs={})
    assert command is not None and command.binding.url.endswith("hotel={hotel}")


async def test_an_unexplained_search_term_is_an_input_not_a_constant() -> None:
    """SCH-09."""
    request = captured("https://s.example/api/items?q=laptops", {"items": [{"name": "A"}]})
    command = TrafficTemplater().template(request, snapshot=None, inputs={})
    assert command is not None and command.binding.url.endswith("q={query}")
    assert command.params[0].source_policy is SourcePolicy.GOAL


async def test_an_act_with_an_empty_reply_is_still_learned() -> None:
    """§12.2.2: anything that is not a harmless GET is an act, even a 204 with nothing to parse."""

    done = CapturedRequest(id="a", method="POST", url="https://s.example/api/cart/items/77/remove", status=204)
    command = TrafficTemplater().template(done, snapshot=None, inputs={})
    assert command is not None and command.side_effect is SideEffect.DESTRUCTIVE
    assert command.binding.url.endswith("/api/cart/items/{item_id}/remove")


async def test_flags_and_version_segments_shared_with_inputs_stay_constants() -> None:
    """SCH-65."""
    request = captured("https://h.example/api/2/search?ajax=1&q=spa", {"results": [{"name": "A"}]})
    command = TrafficTemplater().template(request, snapshot=None,
                                          inputs={"query": "spa", "adults": 1, "nights": 1, "guests": 2,
                                                  "rooms": 2})
    assert command is not None and command.binding.url == "https://h.example/api/2/search?ajax=1&q={query}"


async def test_a_lookups_own_limit_is_not_the_runs_number_and_a_public_app_id_is_refetched() -> None:
    """SCH-65: A producer keeps the site's constants; a public client id comes from the page, never the plan."""

    lookup = captured("https://m.example/api/places?q=Bern&limit=1", [{"id": "pl_77x"}], rid="p")
    search = captured("https://m.example/api/trains?place=pl_77x&client_id=Kq9fT2mLp0Zx4Rw7", {"trains": [1]})
    sources = PageSources.from_html("", state={"cfg": {"clientId": "Kq9fT2mLp0Zx4Rw7"}})
    command = TrafficTemplater().template(search, snapshot=None, inputs={"destination": "Bern", "adults": 1},
                                          context=TemplateContext(earlier=(lookup,), sources=sources))
    assert command is not None and [p.name for p in command.params] == ["destination"]
    derived = {d.name: d for d in command.binding.derived}
    assert derived["client_id"].origin == "page_state"
    assert derived["place"].request.url == "https://m.example/api/places?q={destination}&limit=1"
    assert "Kq9fT2" not in command.to_json().decode()


async def test_names_and_addresses_in_a_body_are_never_constants() -> None:
    """§16.3: an identifying field is the person's, even when it does not look like an email."""

    post = captured("https://s.example/api/profile", {"ok": True}, method="POST",
                    body={"full_name": "Maya Keller", "street_address": "Seeweg 4", "newsletter": False})
    command = TrafficTemplater().template(post, snapshot=None, inputs={})
    assert command is not None and {p.name for p in command.params} == {"full_name", "street_address"}
    assert all(p.source_policy is SourcePolicy.PERSON_SAVED for p in command.params)
    assert "Maya" not in command.to_json().decode() and "Seeweg" not in command.to_json().decode()


async def test_a_date_in_a_query_is_an_input_even_when_nothing_typed_it() -> None:
    """SCH-65: A constant week would answer about the past for ever."""

    request = captured("https://g.example/api/classes?week=11-01-2027", {"classes": [{"type": "Yoga"}]})
    command = TrafficTemplater().template(request, snapshot=None, inputs={})
    assert command is not None and command.binding.url.endswith("week={week}")
    [week] = command.params
    assert week.ty["format"] == "date" and week.maps_to[0].encoding.format == "%d-%m-%Y"


async def test_a_booking_post_creates_a_reservation_and_pauses_unvalidated() -> None:
    """SCH-44, §12.2.2."""
    post = captured("https://g.example/api/book", None, method="POST", body={"class_id": "c-4", "name": "Nora"})
    command = TrafficTemplater().template(post, snapshot=None, inputs={"name": "Nora"})
    assert command is not None and command.name == "create-reservation" and command.side_effect.is_write


async def test_what_a_write_acts_on_is_never_a_constant() -> None:
    """SCH-44: A stored sku would add the same mug on every later run; plumbing and flags stay."""

    add = CapturedRequest(id="w", method="POST", url="https://s.example/cart/add", status=302,
                          request_headers={"content-type": "application/x-www-form-urlencoded"},
                          request_body=b"sku=aurora-mug&qty=1&action=add&gift=0", resource_type="document")
    command = TrafficTemplater().template(add, snapshot=None, inputs={})
    assert command is not None and {p.name for p in command.params} == {"product_id", "quantity"}
    template = command.binding.body.template
    assert template["sku"] == "{product_id}" and template["qty"] == "{quantity}"
    assert template["action"] == "add" and template["gift"] == "0"


async def test_an_html_results_page_compiles_to_a_search() -> None:
    """SCH-65, LRN-10."""
    page = CapturedRequest(id="s", method="GET", url="https://s.example/search?q=mug", status=200,
                           response_headers={"content-type": "text/html"}, response_body=b"<h1>Results</h1>",
                           resource_type="document")
    command = TrafficTemplater().template(page, snapshot=None, inputs={"query": "mug"})
    assert command is not None and command.name == "search-items"
    assert command.output.schema_["contentMediaType"] == "text/html"


@pytest.mark.parametrize("body", [b"username=nora&password=hunter2", b"card_number=4242424242424242&amount=12",
                                  b"otp=123456"])
async def test_a_request_carrying_the_persons_secret_never_becomes_a_command(body: bytes) -> None:
    """§16.3: passwords, card numbers and codes are the vault's, not parameters."""

    request = CapturedRequest(id="x", method="POST", url="https://s.example/session", status=302,
                              request_headers={"content-type": "application/x-www-form-urlencoded"},
                              request_body=body, resource_type="document")
    command, reason = TrafficTemplater().explain(request, snapshot=None, inputs={})
    assert command is None and "secret" in reason


async def test_a_short_session_header_is_never_stored() -> None:
    """SCH-05, SCH-65."""
    request = captured("https://s.example/api/list", {"items": [1]}, headers={"X-Session-Id": "a1b2c3d4"})
    command, reason = TrafficTemplater().explain(request, snapshot=None, inputs={})
    assert command is None and "X-Session-Id" in reason
    page = PageSources.from_html('<meta name="session" content="a1b2c3d4">')
    command = TrafficTemplater().template(request, snapshot=None, inputs={}, context=TemplateContext(sources=page))
    assert command is not None and "a1b2c3d4" not in command.to_json().decode()


async def test_a_json_rpc_envelope_stays_the_protocol_and_its_params_become_inputs() -> None:
    """SCH-65: the method names the operation; only what it acts on is a parameter."""

    post = captured("https://r.example/rpc", {"result": {"ok": True}}, method="POST",
                    body={"jsonrpc": "2.0", "id": 7, "method": "orders.cancel", "params": {"order": "A-7781"}})
    command = TrafficTemplater().template(post, snapshot=None, inputs={})
    assert command is not None and command.side_effect is SideEffect.DESTRUCTIVE  # the method says "cancel"
    assert command.name == "cancel-order"
    template = command.binding.body.template
    assert (template["jsonrpc"], template["method"], template["id"]) == ("2.0", "orders.cancel", 7)
    assert template["params"]["order"].startswith("{")
