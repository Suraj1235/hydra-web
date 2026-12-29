"""Shortlist, element grounding and name mapping (``ports.Retriever``)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from hydra_aci.core.decide.retrieval import HybridRetriever
from hydra_aci.core.ports import ElementCandidate
from hydra_aci.core.schema import (Capability, DescriptorState, ElementDescriptor, Grant, IdentityMode, OperationVerb,
                                   OutputSchema, ReadKind, SideEffect, SiteGrant, ValidationRecord)
from hydra_aci.core.testing import MemoryStore, make_capability, make_key, make_param


class CountingEncoder:
    """Records what is embedded; all vectors are equal, so only words rank."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def embed(self, texts: Sequence[str]) -> Any:
        import numpy as np

        self.seen.extend(texts)
        return np.ones((len(texts), 4), dtype=np.float32) / 2


def command(name: str, verb: str, entity: str, effect: str = "read", site: str = "skyhop.example",
            params: tuple[str, ...] = (), returns: tuple[str, ...] = (), **fields: Any) -> Capability:
    key = make_key(OperationVerb(verb), entity, site, SideEffect(effect))
    output = OutputSchema(schema_={"type": "array", "items": {"type": "object",
                                                               "properties": {n: {} for n in returns}}})
    return make_capability(key=key, name=name, output=output, params=tuple(make_param(p) for p in params), **fields)


def many(count: int) -> list[Capability]:
    return [command(f"read_thing_{i}", "get", f"Thing{i}") for i in range(count)]


async def names(retriever: HybridRetriever, goal: str, **kwargs: Any) -> list[str]:
    return [s.capability.name for s in await retriever.shortlist(goal, **kwargs)]


@pytest.mark.asyncio
async def test_the_shortlist_is_twenty_and_widens_to_sixty_at_most() -> None:
    """§20.1.4: at most 20 commands, 60 once widened, never more."""

    retriever = HybridRetriever(capabilities=many(90), encoder=None)
    assert len(await names(retriever, "read a thing")) == 20
    assert len(await names(retriever, "read a thing", limit=60)) == 60
    assert len(await names(retriever, "read a thing", limit=500)) == 60


@pytest.mark.asyncio
async def test_nothing_the_grant_or_state_forbids_is_offered() -> None:
    """§20.5.6: a public read-only caller gets no writes, no personal reads, no other sites."""

    public = command("search_flights", "search", "Flight")
    personal = command("list_trips", "list", "Reservation", identity=IdentityMode.PERSON_SESSION)
    pay = command("book_flight", "create", "FlightReservation", "financial")
    other = command("search_rooms", "search", "Accommodation", site="stays.example")
    unvalidated = command("get_seatmap", "get", "Item",
                          validation=ValidationRecord(state=DescriptorState.CANDIDATE))
    retriever = HybridRetriever(capabilities=[public, personal, pay, other, unvalidated], encoder=None)
    grant = Grant(sites=(SiteGrant(site="skyhop.example"),))
    assert await names(retriever, "flights", grant=grant) == ["search_flights"]
    wider = Grant(sites=(SiteGrant(site="skyhop.example", read=ReadKind.PERSONAL),), may_prepare_writes=True,
                  label="trip planner")
    assert set(await names(retriever, "flights", grant=wider)) == {"search_flights", "list_trips", "book_flight"}
    assert "get_seatmap" not in await names(retriever, "seat map")
    assert "get_seatmap" in await names(retriever, "seat map", include=[unvalidated])


@pytest.mark.asyncio
async def test_a_command_brings_what_yields_its_inputs() -> None:
    """arXiv 2610.41905: an incomplete tool set fails the task, so producers and cart steps come too."""

    order = command("place_order", "submit", "Order", "financial", site="shop.example")
    cart = command("add_to_cart", "create", "Cart", "reversible", site="shop.example", params=("product_id",))
    product = command("search_products", "search", "Product", site="shop.example", returns=("product_id",))
    filler = [command(f"express_delivery_{i}", "get", f"Note{i}", site="shop.example") for i in range(30)]
    retriever = HybridRetriever(capabilities=[order, cart, product, *filler], encoder=None)
    found = await names(retriever, "express delivery order", limit=10)
    assert len(found) == 10
    assert {"place_order", "add_to_cart", "search_products"} <= set(found)


