"""Site keys, operation keys, ids, versions, names and vocabulary (SCH-07, SCH-35..38)."""

from __future__ import annotations

import re

import pytest
from pydantic import ValidationError

from hydra_aci.core import schema as s
from hydra_aci.core.testing import make_capability, make_key, make_param


@pytest.mark.parametrize("url,site", [
    ("https://www.example.co.uk/a", "example.co.uk"),
    ("https://m.example.com", "example.com"),
    ("https://WWW.Example.com./", "example.com"),
    ("https://alice.github.io", "alice.github.io"),
    ("https://bücher.de/", "xn--bcher-kva.de"),
    ("http://127.0.0.1:8001/x", "127.0.0.1:8001"),
    ("http://localhost:8002", "localhost:8002"),
    ("https://[2001:db8::1]/", "[2001:db8::1]"),
    ("android:not-a-url.example", None),
])
def test_a_site_is_its_registrable_domain(url: str, site: str | None) -> None:
    """SCH-36: PSL registrable domain; IPs and localhost keep their port (ours)."""

    if site is None:
        with pytest.raises(ValueError):
            s.site_key(url)
    else:
        assert s.site_key(url) == site


def test_hosts_on_two_domains_join_only_when_each_declares_the_other() -> None:
    """SCH-36 alternate hosts; a one-sided link cannot capture another site's keys."""

    pair = [s.SiteDeclaration("alternate_media", "https://shop.example", "https://m.shopmobile.net"),
            s.SiteDeclaration("canonical", "https://m.shopmobile.net", "https://shop.example")]
    aliases = s.alias_map(pair)
    assert s.site_key("https://m.shopmobile.net/x", aliases) == "shop.example"
    attacks = [
        [s.SiteDeclaration("canonical", "https://evil.example", "https://bank.example")],
        [s.SiteDeclaration("alternate_media", "https://evil.example", "https://bank.example")],
    ]
    for one_sided in attacks:
        assert s.alias_map(one_sided) == {}


def test_the_key_names_the_operation_and_survives_redesigns() -> None:
    """SCH-07, SCH-35, SCH-37: same key, same id; inputs and URLs change the version only."""

    before = make_capability(params=(make_param("origin"), make_param("destination")))
    after = make_capability(
        params=(make_param("origin"), make_param("destination"), make_param("nonstop", "boolean", required=False)),
        binding=s.HttpBinding(method="GET", url="https://flights.example/v2/find?o={origin}"))
    assert before.id == after.id == s.capability_id(make_key())
    assert before.op_class == after.op_class
    assert before.signature() != after.signature()
    assert before.next_version(after.params, after.output) == before.version + 1
    assert before.next_version(before.params, before.output) == before.version
    described = make_param("origin", description="City or airport")
    assert before.next_version((described, before.params[1]), before.output) == before.version


def test_an_id_that_is_not_the_hash_of_its_key_is_refused() -> None:
    capability = make_capability()
    with pytest.raises(ValidationError, match="hash of the operation key"):
        capability.evolve(id="cap_" + "0" * 32)
    other = make_key(entity="Hotel")
    with pytest.raises(ValidationError, match="must match op_key"):
        capability.evolve(op_key=other)


def test_op_class_is_shared_by_sites_doing_the_same_thing() -> None:
    a = make_key(site="a.example")
    b = make_key(site="b.example")
    assert a.op_class == b.op_class and s.capability_id(a) != s.capability_id(b)


@pytest.mark.parametrize("key,name", [
    (make_key(), "search-flights"),
    (make_key(s.OperationVerb.LIST, "Order"), "list-orders"),
    (make_key(s.OperationVerb.GET, "Order"), "get-order"),
    (make_key(s.OperationVerb.SEARCH, "Person"), "search-people"),
    (make_key(s.OperationVerb.SEARCH, "Flight", distinguishing_input="flight_number"),
     "search-flights-by-flight-number"),
])
def test_names_come_from_the_key(key: s.OperationKey, name: str) -> None:
    """§11.10.5."""

    assert s.command_name(key) == name


def test_tool_names_fit_mcp_and_collisions_get_a_hash_suffix() -> None:
    """BUILD: ``^[A-Za-z0-9_-]{1,64}$``; §22 collisions get a suffix from the key."""

    assert s.tool_name("shop.example", "list_orders") == "shop_example__list_orders"
    assert s.tool_name("Shop.Example", "List Orders") == "shop_example__list_orders"
    long = s.tool_name("a-very-long-site-name.example", "search-flights-by-flight-number-and-date-range")
    assert len(long) == 64 and re.fullmatch(s.TOOL_NAME_PATTERN, long)
    first = s.tool_name("x.example", "get-order")
    second = s.tool_name("x.example", "get-order", taken={first}, key=make_key())
    assert second != first and re.fullmatch(s.TOOL_NAME_PATTERN, second)
    assert s.flag_name("depart_on") == "--depart-on"


@pytest.mark.parametrize("label,expected", [
    ("departureDate", "depart_on"), ("Order-Number", "order_id"), ("telephone", "phone"),
    ("party_size", "covers"), ("IBAN", "iban"), ("frobnicator", None), ("तारीख", None),
])
def test_field_labels_map_to_canonical_names_or_stay_site_specific(label: str, expected: str | None) -> None:
    """SCH-38: unmatched labels are site-specific and have no disclosure class (withheld)."""

    assert s.canonical_name(label) == expected
    if expected is None:
        assert s.disclosure_class(s.normalize_label(label)) is None


def test_disclosure_classes_and_entities_are_fixed() -> None:
    assert s.disclosure_class("status") is s.DisclosureClass.STATUS
    assert s.disclosure_class("order_id") is s.DisclosureClass.IDENTIFYING
    assert s.disclosure_class("message") is s.DisclosureClass.CONTENT
    assert s.canonical_entity("bookings") == "Reservation"
    assert s.canonical_entity("flights") == "Flight"
    assert s.entity_name("warp_cores") == "WarpCore"
    assert s.normalize_label("तारीख") == "तारीख"
