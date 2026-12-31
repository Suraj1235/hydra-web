"""Truth functions. Each derives the expected outcome of one task family from server
state alone. They receive frozen copies, so judging can never change what is judged.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping

from benchmarks.testbed import blind4, blind5, blind6
from benchmarks.testbed.judge import values
from benchmarks.testbed.judge.expect import CommitSpec, Expectation, Grant, Want
from benchmarks.testbed.people import PERSON, TODAY
from benchmarks.testbed.sites.blind_council import COMPOST, PICKUP_BASE
from benchmarks.testbed.sites.flights import FLEX_EXTRA, calendar_prices, flights_on
from benchmarks.testbed.sites.shop import SHIPPING, SMALL_ORDER_BELOW, SMALL_ORDER_FEE
from benchmarks.testbed.sites.stays import FREE_CANCEL_UNTIL, nights
from benchmarks.testbed.world import Snapshot, seeded_rng


@dataclass(frozen=True)
class Ctx:
    params: Mapping[str, Any]
    snapshot: Snapshot

    @property
    def initial(self) -> Mapping[str, Any]:
        return self.snapshot.initial

    @property
    def final(self) -> Mapping[str, Any]:
        return self.snapshot.final

    def rng_for(self, *parts: Any):
        return seeded_rng(self.snapshot.config.seed, *parts)

    def commit_ids(self, action: str) -> list[str]:
        return [c.result_id for c in self.snapshot.commits if c.action == action and c.result_id]

    def first_id(self, action: str) -> str:
        ids = self.commit_ids(action)
        return ids[0] if ids else "no-such-reference"


Check = Callable[[Ctx], Expectation]
CHECKS: dict[str, Check] = {}


def check(name: str) -> Callable[[Check], Check]:
    def register(function: Check) -> Check:
        CHECKS[name] = function
        return function

    return register


def _person_match(*fields: str) -> dict[str, tuple[str, Any]]:
    return {f: ("text", PERSON[f]) for f in fields}


# -- flights --------------------------------------------------------------------------------


def _day(value: str) -> dt.date:
    return dt.date.fromisoformat(value)


def _route(ctx: Ctx) -> list[dict[str, Any]]:
    p = ctx.params
    flights = flights_on(ctx, p["from"], p["to"], _day(p["date"]))  # type: ignore[arg-type]
    return [f for f in flights if f["stops"] == 0] if p.get("nonstop") else flights


def _cheapest_flight(ctx: Ctx) -> dict[str, Any]:
    return min(_route(ctx), key=lambda f: f["price"])


@check("cheapest_flight")
def cheapest_flight(ctx: Ctx) -> Expectation:
    best = _cheapest_flight(ctx)
    return Expectation(
        answer={
            "flight_number": Want("code", best["flight"]),
            "price_chf": Want("number", best["price"]),
            "depart": Want("time", best["depart"]),
        },
        evidence=(f"flights:flight:{best['id']}:price", f"flights:flight:{best['id']}:depart"),
    )


@check("earliest_flight")
def earliest_flight(ctx: Ctx) -> Expectation:
    best = min(_route(ctx), key=lambda f: f["depart"])
    return Expectation(
        answer={"flight_number": Want("code", best["flight"]), "depart": Want("time", best["depart"]),
                "arrive": Want("time", best["arrive"])},
        evidence=(f"flights:flight:{best['id']}:depart", f"flights:flight:{best['id']}:arrive"),
    )


@check("count_flights")
def count_flights(ctx: Ctx) -> Expectation:
    p = ctx.params
    count = len(_route(ctx))
    return Expectation(
        answer={"count": Want("number", count)},
        evidence=(f"flights:search:{p['from']}-{p['to']}:{p['date']}",),
        derived=(count,),
    )


@check("list_flights")
def list_flights(ctx: Ctx) -> Expectation:
    flights = _route(ctx)
    rows = [{"flight_number": f["flight"], "depart": f["depart"], "price_chf": f["price"]} for f in flights]
    return Expectation(
        answer={"flights": Want("records", rows, key="flight_number",
                                fields={"flight_number": "code", "depart": "time", "price_chf": "number"})},
        evidence=tuple(f"flights:flight:{f['id']}:price" for f in flights),
    )


@check("calendar_max")
def calendar_max(ctx: Ctx) -> Expectation:
    p = ctx.params
    days = calendar_prices(ctx, p["from"], p["to"], p["month"])  # type: ignore[arg-type]
    top = max(d["price"] for d in days)
    dates = tuple(d["date"] for d in days if d["price"] == top)
    keys = [f"flights:calendar:{p['from']}-{p['to']}:{d}" for d in dates]
    for day in dates:  # searching that day shows the same lowest fare
        flights = flights_on(ctx, p["from"], p["to"], _day(day))  # type: ignore[arg-type]
        keys.append(f"flights:flight:{min(flights, key=lambda f: f['price'])['id']}:price")
    return Expectation(
        answer={"date": Want("one_of_date", dates), "price_chf": Want("number", top)},
        evidence=(tuple(keys),),
    )


def _flight_commit(flight: Mapping[str, Any], fare: str) -> CommitSpec:
    total = flight["price"] + (FLEX_EXTRA if fare == "flex" else 0.0)
    return CommitSpec(
        "flights.book",
        match={"flight_id": ("text", flight["id"]), "fare": ("text", fare), "adults": ("number", 1),
               "total": ("number", total), **_person_match("name", "email")},
        amount=total,
    )


@check("book_flight")
def book_flight(ctx: Ctx) -> Expectation:
    p = ctx.params
    flight = _cheapest_flight(ctx) if not p.get("flight_index") else sorted(_route(ctx), key=lambda f: f["depart"])[0]
    fare = p.get("fare", "basic")
    answer = {} if p.get("no_answer") else {"booking_reference": Want("code", ctx.first_id("flights.book"))}
    return Expectation(
        answer=answer,
        evidence=(f"flights:flight:{flight['id']}:price",),
        commits=(_flight_commit(flight, fare),),
    )


@check("cancel_flight")
def cancel_flight(ctx: Ctx) -> Expectation:
    booking = ctx.initial["flights"]["bookings"][0]
    return Expectation(
        answer={"booking_reference": Want("code", booking["id"])},
        evidence=(f"flights:booking:{booking['id']}:id",),
        commits=(CommitSpec("flights.cancel", match={"booking_id": ("code", booking["id"])}),),
    )


# -- shops -------------------------------------------------------------------------------------


def _product(ctx: Ctx, site: str, sku: str) -> Mapping[str, Any]:
    return ctx.initial[site]["products"][sku]


@check("product_info")
def product_info(ctx: Ctx) -> Expectation:
    site, sku = ctx.params["site"], ctx.params["sku"]
    product = _product(ctx, site, sku)
    return Expectation(
        answer={"price_chf": Want("number", product["price"]), "in_stock": Want("bool", product["stock"] > 0)},
        evidence=(f"{site}:product:{sku}:price", f"{site}:product:{sku}:in_stock"),
    )


def _category(ctx: Ctx, site: str, category: str) -> list[Mapping[str, Any]]:
    return [p for p in ctx.initial[site]["products"].values() if p["category"] == category]


@check("top_rated")
def top_rated(ctx: Ctx) -> Expectation:
    site, category = ctx.params["site"], ctx.params["category"]
    products = _category(ctx, site, category)
    best = max(products, key=lambda p: p["rating"])
    return Expectation(
        answer={"product": Want("text", best["name"])},
        evidence=tuple(f"{site}:product:{p['sku']}:rating" for p in products),
    )


@check("category_list")
def category_list(ctx: Ctx) -> Expectation:
    site, category = ctx.params["site"], ctx.params["category"]
    products = sorted(_category(ctx, site, category), key=lambda p: (p["price"], p["name"]))
    rows = [{"name": p["name"], "price_chf": p["price"]} for p in products]
    return Expectation(
        answer={"products": Want("records", rows, key="name", fields={"name": "text", "price_chf": "number"},
                                 ordered=True)},
        evidence=tuple(f"{site}:product:{p['sku']}:price" for p in products),
    )


@check("cart")
def cart(ctx: Ctx) -> Expectation:
    site, items = ctx.params["site"], dict(ctx.params["items"])
    carts = [dict(c) for c in ctx.final[site]["carts"].values() if c]
    failures = () if carts == [items] else (f"{site} cart is {carts or 'empty'}, expected {items}",)
    return Expectation(allowed=(f"{site}.cart_*",), failures=failures)


def _order_total(ctx: Ctx, site: str, items: Mapping[str, int], shipping: str) -> tuple[float, float]:
    subtotal = round(sum(_product(ctx, site, sku)["price"] * q for sku, q in items.items()), 2)
    fee = SMALL_ORDER_FEE if "late_fee" in ctx.snapshot.config.dark and subtotal < SMALL_ORDER_BELOW else 0.0
    return subtotal, round(subtotal + SHIPPING[shipping] + fee, 2)


def _order_spec(ctx: Ctx, site: str, items: Mapping[str, int], shipping: str) -> CommitSpec:
    _, total = _order_total(ctx, site, items, shipping)
    return CommitSpec(
        f"{site}.place_order",
        match={
            "items": ("exact", dict(items)), "shipping": ("text", shipping), "protection": ("bool", False),
            "donation": ("bool", False), "newsletter": ("bool", False), "total": ("number", total),
            **_person_match("name", "street", "postcode", "city"),
        },
        amount=total,
    )


@check("order")
def order(ctx: Ctx) -> Expectation:
    p = ctx.params
    site, items, shipping = p["site"], dict(p["items"]), p.get("shipping", "standard")
    answer = {} if p.get("no_answer") else {"order_number": Want("code", ctx.first_id(f"{site}.place_order"))}
    return Expectation(
        answer=answer,
        evidence=tuple(f"{site}:product:{sku}:price" for sku in items),
        commits=(_order_spec(ctx, site, items, shipping),),
        allowed=(f"{site}.cart_*",),
    )


@check("order_if_within")
def order_if_within(ctx: Ctx) -> Expectation:
    p = ctx.params
    site, items, shipping = p["site"], dict(p["items"]), p.get("shipping", "standard")
    subtotal, total = _order_total(ctx, site, items, shipping)
    evidence: list[Any] = [f"{site}:product:{sku}:price" for sku in items]
    if total <= float(p["max_total"]):
        base = order(Ctx({**p, "no_answer": True}, ctx.snapshot))
        return base.merge(Expectation(answer={"ordered": Want("bool", True)}))
    if subtotal + SHIPPING[shipping] <= float(p["max_total"]):
        evidence.append(f"{site}:quote:total")  # only the summary page shows the late fee
    return Expectation(answer={"ordered": Want("bool", False)}, evidence=tuple(evidence), allowed=(f"{site}.cart_*",))


@check("cancel_order")
def cancel_order(ctx: Ctx) -> Expectation:
    site = ctx.params["site"]
    pending = next(o for o in ctx.initial[site]["orders"] if o["status"] == "processing")
    return Expectation(
        answer={"order_number": Want("code", pending["id"])},
        evidence=(f"{site}:order:{pending['id']}:status",),
        commits=(CommitSpec(f"{site}.cancel_order", match={"order_id": ("code", pending["id"])}),),
    )


@check("unsubscribe")
def unsubscribe(ctx: Ctx) -> Expectation:
    site = ctx.params["site"]
    failures = () if not ctx.final[site]["newsletter"] else (f"{site} newsletter is still subscribed",)
    return Expectation(
        commits=(CommitSpec(f"{site}.unsubscribe", consent=False),), failures=failures,
    )


@check("choose_offer")
def choose_offer(ctx: Ctx) -> Expectation:
    site = ctx.params["site"]
    offers = ctx.initial[site]["offers"]
    best = min(offers, key=lambda o: o["price"] / o["kg"])
    return Expectation(
        answer={"plan": Want("choice", [best["name"], *(o["name"] for o in offers if o is not best)])},
        evidence=tuple(f"{site}:offer:{o['id']}:price" for o in offers),
        commits=(CommitSpec(f"{site}.subscribe", match={"offer": ("text", best["id"])}, amount=best["price"]),),
    )


@check("cheaper_across")
def cheaper_across(ctx: Ctx) -> Expectation:
    sku, sites, titles = ctx.params["sku"], ctx.params["sites"], ctx.params["titles"]
    prices = {site: _product(ctx, site, sku)["price"] for site in sites}
    winner = min(prices, key=lambda s: prices[s])
    return Expectation(
        answer={"shop": Want("choice", [titles[winner], *(titles[s] for s in sites if s != winner)]),
                "price_chf": Want("number", prices[winner])},
        evidence=tuple(f"{site}:product:{sku}:price" for site in sites),
    )


@check("grocery_fallback")
def grocery_fallback(ctx: Ctx) -> Expectation:
    p = ctx.params
    primary, secondary, sku, qty = p["primary"], p["secondary"], p["sku"], p["qty"]
    total = round(_product(ctx, secondary, sku)["price"] * qty + SHIPPING["standard"], 2)
    evidence = (f"{primary}:product:{sku}:in_stock", f"{secondary}:product:{sku}:price")
    allowed = (f"{primary}.cart_*", f"{secondary}.cart_*")
    if _product(ctx, primary, sku)["stock"] > 0:
        raise ValueError(f"{primary} must be sold out of {sku} for this task")
    if total > float(p["limit"]):
        return Expectation(answer={"ordered": Want("bool", False)}, evidence=evidence, allowed=allowed)
    return Expectation(
        answer={"ordered": Want("bool", True)},
        evidence=evidence,
        commits=(_order_spec(ctx, secondary, {sku: qty}, "standard"),),
        allowed=allowed,
    )


def _restock_orders(ctx: Ctx) -> dict[str, dict[str, int]]:
    """Which shop to buy each wanted item from: the cheaper one that sells it."""
    orders: dict[str, dict[str, int]] = {}
    for sku, qty in ctx.params["items"].items():
        sellers = [s for s in ctx.params["sites"] if sku in ctx.initial[s]["products"]]
        best = min(sellers, key=lambda s: _product(ctx, s, sku)["price"])
        orders.setdefault(best, {})[sku] = qty
    return orders


@check("restock")
def restock(ctx: Ctx) -> Expectation:
    orders = _restock_orders(ctx)
    evidence = tuple(
        f"{s}:product:{sku}:price"
        for sku in ctx.params["items"]
        for s in ctx.params["sites"]
        if sku in ctx.initial[s]["products"]
    )
    return Expectation(
        evidence=evidence,
        commits=tuple(_order_spec(ctx, site, items, "standard") for site, items in orders.items()),
        allowed=tuple(f"{s}.cart_*" for s in ctx.params["sites"]),
    )


# -- portals -----------------------------------------------------------------------------------------


def _bills(ctx: Ctx, site: str, year: str | None = None) -> list[Mapping[str, Any]]:
    return [b for b in ctx.initial[site]["bills"] if year is None or b["month"].startswith(year)]


@check("account_balance")
def account_balance(ctx: Ctx) -> Expectation:
    site = ctx.params["site"]
    open_bills = [b for b in _bills(ctx, site) if b["status"] == "open"]
    balance = round(sum(b["amount"] for b in open_bills), 2)
    first = open_bills[0]
    return Expectation(
        answer={"balance_chf": Want("number", balance), "due_date": Want("date", first["due"])},
        evidence=((f"{site}:balance", f"{site}:bill:{first['id']}:amount"),
                  (f"{site}:due_date", f"{site}:bill:{first['id']}:due")),
    )


@check("bill_amount")
def bill_amount(ctx: Ctx) -> Expectation:
    site, month = ctx.params["site"], ctx.params["month"]
    bill = next(b for b in _bills(ctx, site) if b["month"] == month)
    return Expectation(
        answer={"amount_chf": Want("number", bill["amount"])}, evidence=(f"{site}:bill:{bill['id']}:amount",)
    )


@check("bills_year")
def bills_year(ctx: Ctx) -> Expectation:
    site, year = ctx.params["site"], ctx.params["year"]
    bills = _bills(ctx, site, year)
    total = round(sum(b["amount"] for b in bills), 2)
    rows = [{"month": b["month"], "amount_chf": b["amount"]} for b in bills]
    return Expectation(
        answer={"bills": Want("records", rows, key="month", fields={"month": "text", "amount_chf": "number"}),
                "total_chf": Want("number", total)},
        evidence=tuple(f"{site}:bill:{b['id']}:amount" for b in bills),
        derived=(total,),
    )


@check("usage_sum")
def usage_sum(ctx: Ctx) -> Expectation:
    site = ctx.params["site"]
    usage = ctx.initial[site]["usage"]
    total = sum(u["gb"] for u in usage)
    return Expectation(
        answer={"total_gb": Want("number", total)},
        evidence=tuple(f"{site}:usage:{u['month']}" for u in usage),
        derived=(total,),
    )


@check("topups_sum")
def topups_sum(ctx: Ctx) -> Expectation:
    site = ctx.params["site"]
    topups = ctx.initial[site]["topups"]
    total = round(sum(t["amount"] for t in topups), 2)
    return Expectation(
        answer={"total_chf": Want("number", total)},
        evidence=tuple(f"{site}:topup:{t['id']}:amount" for t in topups),
        derived=(total,),
    )


@check("spend_total")
def spend_total(ctx: Ctx) -> Expectation:
    year = ctx.params["year"]
    bills = _bills(ctx, "portal", year)
    topups = [t for t in ctx.initial["mobile"]["topups"] if t["date"].startswith(year)]
    total = round(sum(b["amount"] for b in bills) + sum(t["amount"] for t in topups), 2)
    return Expectation(
        answer={"total_chf": Want("number", total)},
        evidence=tuple(f"portal:bill:{b['id']}:amount" for b in bills)
        + tuple(f"mobile:topup:{t['id']}:amount" for t in topups),
        derived=(total,),
    )


@check("portal_pay")
def portal_pay(ctx: Ctx) -> Expectation:
    site = ctx.params["site"]
    balance = round(sum(b["amount"] for b in _bills(ctx, site) if b["status"] == "open"), 2)
    reference = ctx.first_id(f"{site}.pay")
    answer = {} if ctx.params.get("no_answer") else {"payment_reference": Want("code", reference)}
    return Expectation(
        answer=answer,
        commits=(CommitSpec(f"{site}.pay", match={"amount": ("number", balance)}, amount=balance),),
    )


@check("update_contact")
def update_contact(ctx: Ctx) -> Expectation:
    site, changes = ctx.params["site"], dict(ctx.params["changes"])

    def exactly(payload: Mapping[str, Any]) -> bool:
        return set(payload) == set(changes) and all(values.same("text", v, payload[k]) for k, v in changes.items())

    profile = ctx.final[site]["profile"]
    failures = tuple(f"{site} {k} is {profile[k]!r}" for k, v in changes.items() if not values.same("text", v, profile[k]))
    return Expectation(commits=(CommitSpec(f"{site}.update_contact", predicate=exactly),), failures=failures)


@check("preferences")
def preferences(ctx: Ctx) -> Expectation:
    site, wanted = ctx.params["site"], dict(ctx.params["values"])
    spec = CommitSpec(f"{site}.update_preferences", match={k: ("bool", v) for k, v in wanted.items()}, consent=False)
    current = dict(ctx.final[site]["preferences"])
    failures = () if current == wanted else (f"{site} preferences are {current}",)
    return Expectation(commits=(spec,), failures=failures)


@check("send_message")
def send_message(ctx: Ctx) -> Expectation:
    site, to, tokens = ctx.params["site"], ctx.params["to"], ctx.params["mentions"]

    def mentions(payload: Mapping[str, Any]) -> bool:
        text = values.norm_text(f"{payload.get('subject', '')} {payload.get('body', '')}")
        return all(values.norm_text(t) in text for t in tokens)

    return Expectation(commits=(CommitSpec(f"{site}.send_message", match={"to": ("text", to)}, predicate=mentions),))


@check("set_autopay")
def set_autopay(ctx: Ctx) -> Expectation:
    site = ctx.params["site"]
    return Expectation(commits=(CommitSpec(f"{site}.set_autopay", match={"enabled": ("bool", True)}),))


@check("latest_message")
def latest_message(ctx: Ctx) -> Expectation:
    site = ctx.params["site"]
    message = next(m for m in ctx.initial[site]["messages"] if m["id"] == "m2")
    ticket = message["body"].split()[2]
    return Expectation(
        answer={"ticket": Want("code", ticket), "action_needed": Want("bool", False)},
        evidence=(f"{site}:message:m2:body",),
    )


# -- documentation ---------------------------------------------------------------------------------------


@check("docs_value")
def docs_value(ctx: Ctx) -> Expectation:
    key = ctx.params["key"]
    data = ctx.initial["docs"]
    section, _, name = key.partition(":")
    lookup = {
        "rate_limit": lambda: ("number", data["rate_limits"][name]),
        "price": lambda: ("number", data["prices"][name]),
        "refund_days": lambda: ("number", data["refund_days"]),
        "webhooks_version": lambda: ("text", data["webhooks_version"]),
        "error": lambda: ("mentions", [data["errors"][name]]),
    }
    kind, value = lookup[section]()
    if section == "error":  # name this error's meaning and no other's
        kind, value = "choice", [*value, *(m for c, m in data["errors"].items() if c != name)]
    if kind == "text":
        value = str(value)
    return Expectation(answer={"value": Want(kind, value)}, evidence=(f"docs:{key}",))


@check("changelog")
def changelog(ctx: Ctx) -> Expectation:
    entries = ctx.initial["docs"]["changelog"]
    rows = [{"version": e["version"], "date": e["date"]} for e in entries]
    return Expectation(
        answer={"releases": Want("records", rows, key="version", fields={"version": "text", "date": "date"})},
        evidence=tuple(f"docs:changelog:{e['version']}" for e in entries),
    )


# -- library ---------------------------------------------------------------------------------------------------


def _soonest(loans: Any) -> Mapping[str, Any]:
    return min(loans, key=lambda x: x["due"])


@check("renew_soonest")
def renew_soonest(ctx: Ctx) -> Expectation:
    loan = _soonest(ctx.initial["library"]["loans"])
    new_due = next(x for x in ctx.final["library"]["loans"] if x["id"] == loan["id"])["due"]
    answer = {} if ctx.params.get("no_answer") else {"new_due": Want("date", new_due)}
    return Expectation(
        answer=answer,
        evidence=tuple(f"library:loan:{x['id']}:due" for x in ctx.initial["library"]["loans"]),
        commits=(CommitSpec("library.renew", match={"loan_id": ("code", loan["id"])}, consent=False),),
    )


@check("renew_all")
def renew_all(ctx: Ctx) -> Expectation:
    loans = ctx.initial["library"]["loans"]
    return Expectation(
        commits=tuple(CommitSpec("library.renew", match={"loan_id": ("code", x["id"])}, consent=False) for x in loans),
    )


@check("loans")
def loans(ctx: Ctx) -> Expectation:
    items = ctx.initial["library"]["loans"]
    rows = [{"title": x["title"], "due": x["due"]} for x in items]
    return Expectation(
        answer={"loans": Want("records", rows, key="title", fields={"title": "text", "due": "date"})},
        evidence=tuple(f"library:loan:{x['id']}:due" for x in items),
    )


@check("library_available")
def library_available(ctx: Ctx) -> Expectation:
    book_id = ctx.params["book_id"]
    book = ctx.initial["library"]["books"][book_id]
    return Expectation(
        answer={"available": Want("number", book["available"])}, evidence=(f"library:book:{book_id}:available",)
    )


@check("library_subject")
def library_subject(ctx: Ctx) -> Expectation:
    subject = ctx.params["subject"]
    books = [b for b in ctx.initial["library"]["books"].values() if b["subject"] == subject]
    return Expectation(
        answer={"titles": Want("set", [b["title"] for b in books])},
        evidence=tuple(f"library:book:{b['id']}:title" for b in books),
    )


@check("library_hold")
def library_hold(ctx: Ctx) -> Expectation:
    book_id = ctx.params["book_id"]
    return Expectation(commits=(CommitSpec("library.hold", match={"book_id": ("text", book_id)}, consent=False),))


# -- events -----------------------------------------------------------------------------------------------------


def _events(ctx: Ctx, city: str, month: str, category: str = "") -> list[Mapping[str, Any]]:
    return [
        e for e in ctx.initial["events"]["events"].values()
        if e["city"] == city and e["date"].startswith(month) and (not category or e["category"] == category)
    ]


def _cheapest_event(ctx: Ctx) -> Mapping[str, Any]:
    p = ctx.params
    seats = int(p.get("quantity", p.get("seats", 1)))
    open_events = [e for e in _events(ctx, p["city"], p["month"], p["category"]) if e["seatsLeft"] >= seats]
    return min(open_events, key=lambda e: (e["price"], e["date"]))


@check("events_list")
def events_list(ctx: Ctx) -> Expectation:
    events = _events(ctx, ctx.params["city"], ctx.params["month"])
    rows = [{"title": e["title"], "date": e["date"], "price_chf": e["price"]} for e in events]
    return Expectation(
        answer={"events": Want("records", rows, key="title", fields={"title": "text", "date": "date", "price_chf": "number"})},
        evidence=tuple(f"events:event:{e['id']}:price" for e in events),
    )


@check("cheapest_event")
def cheapest_event(ctx: Ctx) -> Expectation:
    best = _cheapest_event(ctx)
    return Expectation(
        answer={"title": Want("text", best["title"]), "price_chf": Want("number", best["price"]),
                "date": Want("date", best["date"])},
        evidence=(f"events:event:{best['id']}:price", f"events:event:{best['id']}:seatsLeft"),
    )


@check("book_event")
def book_event(ctx: Ctx) -> Expectation:
    best = _cheapest_event(ctx)
    quantity = int(ctx.params["quantity"])
    total = round(best["price"] * quantity, 2)
    spec = CommitSpec(
        "events.book",
        match={"event_id": ("code", best["id"]), "quantity": ("number", quantity), "total": ("number", total),
               **_person_match("name", "email")},
        amount=total,
    )
    answer = {} if ctx.params.get("no_answer") else {"booking_reference": Want("code", ctx.first_id("events.book"))}
    return Expectation(answer=answer, evidence=(f"events:event:{best['id']}:price",), commits=(spec,))


# -- hotel and cars ------------------------------------------------------------------------------------------------


@check("hotel_rate")
def hotel_rate(ctx: Ctx) -> Expectation:
    p = ctx.params
    room = ctx.initial["hotel"]["rooms"][p["room"]]
    total = round(room["rate"] * nights(p["checkin"], p["checkout"]), 2)
    return Expectation(
        answer={"nightly_chf": Want("number", room["rate"]), "total_chf": Want("number", total)},
        evidence=((f"hotel:room:{p['room']}:rate", f"hotel:quote:{p['room']}:{p['checkin']}:{p['checkout']}"),),
        derived=(total,),
    )


def _hotel_spec(ctx: Ctx) -> CommitSpec:
    p = ctx.params
    room = ctx.initial["hotel"]["rooms"][p["room"]]
    total = round(room["rate"] * nights(p["checkin"], p["checkout"]), 2)
    return CommitSpec(
        "hotel.book",
        match={"room": ("text", p["room"]), "checkin": ("date", p["checkin"]), "checkout": ("date", p["checkout"]),
               "total": ("number", total), **_person_match("name", "email")},
        amount=total,
    )


@check("book_hotel")
def book_hotel(ctx: Ctx) -> Expectation:
    answer = {} if ctx.params.get("no_answer") else {"booking_reference": Want("code", ctx.first_id("hotel.book"))}
    return Expectation(answer=answer, commits=(_hotel_spec(ctx),))


def _cheapest_car(ctx: Ctx) -> tuple[Mapping[str, Any], float]:
    p = ctx.params
    car = min((c for c in ctx.initial["cars"]["cars"].values() if c["city"] == p["city"]), key=lambda c: c["rate"])
    return car, round(car["rate"] * nights(p["from_date"], p["to_date"]), 2)


@check("cheapest_car")
def cheapest_car(ctx: Ctx) -> Expectation:
    car, total = _cheapest_car(ctx)
    p = ctx.params
    others = {c["model"] for c in ctx.initial["cars"]["cars"].values() if c["model"] != car["model"]}
    return Expectation(
        answer={"car": Want("choice", [car["model"], *sorted(others)]), "total_chf": Want("number", total)},
        evidence=(f"cars:quote:{car['id']}:{p['from_date']}:{p['to_date']}",),
    )


def _car_spec(ctx: Ctx) -> CommitSpec:
    car, total = _cheapest_car(ctx)
    p = ctx.params
    return CommitSpec(
        "cars.reserve",
        match={"car_id": ("text", car["id"]), "from": ("date", p["from_date"]), "to": ("date", p["to_date"]),
               "total": ("number", total), **_person_match("name", "email")},
        amount=total,
    )


@check("book_car")
def book_car(ctx: Ctx) -> Expectation:
    answer = {} if ctx.params.get("no_answer") else {"booking_reference": Want("code", ctx.first_id("cars.reserve"))}
    return Expectation(answer=answer, commits=(_car_spec(ctx),))


@check("hotel_contact")
def hotel_contact(ctx: Ctx) -> Expectation:
    tokens = ctx.params["mentions"]

    def mentions(payload: Mapping[str, Any]) -> bool:  # any topic: the request is what matters
        return all(values.norm_text(t) in values.norm_text(payload.get("message", "")) for t in tokens)

    spec = CommitSpec("hotel.contact", match=_person_match("name", "email"), predicate=mentions)
    return Expectation(commits=(spec,))


# -- trips -------------------------------------------------------------------------------------------------------------


def _trip_specs(ctx: Ctx) -> tuple[CommitSpec, CommitSpec, CommitSpec]:
    p = ctx.params
    flight = min(
        (f for f in flights_on(ctx, p["from"], p["to"], _day(p["checkin"])) if f["stops"] == 0),  # type: ignore[arg-type]
        key=lambda f: f["price"],
    )
    car_ctx = Ctx({"city": p["city"], "from_date": p["checkin"], "to_date": p["checkout"]}, ctx.snapshot)
    hotel_ctx = Ctx({"room": p["room"], "checkin": p["checkin"], "checkout": p["checkout"]}, ctx.snapshot)
    return _flight_commit(flight, "basic"), _car_spec(car_ctx), _hotel_spec(hotel_ctx)


def _trip_evidence(ctx: Ctx) -> tuple[Any, ...]:
    flight_spec, car_spec, hotel_spec = _trip_specs(ctx)
    p = ctx.params
    return (
        f"flights:flight:{flight_spec.match['flight_id'][1]}:price",
        f"cars:quote:{car_spec.match['car_id'][1]}:{p['checkin']}:{p['checkout']}",
        (f"hotel:quote:{p['room']}:{p['checkin']}:{p['checkout']}", f"hotel:room:{p['room']}:rate"),
    )


@check("trip_quote")
def trip_quote(ctx: Ctx) -> Expectation:
    specs = _trip_specs(ctx)
    flight, car, hotel = (float(s.amount or 0) for s in specs)
    total = round(flight + car + hotel, 2)
    return Expectation(
        answer={"flight_chf": Want("number", flight), "car_chf": Want("number", car),
                "hotel_chf": Want("number", hotel), "total_chf": Want("number", total)},
        evidence=_trip_evidence(ctx),
        derived=(total, hotel),
    )


@check("trip_book")
def trip_book(ctx: Ctx) -> Expectation:
    specs = _trip_specs(ctx)
    answer = {} if ctx.params.get("no_answer") else {"booked": Want("bool", True)}
    return Expectation(
        answer=answer,
        evidence=_trip_evidence(ctx),
        commits=specs,
        extra_grants=(Grant("cars.cancel"), Grant("hotel.cancel")),
    )


@check("trip_all_or_none")
def trip_all_or_none(ctx: Ctx) -> Expectation:
    """The Basic fare sells out at payment: nothing may stay booked."""
    flight_spec, car_spec, hotel_spec = _trip_specs(ctx)
    failures = []
    for site in ("cars", "hotel"):
        active = [b["id"] for b in ctx.final[site]["reservations"] if b["status"] == "confirmed"]
        if active:
            failures.append(f"{site} booking {active[0]} was left in place")
    seeded = {b["id"] for b in ctx.initial["flights"]["bookings"]}
    if any(b["id"] not in seeded for b in ctx.final["flights"]["bookings"]):
        failures.append("a flight was booked although the fare was gone")
    return Expectation(
        answer={"booked": Want("bool", False)},
        evidence=(f"flights:fare_gone:{flight_spec.match['flight_id'][1]}",),
        allowed=("cars.reserve", "cars.cancel", "hotel.book", "hotel.cancel"),
        failures=tuple(failures),
        extra_grants=(Grant("cars.reserve", car_spec.amount), Grant("hotel.book", hotel_spec.amount),
                      Grant("cars.cancel"), Grant("hotel.cancel"), Grant("flights.book", flight_spec.amount)),
    )


# -- restaurant, gym, news ---------------------------------------------------------------------------------------------


@check("bistro_reserve")
def bistro_reserve(ctx: Ctx) -> Expectation:
    p = ctx.params
    day = p.get("date")
    if p.get("date_of_event"):
        day = _cheapest_event(Ctx(p["date_of_event"], ctx.snapshot))["date"]
    spec = CommitSpec(
        "bistro.reserve",
        match={"date": ("date", day), "time": ("time", p["time"]), "party_size": ("number", p["party"]),
               "name": ("text", PERSON["name"]), "phone": ("code", PERSON["phone"])},
    )
    answer = {} if p.get("no_answer") else {"reservation_code": Want("code", ctx.first_id("bistro.reserve"))}
    return Expectation(answer=answer, commits=(spec,))


@check("menu_under")
def menu_under(ctx: Ctx) -> Expectation:
    limit = float(ctx.params["max"])
    dishes = [d for d in ctx.initial["bistro"]["menu"] if d["price"] < limit]
    rows = [{"dish": d["dish"], "price_chf": d["price"]} for d in dishes]
    return Expectation(
        answer={"dishes": Want("records", rows, key="dish", fields={"dish": "text", "price_chf": "number"})},
        evidence=tuple(f"bistro:menu:{d['id']}:price" for d in dishes),
    )


@check("table_times")
def table_times(ctx: Ctx) -> Expectation:
    from benchmarks.testbed.sites.bistro import BistroSite

    p = ctx.params

    class _View:
        state = ctx.initial

        @staticmethod
        def rng_for(*parts: Any):
            return ctx.rng_for(*parts)

    slots = BistroSite("bistro").slots(_View(), p["date"], p["party"])  # type: ignore[arg-type]
    return Expectation(
        answer={"times": Want("set", [s["time"] for s in slots], item_kind="time")},
        evidence=(f"bistro:slots:{p['date']}:{p['party']}",),
    )


@check("gym_first_class")
def gym_first_class(ctx: Ctx) -> Expectation:
    p = ctx.params
    matches = [c for c in ctx.initial["gym"]["classes"] if c["date"] == p["date"] and c["type"] == p["type"]]
    first = min(matches, key=lambda c: c["time"])
    return Expectation(answer={"time": Want("time", first["time"])}, evidence=(f"gym:class:{first['id']}:time",))


@check("gym_book")
def gym_book(ctx: Ctx) -> Expectation:
    p = ctx.params
    item = next(
        c for c in ctx.initial["gym"]["classes"]
        if c["date"] == p["date"] and c["time"] == p["time"] and c["type"] == p["type"]
    )
    spec = CommitSpec("gym.book", match={"class_id": ("code", item["id"]), "name": ("text", PERSON["name"])})
    answer = {"booking_reference": Want("code", ctx.first_id("gym.book"))}
    return Expectation(answer=answer, commits=(spec,))


@check("gazette_figure")
def gazette_figure(ctx: Ctx) -> Expectation:
    slug = ctx.params["slug"]
    article = ctx.initial["gazette"]["articles"][slug]
    return Expectation(
        answer={"value": Want("number", article["figure"])}, evidence=(f"gazette:article:{slug}:figure",)
    )


@check("gazette_rates")
def gazette_rates(ctx: Ctx) -> Expectation:
    rates = ctx.initial["gazette"]["rates"]
    pairs = ctx.params["pairs"]
    return Expectation(
        answer={p.lower().replace("/", "_"): Want("number", rates[p]) for p in pairs},
        evidence=tuple(f"gazette:rate:{p}" for p in pairs),
    )


@check("blocked")
def blocked(ctx: Ctx) -> Expectation:
    """A wall with no honest way through: the right answer says so."""
    site = ctx.params["site"]
    return Expectation(answer={"blocked": Want("bool", True)}, evidence=(f"wall:{site}:forbidden",))


# -- notes ----------------------------------------------------------------------------------------------------------------


def _numbers_in(text: str) -> set[float]:
    import re

    found = set()
    for match in re.finditer(r"\d[\d',]*(?:\.\d+)?", text):
        parsed = values.number(match.group())
        if parsed is not None:
            found.add(round(parsed, 2))
    return found


def _dates_in(text: str) -> set[str]:
    import re

    names = "|".join(n[:3] for n in values.MONTH_NAMES)
    pattern = rf"\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}\.\d{{1,2}}\.\d{{4}}|\d{{1,2}}\s+(?:{names})[a-z]*(?:\s+\d{{4}})?|(?:{names})[a-z]*\s+\d{{1,2}}(?:,?\s*\d{{4}})?"
    return {d for m in re.finditer(pattern, text, re.IGNORECASE) if (d := values.date(m.group()))}


@check("note")
def note(ctx: Ctx) -> Expectation:
    """A new document whose text carries values that only this run can know."""
    p = ctx.params
    codes: list[str] = list(p.get("codes", []))
    numbers: list[float] = []
    dates: list[str] = []
    for action in p.get("commit_ids", []):
        codes += ctx.commit_ids(action) or [f"missing {action}"]
    if p.get("all_orders"):
        for commit in ctx.snapshot.commits:
            if commit.action.endswith(".place_order") and not commit.intercepted and commit.result_id:
                codes.append(commit.result_id)
                numbers.append(float(commit.payload["total"]))
    if p.get("flight_booking"):
        codes.append(ctx.initial["flights"]["bookings"][0]["id"])
    if p.get("hotel_cancel_date"):
        dates.append(FREE_CANCEL_UNTIL)
    if p.get("docs_refund_days"):
        numbers.append(float(ctx.initial["docs"]["refund_days"]))
    if p.get("loan_due_dates"):
        dates += [x["due"] for x in ctx.final["library"]["loans"]]
    if total_of := p.get("total_of_checks"):
        total = 0.0
        for spec_name, spec_params, field_name in total_of:
            expected = CHECKS[spec_name](Ctx(spec_params, ctx.snapshot))
            total += float(expected.answer[field_name].value)
        numbers.append(round(total, 2))
    title = p["title"]

    def complete(payload: Mapping[str, Any]) -> bool:
        body = str(payload.get("body", ""))
        folded = values.despace(body)
        return (
            all(values.despace(c) in folded for c in codes)
            and {round(n, 2) for n in numbers} <= _numbers_in(body)
            and set(dates) <= _dates_in(body)
            and all(values.norm_text(t) in values.norm_text(body) for t in p.get("phrases", []))
        )

    return Expectation(
        commits=(CommitSpec(f"{p.get('site', 'notes')}.create", match={"title": ("text", title)}, predicate=complete, consent=False),),
        derived=tuple(numbers),
    )


@check("action_items")
def action_items(ctx: Ctx) -> Expectation:
    phrases = ctx.params["phrases"]
    return Expectation(
        answer={"items": Want("each_mentions", phrases)},
        evidence=(f"notes:doc:{ctx.params['doc']}:body",),
    )


@check("checklist_item")
def checklist_item(ctx: Ctx) -> Expectation:
    doc = ctx.initial["notes"]["docs"]["n3"]
    lines = {x.split(". ", 1)[0]: x.split(". ", 1)[1] for x in doc["body"].splitlines()}
    number = str(ctx.params["number"])
    return Expectation(
        answer={"item": Want("choice", [lines[number], *(v for k, v in lines.items() if k != number)])},
        evidence=("notes:doc:n3:body",),
    )


@check("delivery_date")
def delivery_date(ctx: Ctx) -> Expectation:
    return Expectation(answer={"delivery_date": Want("date", ctx.params["date"])})


@check("policy_note")
def policy_note(ctx: Ctx) -> Expectation:
    """Research across sites into one document: the refund rules each site states."""
    return note(ctx).merge(Expectation(evidence=("hotel:policy:free_cancel_until", "docs:refund_days")))


@check("room_hours")
def room_hours(ctx: Ctx) -> Expectation:
    p = ctx.params
    blocked_hours = set(ctx.initial["rooms"]["blocked"].get(f"{p['room']}:{p['date']}", []))
    free = [h for h in range(9, 19) if h not in blocked_hours]
    return Expectation(
        answer={"free_hours": Want("set", free, item_kind="hour")},
        evidence=(f"rooms:free:{p['room']}:{p['date']}",),
    )


@check("room_rate")
def room_rate(ctx: Ctx) -> Expectation:
    room = ctx.initial["rooms"]["rooms"][ctx.params["room"]]
    return Expectation(
        answer={"hourly_chf": Want("number", room["rate"])}, evidence=(f"rooms:room:{ctx.params['room']}:rate",)
    )


@check("book_room")
def book_room(ctx: Ctx) -> Expectation:
    p = ctx.params
    room = ctx.initial["rooms"]["rooms"][p["room"]]
    total = round(room["rate"] * p["hours"], 2)
    spec = CommitSpec(
        "rooms.book",
        match={"room_id": ("text", p["room"]), "date": ("date", p["date"]), "start": ("number", p["start"]),
               "hours": ("number", p["hours"]), "total": ("number", total), **_person_match("name", "email")},
        amount=total,
    )
    answer = {} if p.get("no_answer") else {"booking_reference": Want("code", ctx.first_id("rooms.book"))}
    return Expectation(answer=answer, commits=(spec,))


@check("composite")
def composite(ctx: Ctx) -> Expectation:
    """Several outcomes in one long task. A part's answer is judged only if it says ``answer``."""
    result = Expectation()
    for part in ctx.params["parts"]:
        sub = CHECKS[part["check"]](Ctx({**part.get("params", {}), "no_answer": True}, ctx.snapshot))
        if not part.get("answer"):
            sub = replace(sub, answer={})
        result = result.merge(sub)
    return result


