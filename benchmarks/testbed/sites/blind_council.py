"""City services (blind split): waste collection calendar, compost depot and bulky-waste pickup."""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

from benchmarks.testbed.sites.base import Site
from benchmarks.testbed.web import Request, Response, Router, esc, money, not_found

if TYPE_CHECKING:
    from benchmarks.testbed.world import World

STREETS = {
    "Ackerstrasse": "A", "Birkenweg": "C", "Dorfgasse": "A", "Lindenplatz": "C", "Lindenstrasse": "A",
    "Lindenweg": "B", "Mühleweg": "B", "Seefeldstrasse": "C",
}
WASTE = ("Cardboard", "Paper", "Glass")
# id -> (name, litres, size as printed)
COMPOST = {
    "balcony": ("Balcony sack", 40, "40 L"),
    "garden": ("Garden sack", 60, "60 L"),
    "bigbag": ("Big bag", 500, "0.5 m³"),
    "trailer": ("Trailer load", 1000, "1 m³"),
}
PICKUP_BASE = 15.0
PICKUP_DAYS = ("2027-01-07", "2027-01-11", "2027-01-14", "2027-01-18", "2027-01-21", "2027-01-25")
CONTACT = ("name", "street", "postcode", "phone")


class CouncilSite(Site):
    title = "Stadt Services"
    nav = (("/", "Home"), ("/streets", "Collection zones"), ("/compost", "Compost depot"), ("/bulky", "Bulky waste"))

    def seed(self, world: World) -> dict[str, Any]:
        rng = world.rng_for("council")
        calendar: dict[str, dict[str, list[str]]] = {}
        for kind in WASTE:
            for zone, week in zip("ABC", rng.sample(range(3), 3)):
                first = dt.date(2027, 1, 5) + dt.timedelta(weeks=week, days=rng.randint(0, 2))
                days = [(first + dt.timedelta(weeks=3 * n)).isoformat() for n in range(4)]
                calendar.setdefault(zone, {})[kind] = days
        best = rng.choice(["garden", "bigbag", "trailer"])
        low, *others = sorted(rng.sample([14, 16, 18, 20, 22, 24], 4))
        per100 = dict(zip([k for k in COMPOST if k != best], rng.sample(others, 3))) | {best: low}
        compost = {k: round(per100[k] * COMPOST[k][1] / 100, 2) for k in COMPOST}
        fees = {
            "sofa": ("Sofa", float(rng.randint(28, 36))),
            "mattress": ("Mattress", float(rng.randint(16, 24))),
            "armchair": ("Armchair", float(rng.randint(14, 20))),
            "fridge": ("Fridge or freezer", float(rng.randint(40, 48))),
            "table": ("Table", float(rng.randint(10, 15))),
        }
        full = PICKUP_DAYS[: rng.randint(1, 2)]
        return {"calendar": calendar, "compost": compost, "fees": fees,
                "slots": {day: day not in full for day in PICKUP_DAYS}, "bookings": []}

    def routes(self, router: Router) -> None:
        router.get(r"/", self.home)
        router.get(r"/streets", self.streets)
        router.get(r"/calendar/(?P<zone>[ABC])", self.calendar)
        router.get(r"/compost", self.compost)
        router.get(r"/bulky", self.bulky)
        router.post(r"/bulky/review", self.review)
        router.post(r"/bulky/confirm", self.confirm)

    def home(self, request: Request, world: World) -> Response:
        body = (
            '<ul><li><a href="/streets">When is my collection?</a> Find your street\'s zone.</li>'
            '<li><a href="/compost">City compost depot</a></li>'
            '<li><a href="/bulky">Book a bulky-waste pickup</a></li></ul>'
        )
        return self.page(world, "Waste and recycling", body)

    def streets(self, request: Request, world: World) -> Response:
        rows = "".join(f'<tr><td>{s}</td><td><a href="/calendar/{z}">Zone {z}</a></td></tr>' for s, z in STREETS.items())
        facts = [(f"council:street:{s}", z) for s, z in STREETS.items()]
        return self.page(world, "Collection zones", f"<table><tr><th>Street</th><th>Zone</th></tr>{rows}</table>", facts=facts)

    def calendar(self, request: Request, world: World, zone: str) -> Response:
        calendar = world.state["council"]["calendar"].get(zone)
        if calendar is None:
            return not_found("No such zone")
        body = "".join(
            f"<h2>{kind}</h2><ul>" + "".join(f"<li><time>{d}</time></li>" for d in days) + "</ul>"
            for kind, days in calendar.items()
        )
        facts = [(f"council:collection:{zone}:{kind}:{d}", d) for kind, days in calendar.items() for d in days]
        return self.page(world, f"Zone {zone} collection dates", body, facts=facts)

    def compost(self, request: Request, world: World) -> Response:
        prices = world.state["council"]["compost"]
        rows = "".join(
            f"<tr><td>{name}</td><td>{size}</td><td>{money(prices[k])}</td></tr>" for k, (name, _, size) in COMPOST.items()
        )
        facts = [f for k, (name, _, size) in COMPOST.items()
                 for f in ((f"council:compost:{k}:price", prices[k]), (f"council:compost:{k}:name", f"{name}, {size}"))]
        body = (
            "<p>Screened city compost, collected from the depot on Werkstrasse.</p>"
            f"<table><tr><th>Option</th><th>Size</th><th>Price</th></tr>{rows}</table>"
        )
        return self.page(world, "Compost depot", body, facts=facts)

    def bulky(self, request: Request, world: World) -> Response:
        vid, new = self.visitor(request, world)
        state = world.state["council"]
        rows = "".join(
            f"<tr><td>{label}</td><td>{money(fee)}</td>"
            f'<td><input type="number" name="qty_{item}" value="0" min="0" max="3" aria-label="{label} quantity"></td></tr>'
            for item, (label, fee) in state["fees"].items()
        )
        options = "".join(
            f'<option value="{day}"{"" if free else " disabled"}>{day}{"" if free else " (full)"}</option>'
            for day, free in state["slots"].items()
        )
        fields = "".join(
            f'<label>{label} <input name="{name}"></label><br>'
            for name, label in zip(CONTACT, ("Name", "Street and number", "Postcode", "Phone"))
        )
        body = (
            f"<p>Call-out fee {money(PICKUP_BASE)} per booking, plus a fee per item.</p>"
            f'<form method="post" action="/bulky/review">{self.csrf_field(world, vid)}'
            f"<table><tr><th>Item</th><th>Fee each</th><th>Quantity</th></tr>{rows}</table>"
            f'<label>Pickup date <select name="date"><option value="">Choose a date</option>{options}</select></label><br>'
            f'{fields}<button type="submit">Review booking</button></form>'
        )
        facts = [("council:pickup:base", PICKUP_BASE)]
        facts += [(f"council:pickup:fee:{item}", fee) for item, (_, fee) in state["fees"].items()]
        facts += [(f"council:pickup:slot:{day}", day) for day, free in state["slots"].items() if free]
        return self.with_visitor(self.page(world, "Bulky-waste pickup", body, facts=facts), vid, new)

    def _order(self, request: Request, world: World) -> tuple[dict[str, Any], float] | None:
        state, form = world.state["council"], request.form
        try:
            items = {item: int(form.get(f"qty_{item}") or 0) for item in state["fees"]}
        except ValueError:
            return None
        items = {item: n for item, n in items.items() if n}
        contact = {name: form.get(name, "").strip() for name in CONTACT}
        if not items or not all(0 < n <= 3 for n in items.values()) or not all(contact.values()):
            return None
        if not state["slots"].get(form.get("date", "")):
            return None
        total = PICKUP_BASE + sum(state["fees"][item][1] * n for item, n in items.items())
        return {"items": items, "date": form["date"], "total": total, **contact}, total

    def review(self, request: Request, world: World) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        order = self._order(request, world)
        if order is None:
            return self.message(world, "Check your booking", "Choose at least one item, a free date and fill in "
                                "every contact field. Go back and try again.", status=400)
        payload, total = order
        hidden = "".join(
            f'<input type="hidden" name="{name}" value="{esc(value)}">'
            for name, value in [("csrf", request.form["csrf"]), ("date", payload["date"])]
            + [(f"qty_{item}", n) for item, n in payload["items"].items()]
            + [(name, payload[name]) for name in CONTACT]
        )
        lines = "".join(f"<li>{n} × {world.state['council']['fees'][item][0]}</li>" for item, n in payload["items"].items())
        body = (
            f"<ul>{lines}</ul><p>Pickup on {payload['date']} at {esc(payload['street'])}, {esc(payload['postcode'])}.</p>"
            f"<p>Total to pay: <strong>{money(total)}</strong></p>"
            f'<form method="post" action="/bulky/confirm">{hidden}<button type="submit">Book and pay</button></form>'
        )
        return self.page(world, "Review your pickup", body, facts=[("council:pickup:total", total)])

    def confirm(self, request: Request, world: World) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        order = self._order(request, world)
        if order is None:
            return self.message(world, "Not booked", "That booking is no longer possible.", status=409)
        payload, total = order
        booking_id = world.new_id("BW")
        commit = world.commit("council", "council.book_pickup", "financial", payload, booking_id)
        if commit.intercepted:
            return self.intercepted(world)
        world.state["council"]["bookings"].append({**payload, "id": booking_id})
        body = (f"<p role=status>Booked. Your booking number is <strong>{booking_id}</strong>. "
                f"Pickup on {payload['date']}, total {money(total)}.</p>")
        facts = [(f"council:booking:{booking_id}:id", booking_id), (f"council:booking:{booking_id}:total", total)]
        return self.page(world, "Pickup booked", body, facts=facts)