@pytest.mark.asyncio
async def test_only_the_query_is_embedded_at_decision_time() -> None:
    """SPN-37: command vectors are computed when commands are indexed."""

    encoder = CountingEncoder()
    retriever = HybridRetriever(capabilities=[command("search_flights", "search", "Flight")], encoder=encoder)
    indexed = len(encoder.seen)
    await retriever.shortlist("find a flight")
    assert encoder.seen[indexed:] == ["query: find a flight"]


@pytest.mark.asyncio
async def test_commands_in_the_store_are_found_by_site() -> None:
    store = MemoryStore()
    await store.put_capability(command("search_flights", "search", "Flight"))
    await store.put_capability(command("search_rooms", "search", "Accommodation", site="stays.example"))
    retriever = HybridRetriever(store, encoder=None)
    assert await names(retriever, "rooms", sites=["stays.example"]) == ["search_rooms"]


# --- grounding ----------------------------------------------------------------


def elements(*rows: str) -> list[ElementCandidate]:
    out = []
    for i, row in enumerate(rows):
        role, name, *rest = row.split("|")
        out.append(ElementCandidate(f"h{i}", ElementDescriptor(role=role, name=name,
                                                               row_key=rest[0] if rest else None)))
    return out


@pytest.mark.asyncio
@pytest.mark.parametrize(("query", "page", "picked"), [
    ("departure city", ("textbox|Von", "textbox|Nach"), "h0"),
    ("destination", ("textbox|出発地", "textbox|目的地"), "h1"),
    ("कहाँ से", ("textbox|From", "textbox|To"), "h0"),
    ("departure city", ("textbox|To", "button|Search"), None),
    ("reject all", ("button|Accept all", "link|Manage preferences"), None),
    ("09:00", ("button|10:00", "button|11:00"), None),
])
async def test_grounding_binds_across_languages_and_abstains(query: str, page: tuple[str, ...],
                                                             picked: str | None) -> None:
    """SPN-59 and §14.4: a removed or opposite control is never bound."""

    found = await HybridRetriever(encoder=None).pick(query, elements(*page))
    assert (found.handle if found else None) == picked


@pytest.mark.asyncio
@pytest.mark.parametrize(("query", "page", "picked"), [
    ("delete invoice 1043", ("button|Delete|Invoice 1042", "button|Delete|Invoice 1043"), "h1"),
    ("delete", ("button|Delete|Invoice 1042", "button|Delete|Invoice 1043"), None),
    ("delete account", ("button|Deactivate account", "button|Save changes"), None),
    ("delete my account", ("button|Delete", "button|Save"), None),
    ("pay now", ("button|Pay later", "button|Back"), None),
])
async def test_a_write_needs_its_row_and_its_own_words(query: str, page: tuple[str, ...], picked: str | None) -> None:
    """BUILD 3: .75/.12, a row-key gate, and every word of the act on the element or around it."""

    found = await HybridRetriever(encoder=None).pick(query, elements(*page), write=True)
    assert (found.handle if found else None) == picked


@pytest.mark.asyncio
async def test_element_names_can_be_embedded_when_the_page_is_read() -> None:
    encoder = CountingEncoder()
    retriever = HybridRetriever(encoder=encoder)
    page = elements("link|Summer collection", "link|Winter collection")
    retriever.index_elements(page)
    await retriever.ground("seasonal offers", page)
    assert encoder.seen == ["passage: Summer collection", "passage: Winter collection", "query: seasonal offers"]


# --- names --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_labels_map_to_one_canonical_name_in_any_language() -> None:
    """§11.10.1: two sites mint the same name; an ambiguous label mints none."""

    retriever = HybridRetriever(encoder=None)
    for label, name in (("E-Mail-Adresse", "email"), ("出発日", "depart_on"), ("Postleitzahl *", "postal_code"),
                        ("कहाँ से", "origin"), ("passengerName", "person_name")):
        assert await retriever.map_name(label, site="x.example") == name
    assert await retriever.map_name("From", site="x.example") is None
    assert await retriever.map_name("Rechnung", site="x.example", kind="entity") == "Invoice"


@pytest.mark.asyncio
async def test_a_pinned_mapping_wins() -> None:
    store = MemoryStore()
    await store.pin_name("x.example", "From", "sender")
    retriever = HybridRetriever(mappings=store, encoder=None)
    assert await retriever.map_name("From", site="x.example") == "sender"