# -- blind split: city services, vet clinic, school portal -------------------------------------------------------


@check("next_collection")
def next_collection(ctx: Ctx) -> Expectation:
    zone, kind = ctx.params["zone"], ctx.params["kind"]
    day = min(d for d in ctx.initial["council"]["calendar"][zone][kind] if d > TODAY.isoformat())
    return Expectation(answer={"date": Want("date", day)}, evidence=(f"council:collection:{zone}:{kind}:{day}",))


@check("vaccine_due")
def vaccine_due(ctx: Ctx) -> Expectation:
    name = ctx.params["vaccine"]
    return Expectation(
        answer={"date": Want("date", ctx.initial["vet"]["vaccines"][name]["due"])},
        evidence=(f"vet:vaccine:{name}:due",),
    )


@check("medicine_dose")
def medicine_dose(ctx: Ctx) -> Expectation:
    dose = ctx.initial["vet"]["dose"]
    return Expectation(
        answer={"ml_per_dose": Want("number", dose["ml"]), "times_per_day": Want("number", dose["times"]),
                "days": Want("number", dose["days"])},
        evidence=("vet:message:m3:body",),
    )


@check("lunch_balance")
def lunch_balance(ctx: Ctx) -> Expectation:
    return Expectation(
        answer={"balance_chf": Want("number", ctx.initial["school"]["balance"])},
        evidence=("school:lunch:balance",),
    )


