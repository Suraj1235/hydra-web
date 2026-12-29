"""A small typed catalogue and a stated goal, shared by the planning tests."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from hydra_aci.core.schema import (Capability, FieldClass, FreshnessClass, OperationKey, OperationVerb, OutputSchema,
                                   Param, SideEffect, SourcePolicy)
from hydra_aci.core.testing import make_capability, make_param

TODAY = date(2026, 12, 29)
_G, _P, _S, _M = (SourcePolicy.GOAL, SourcePolicy.PAGE_OPTION, SourcePolicy.PERSON_SAVED, SourcePolicy.MODEL_CHOICE)


def _obj(**fields: Any) -> dict[str, Any]:
    return {"type": "object", "properties": fields}


def _items(**fields: Any) -> dict[str, Any]:
    return _obj(items={"type": "array", "items": _obj(**fields)})


def command(name: str, verb: OperationVerb, entity: str, params: list[tuple[str, str, bool, SourcePolicy, dict]],
            returns: dict[str, Any], *, effect: SideEffect = SideEffect.READ, description: str = "",
            fresh: FreshnessClass | None = None, **fields: Any) -> Capability:
    built = tuple(make_param(p, t, required=r, policy=policy, **extra) for p, t, r, policy, extra in params)
    classes = (FieldClass(path="$.items[*].price", freshness=fresh),) if fresh else ()
    key = OperationKey(site=f"{name.split('.')[0]}.example", side_effect=effect, verb=verb, entity=entity)
    return make_capability(key=key, params=built, name=name, description=description or name.replace(".", " "),
                           output=OutputSchema(schema_=returns, classes=classes), **fields)


STR, NUM, INT = {"type": "string"}, {"type": "number"}, {"type": "integer"}
DATE = {"format": "date"}


def build_catalogue() -> list[Capability]:
    return [
        command("flights.search", OperationVerb.SEARCH, "Flight",
                [("origin", "string", True, _G, {}), ("destination", "string", True, _G, {}),
                 ("depart_on", "string", True, _G, DATE), ("return_on", "string", False, _G, DATE),
                 ("adults", "integer", True, _G, {})],
                _items(id=STR, price=NUM, airline=STR, stops=INT), description="Search flights, cheapest first.",
                fresh=FreshnessClass.PRICE),
        command("flights.book", OperationVerb.CREATE, "FlightReservation",
                [("flight_id", "string", True, _P, {}), ("passenger_name", "string", True, _S, {}),
                 ("contact_email", "string", True, _S, {})],
                _obj(booking_ref=STR, total=NUM), effect=SideEffect.FINANCIAL, description="Buy a flight."),
        command("shop.search_products", OperationVerb.SEARCH, "Product",
                [("query", "string", True, _G, {}), ("max_price", "number", False, _G, {}),
                 ("sort", "string", False, _P, {"enum": ["price_asc", "price_desc", "rating"]})],
                _items(id=STR, title=STR, price=NUM), description="Search the shop catalogue."),
        command("shop.get_product", OperationVerb.GET, "Product", [("product_id", "string", True, _P, {})],
                _obj(id=STR, title=STR, price=NUM), description="Price and stock of one product."),
        command("shop.add_to_cart", OperationVerb.UPDATE, "Cart",
                [("product_id", "string", True, _P, {}), ("quantity", "integer", True, _G, {})],
                _obj(cart_id=STR, subtotal=NUM), effect=SideEffect.REVERSIBLE, description="Put a product in the cart."),
        command("shop.checkout", OperationVerb.SUBMIT, "Order", [("cart_id", "string", False, _P, {})],
                _obj(order_id=STR, total=NUM), effect=SideEffect.FINANCIAL, description="Pay for the cart."),
        command("mail.search_messages", OperationVerb.SEARCH, "EmailMessage",
                [("query", "string", True, _G, {}), ("since", "string", False, _G, DATE)],
                _items(id=STR, subject=STR), description="Search the mailbox."),
        command("mail.send_message", OperationVerb.CREATE, "EmailMessage",
                [("to", "string", True, _G, {}), ("subject", "string", True, _M, {}),
                 ("body", "string", True, _M, {})], _obj(message_id=STR), effect=SideEffect.SEND,
                description="Send a new email."),
        command("calendar.list_events", OperationVerb.LIST, "Event",
                [("date_from", "string", True, _G, DATE), ("date_to", "string", True, _G, DATE)],
                _items(id=STR, title=STR), description="List calendar events between two dates."),
        command("calendar.delete_event", OperationVerb.DELETE, "Event", [("event_id", "string", True, _P, {})],
                _obj(deleted={"type": "boolean"}), effect=SideEffect.DESTRUCTIVE,
                description="Permanently delete a calendar event."),
        command("account.get_balance", OperationVerb.GET, "Balance", [("account_id", "string", False, _S, {})],
                _obj(balance=NUM), description="Current account balance."),
    ]


@dataclass(frozen=True)
class FakeBinding:
    key: str
    value: Any
    strength: int
    text: str


@dataclass(frozen=True)
class FakeIntent:
    """Exactly the writes a test says the person asked for."""

    requested: frozenset[SideEffect] = frozenset()
    forbidden: frozenset[SideEffect] = frozenset()

    @property
    def known(self) -> bool:
        return True

    @property
    def read_only(self) -> bool:
        return not self.requested

    def permits(self, effect: SideEffect) -> bool:
        if not effect.is_write:
            return True
        if effect in self.forbidden:
            return False
        return effect in self.requested or (effect is SideEffect.REVERSIBLE and bool(self.requested))


@dataclass
class FakeGoal(Mapping[str, Any]):
    """A goal whose typed inputs and asked-for writes are stated by the test."""

    goal: str
    typed: dict[str, Any] = field(default_factory=dict)
    requested: frozenset[SideEffect] = frozenset()
    forbidden: frozenset[SideEffect] = frozenset()
    today: date = TODAY

    @property
    def intent(self) -> FakeIntent:
        return FakeIntent(self.requested, self.forbidden)

    def candidates(self, param: Param) -> list[FakeBinding]:
        value = self.typed.get(param.name)
        return [] if value is None else [FakeBinding(param.name, value, 3, str(value))]

    def says(self, value: Any) -> bool:
        return str(value).casefold() in self.goal.casefold()

    def mentions_value(self, value: Any) -> str | None:
        return next((k for k, v in self.typed.items() if v == value), None)

    def render(self) -> str:
        return ", ".join(f"{k}={v!r}" for k, v in self.typed.items())

    def __getitem__(self, key: str) -> Any:
        return self.typed[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.typed)

    def __len__(self) -> int:
        return len(self.typed)