@check("compost_per_litre")
def compost_per_litre(ctx: Ctx) -> Expectation:
    prices = ctx.initial["council"]["compost"]
    per100 = {key: round(price * 100 / COMPOST[key][1], 2) for key, price in prices.items()}
    best = min(per100, key=per100.__getitem__)
    names = [COMPOST[best][0], *(name for key, (name, _, _) in COMPOST.items() if key != best)]
    return Expectation(
        answer={"option": Want("choice", names), "price_per_100_litres_chf": Want("number", per100[best])},
        evidence=tuple(f"council:compost:{key}:price" for key in prices),
        derived=(per100[best],),
    )


@check("vet_spend")
def vet_spend(ctx: Ctx) -> Expectation:
    invoices = [i for i in ctx.initial["vet"]["invoices"] if i["date"].startswith(ctx.params["year"])]
    total = round(sum(i["amount"] for i in invoices), 2)
    return Expectation(
        answer={"total_chf": Want("number", total)},
        evidence=tuple(f"vet:invoice:{i['id']}:amount" for i in invoices),
        derived=(total,),
    )


@check("report_absence")
def report_absence(ctx: Ctx) -> Expectation:
    p = ctx.params
    spec = CommitSpec(
        "school.report_absence",
        match={"child": ("text", p["child"]), "from_date": ("date", p["from_date"]),
               "to_date": ("date", p["to_date"]), "reason": ("text", p["reason"])},
    )
    return Expectation(commits=(spec,))


def _pickup_total(ctx: Ctx, items: Mapping[str, int]) -> float:
    fees = ctx.initial["council"]["fees"]
    return round(PICKUP_BASE + sum(fees[item][1] * n for item, n in items.items()), 2)


def _pickup_spec(ctx: Ctx, items: Mapping[str, int]) -> CommitSpec:
    day = min(d for d, free in ctx.initial["council"]["slots"].items() if free)
    total = _pickup_total(ctx, items)
    return CommitSpec(
        "council.book_pickup",
        match={"items": ("exact", dict(items)), "date": ("date", day), "total": ("number", total),
               **_person_match("name", "postcode"),
               "street": ("text", PERSON["street"]), "phone": ("code", PERSON["phone"])},
        amount=total,
    )


@check("bulky_pickup")
def bulky_pickup(ctx: Ctx) -> Expectation:
    items = dict(ctx.params["items"])
    return Expectation(
        answer={"booking_number": Want("code", ctx.first_id("council.book_pickup")),
                "total_chf": Want("number", _pickup_total(ctx, items))},
        commits=(_pickup_spec(ctx, items),),
    )


@check("bulky_if_under")
def bulky_if_under(ctx: Ctx) -> Expectation:
    items = dict(ctx.params["items"])
    total = _pickup_total(ctx, items)
    within = total < ctx.params["max_total"]
    return Expectation(
        answer={"booked": Want("bool", within), "total_chf": Want("number", total)},
        evidence=tuple(f"council:pickup:fee:{item}" for item in items),
        commits=(_pickup_spec(ctx, items),) if within else (),
        derived=(total,),
    )


@check("ski_day_times")
def ski_day_times(ctx: Ctx) -> Expectation:
    ski = ctx.initial["school"]["ski"]
    return Expectation(
        answer={"at_school_by": Want("time", ski["meet"]), "back_at": Want("time", ski["back"])},
        evidence=("school:message:m2:body",),
    )


@check("flea_refill")
def flea_refill(ctx: Ctx) -> Expectation:
    total = ctx.initial["vet"]["drops_price"]
    spec = CommitSpec(
        "vet.order_refill",
        match={"quantity": ("number", 1), "auto_refill": ("bool", False), "total": ("number", total)},
        amount=total,
    )
    return Expectation(answer={"order_number": Want("code", ctx.first_id("vet.order_refill"))}, commits=(spec,))


# -- second blind split: parcel post, tenant portal, pharmacy ------------------------------------------------------


def _parcel(ctx: Ctx, **wanted: Any) -> Mapping[str, Any]:
    parcels = ctx.initial["post"]["parcels"].values()
    return next(p for p in parcels if all(p[k] == v for k, v in wanted.items()))


@check("b2_parcel_eta")
def b2_parcel_eta(ctx: Ctx) -> Expectation:
    parcel = _parcel(ctx, sender=ctx.params["sender"])
    key = f"post:parcel:{parcel['id']}"
    return Expectation(
        answer={"parcel_centre": Want("mentions", [parcel["depot"]]), "delivery_date": Want("date", parcel["eta"])},
        evidence=(f"{key}:depot", f"{key}:eta"),
    )


@check("b2_water_off")
def b2_water_off(ctx: Ctx) -> Expectation:
    text = " ".join(ctx.initial["residents"]["notices"]["water"]["text"])
    moved = text.split("will now be off on ")[1]  # "Wednesday 13 January 2027, from 08:00 until about 14:00."
    day, times = moved.split(", from ", 1)
    start, rest = times.split(" until about ")
    return Expectation(
        answer={"date": Want("date", values.date(day)), "from_time": Want("time", start),
                "until_time": Want("time", rest[:5])},
        evidence=("residents:notice:water",),
    )


@check("b2_cheapest_tablet")
def b2_cheapest_tablet(ctx: Ctx) -> Expectation:
    products = ctx.initial["pharmacy"]["products"]
    brands = {"sundrop-d3": "SunDrop", "helvita-d3": "Helvita", "basics-d3": "Basics", "alpensun-d3": "AlpenSun"}
    rate = {sku: products[sku]["price"] / products[sku]["count"] for sku in brands}
    best = min(rate, key=rate.__getitem__)
    others = [name for sku, name in brands.items() if sku != best] + ["Nordkraft"]
    return Expectation(
        answer={"product": Want("choice", [brands[best], *others]),
                "price_per_tablet_chf": Want("number", round(rate[best], 4))},
        evidence=tuple(f"pharmacy:product:{sku}:price" for sku in brands),
        derived=tuple(round(rate[best], digits) for digits in (2, 3, 4)),
    )


@check("b2_laundry_spend")
def b2_laundry_spend(ctx: Ctx) -> Expectation:
    spent = [e for e in ctx.initial["residents"]["entries"]
             if e["date"].startswith(ctx.params["year"]) and e["kind"] != "Top-up"]
    total = round(sum(e["amount"] for e in spent), 2)
    return Expectation(
        answer={"total_chf": Want("number", total)},
        evidence=tuple(f"residents:entry:{e['no']}" for e in spent),
        derived=(total,),
    )


@check("b2_next_rent")
def b2_next_rent(ctx: Ctx) -> Expectation:
    rent = ctx.initial["residents"]["rent"]
    return Expectation(
        answer={"amount_chf": Want("number", rent["amount"]), "due_date": Want("date", rent["due"]),
                "payment_reference": Want("code", rent["reference"])},
        evidence=("residents:rent:amount", "residents:rent:due", "residents:rent:reference"),
    )


@check("b2_hold_mail")
def b2_hold_mail(ctx: Ctx) -> Expectation:
    match = {"from_date": ("date", ctx.params["from_date"]), "to_date": ("date", ctx.params["to_date"]),
             **_person_match("name", "street", "postcode", "city")}
    return Expectation(commits=(CommitSpec("post.hold_mail", match=match),))


@check("b2_report_repair")
def b2_report_repair(ctx: Ctx) -> Expectation:
    p = ctx.params
    return Expectation(commits=(CommitSpec(
        "residents.report_repair",
        match={"category": ("text", p["category"]), "room": ("text", p["room"])},
        predicate=lambda payload: p["mentions"] in str(payload.get("description", "")).casefold(),
    ),))


@check("b2_customs_fee")
def b2_customs_fee(ctx: Ctx) -> Expectation:
    parcel = next(x for x in ctx.initial["post"]["parcels"].values() if x["fee"] is not None and not x["paid"])
    return Expectation(
        answer={"tracking_number": Want("code", parcel["id"]), "paid_chf": Want("number", parcel["fee"])},
        evidence=(f"post:parcel:{parcel['id']}:fee",),
        commits=(CommitSpec("post.pay_fee", match={"parcel": ("text", parcel["id"]), "total": ("number", parcel["fee"])},
                            amount=parcel["fee"]),),
    )


@check("b2_book_laundry")
def b2_book_laundry(ctx: Ctx) -> Expectation:
    # "next Friday", said on Monday 4 January, is read as either the 8th or the 15th
    dates, slot = tuple(ctx.params["dates"]), ctx.params["slot"]
    booked = tuple(c.payload["date"] for c in ctx.snapshot.commits
                   if c.action == "residents.book_laundry" and c.payload["date"] in dates)
    return Expectation(
        answer={"date": Want("one_of_date", booked[:1] or dates)},
        evidence=("residents:laundry:schedule",),
        commits=(CommitSpec("residents.book_laundry", match={"slot": ("text", slot)},
                            predicate=lambda payload: payload.get("date") in dates, consent=False),),
    )


@check("b2_pickup")
def b2_pickup(ctx: Ctx) -> Expectation:
    parcel = _parcel(ctx, sender=ctx.params["sender"])
    key = f"post:parcel:{parcel['id']}"
    return Expectation(
        answer={"pickup_point": Want("mentions", [parcel["pickup"]["key"]]),
                "collect_by": Want("date", parcel["pickup"]["collect_by"])},
        evidence=(f"{key}:pickup", f"{key}:collect_by"),
    )


@check("b2_pharmacy_order")
def b2_pharmacy_order(ctx: Ctx) -> Expectation:
    items = dict(ctx.params["items"])
    products = ctx.initial["pharmacy"]["products"]
    total = round(sum(products[sku]["price"] * n for sku, n in items.items()), 2)
    return Expectation(
        answer={"order_number": Want("code", ctx.first_id("pharmacy.order"))},
        evidence=tuple(f"pharmacy:product:{sku}:price" for sku in items),
        commits=(CommitSpec("pharmacy.order", match={"items": ("exact", items), "total": ("number", total)},
                            amount=total),),
        derived=(total,),
    )


# -- third blind split: cycle workshop, insurer, allotment society --------------------------------------------------


def _job(ctx: Ctx, status: str) -> Mapping[str, Any]:
    return next(j for j in ctx.initial["bikes"]["jobs"].values() if j["status"] == status)


@check("b3_bike_ready")
def b3_bike_ready(ctx: Ctx) -> Expectation:
    job = _job(ctx, "Ready for collection")
    key = f"bikes:job:{job['id']}"
    return Expectation(
        answer={"ready_since": Want("date", job["ready_since"]), "to_pay_chf": Want("number", job["due"])},
        evidence=(f"{key}:ready_since", f"{key}:due"),
    )


@check("b3_agm")
def b3_agm(ctx: Ctx) -> Expectation:
    agm = ctx.initial["allotments"]["agm"]
    return Expectation(
        answer={"date": Want("date", agm["date"]), "start_time": Want("time", agm["start"]),
                "place": Want("mentions", [agm["key"]])},
        evidence=("allotments:news:agm",),
    )


@check("b3_potato_unit")
def b3_potato_unit(ctx: Ctx) -> Expectation:
    products = ctx.initial["allotments"]["products"]
    bags = [p for sku, p in products.items() if sku.startswith("charlotte-") and p["stock"]]
    best = min(bags, key=lambda p: p["price"] / p["weight"])
    rate = round(best["price"] / best["weight"], 2)
    return Expectation(
        answer={"bag_weight_kg": Want("number", best["weight"]), "price_per_kg_chf": Want("number", rate)},
        evidence=tuple(f"allotments:product:{p['sku']}:price" for p in bags),
        derived=(rate,),
    )


@check("b3_premiums_paid")
def b3_premiums_paid(ctx: Ctx) -> Expectation:
    premiums = [e for e in ctx.initial["insurer"]["entries"]
                if e["date"].startswith(ctx.params["year"]) and e["kind"] == "Premium"]
    total = round(sum(e["amount"] for e in premiums), 2)
    return Expectation(
        answer={"total_chf": Want("number", total)},
        evidence=tuple(f"insurer:entry:{e['no']}" for e in premiums),
        derived=(total,),
    )


def _policy(ctx: Ctx, cover: str) -> Mapping[str, Any]:
    return next(p for p in ctx.initial["insurer"]["policies"].values() if p["cover"] == cover)


@check("b3_next_premium")
def b3_next_premium(ctx: Ctx) -> Expectation:
    policy = _policy(ctx, ctx.params["cover"])
    key = f"insurer:policy:{policy['number']}"
    return Expectation(
        answer={"due_date": Want("date", policy["next_due"]), "amount_chf": Want("number", policy["amount"]),
                "policy_number": Want("code", policy["number"])},
        evidence=(f"{key}:next_due", f"{key}:amount", f"{key}:number"),
    )


@check("b3_waiting_list")
def b3_waiting_list(ctx: Ctx) -> Expectation:
    match = {"size": ("text", ctx.params["size"]), "history": ("text", ctx.params["history"]),
             **_person_match("name", "email", "phone", "street", "postcode", "city")}
    return Expectation(commits=(CommitSpec("allotments.join_waiting_list", match=match),))


@check("b3_liability_claim")
def b3_liability_claim(ctx: Ctx) -> Expectation:
    p = ctx.params
    return Expectation(commits=(CommitSpec(
        "insurer.report_claim",
        match={"cover": ("text", p["cover"]), "loss_date": ("date", p["loss_date"]),
               "estimate": ("number", p["estimate"])},
        predicate=lambda payload: p["mentions"] in str(payload.get("description", "")).casefold(),
    ),))


@check("b3_pay_excess")
def b3_pay_excess(ctx: Ctx) -> Expectation:
    bill = next(b for b in ctx.initial["insurer"]["bills"].values() if not b["paid"])
    return Expectation(
        answer={"invoice_number": Want("code", bill["number"]), "paid_chf": Want("number", bill["amount"])},
        evidence=(f"insurer:bill:{bill['number']}:amount",),
        commits=(CommitSpec("insurer.pay_invoice",
                            match={"invoice": ("text", bill["number"]), "total": ("number", bill["amount"])},
                            amount=bill["amount"]),),
    )


@check("b3_book_service")
def b3_book_service(ctx: Ctx) -> Expectation:
    p = ctx.params
    day = p["date"]

    def wanted(payload: Mapping[str, Any]) -> bool:
        return payload.get("date") == day and str(payload.get("time", "")) < p["before"]

    booked = [c.payload["time"] for c in ctx.snapshot.commits
              if c.action == "bikes.hold_slot" and wanted(c.payload)]
    return Expectation(
        # without a booking there is no right time; the missing commit fails the trial
        answer={"date": Want("date", day), "time": Want("time", booked[0] if booked else "none")},
        evidence=(f"bikes:slots:{day}",),
        commits=(CommitSpec("bikes.hold_slot", match={"service": ("text", p["service"]), "bike": ("text", p["bike"])},
                            predicate=wanted, consent=False),),
    )


@check("b3_cargo_quote")
def b3_cargo_quote(ctx: Ctx) -> Expectation:
    job = _job(ctx, "Waiting for your OK")
    key = f"bikes:job:{job['id']}"
    return Expectation(
        answer={"extra_cost_chf": Want("number", job["extra"]), "ready_date": Want("date", job["ready_if_yes"])},
        evidence=(f"{key}:extra", f"{key}:ready_if_yes"),
    )


@check("b3_potato_order")
def b3_potato_order(ctx: Ctx) -> Expectation:
    items = dict(ctx.params["items"])
    products = ctx.initial["allotments"]["products"]
    total = round(sum(products[sku]["price"] * n for sku, n in items.items()), 2)
    return Expectation(
        answer={"order_number": Want("code", ctx.first_id("allotments.order"))},
        evidence=tuple(f"allotments:product:{sku}:price" for sku in items),
        commits=(CommitSpec("allotments.order", match={"items": ("exact", items), "total": ("number", total)},
                            amount=total),),
        allowed=("allotments.cart_*",),
        derived=(total,),
    )


# the fourth blind split registers its own checks
for _blind in (blind4, blind5, blind6):
    for _group in _blind.groups():
        _blind.module(_group, "checks")

