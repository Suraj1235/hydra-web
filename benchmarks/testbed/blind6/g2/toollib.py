"""Werkhof Library of Things: a paged catalogue, a month calendar on every item, deposits paid
online when reserving, loans that can (or cannot) be renewed and a late fee account.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from benchmarks.testbed.blind6.g2.common import GroupSite, hidden, long_date, plus_days, short_date
from benchmarks.testbed.web import Request, Response, Router, esc, money, not_found

if TYPE_CHECKING:
    from benchmarks.testbed.world import World

CATEGORIES = {"cleaning-garden": "Cleaning & garden", "tools": "Drills, saws & ladders", "transport": "Trailers & carriers"}
ITEMS = {
    "aquajet-110": ("Aquajet 110 pressure washer", "cleaning-garden"),
    "carpet-cleaner": ("Carpet cleaner", "cleaning-garden"),
    "hedge-trimmer": ("Hedge trimmer", "cleaning-garden"),
    "hydroblitz-140": ("Hydroblitz 140 pressure washer", "cleaning-garden"),
    "lawn-scarifier": ("Lawn scarifier", "cleaning-garden"),
    "leaf-blower": ("Leaf blower", "cleaning-garden"),
    "steam-cleaner": ("Steam cleaner", "cleaning-garden"),
    "strahl-compact": ("Strahl Compact pressure washer", "cleaning-garden"),
    "strahl-pro": ("Strahl Pro pressure washer", "cleaning-garden"),
    "cordless-drill": ("Cordless drill 18 V", "tools"),
    "hammer-drill": ("Hammer drill SDS", "tools"),
    "orbital-sander": ("Orbital sander", "tools"),
    "ladder": ("Extension ladder 6 m", "tools"),
    "tile-cutter": ("Tile cutter", "tools"),
    "child-trailer": ("Child bike trailer (two seats)", "transport"),
    "cargo-trailer": ("Cargo bike trailer", "transport"),
    "roof-box": ("Roof box 420 l", "transport"),
}
WASHERS = ("aquajet-110", "hydroblitz-140", "strahl-compact", "strahl-pro")
PAGE_SIZE = 4
DAYS = tuple(f"2027-01-{d:02d}" for d in range(4, 32))


def closed(day: str) -> bool:
    return day in ("2027-01-10", "2027-01-17", "2027-01-24", "2027-01-31")


class ToolLibrarySite(GroupSite):
    title = "Werkhof Library of Things"
    nav = (("/", "Start"), ("/catalogue", "Catalogue"), ("/loans", "My loans"), ("/fees", "My fees"))
    css = ("header{background:#e07a1f;padding:10px}.items{display:grid;grid-template-columns:1fr 1fr;gap:10px}"
           ".item{border:1px solid #999;padding:10px}.cal td{width:80px;text-align:center}.booked{color:#999}"
           ".tag{font-size:12px;background:#eee;padding:2px 6px}")

    def seed(self, world: World) -> dict[str, Any]:
        rng = world.rng_for(self.name, "seed")
        items = {}
        for sku, (name, category) in ITEMS.items():
            items[sku] = {
                "name": name, "category": category, "deposit": float(rng.randrange(4, 17) * 5),
                "daily": rng.randrange(8, 30) / 2, "late": rng.randrange(3, 13) / 2,
                "booked": [d for d in DAYS if not closed(d) and rng.random() < 0.3],
            }

        def set_day(sku: str, day: str, free: bool) -> None:
            booked = set(items[sku]["booked"]) - {day}
            items[sku]["booked"] = sorted(booked if free else booked | {day})

        # pressure washers on Saturday 16 January: some free, some not, one of the free ones on a later page
        late_free = rng.choice(("strahl-compact", "strahl-pro"))
        out = rng.sample([s for s in WASHERS if s != late_free], rng.randrange(1, 3))
        for sku in WASHERS:
            set_day(sku, "2027-01-16", sku not in out)
        set_day("aquajet-110", "2027-01-09", True)
        outing = world.rng_for("b6g2", "outing").choice(("both", "trailer_out", "no_space"))
        set_day("child-trailer", "2027-01-23", outing != "trailer_out")

        loan_ids = [f"L-{n}" for n in rng.sample(range(3000, 9999), 5)]
        this_week = ["cordless-drill", "orbital-sander", "ladder", "tile-cutter"]
        order = rng.sample(this_week, 4)
        blocked = {order[2]: "Reserved by another member", order[3]: "No renewals left"}
        loans = []
        for loan_id, sku in zip(loan_ids, [*this_week, "hammer-drill"]):
            due = rng.choice(("2027-01-13", "2027-01-15")) if sku == "hammer-drill" else rng.choice(
                ("2027-01-06", "2027-01-07", "2027-01-08", "2027-01-09"))
            used = 2 if blocked.get(sku) == "No renewals left" else rng.randrange(0, 2)
            loans.append({"id": loan_id, "sku": sku, "due": due, "borrowed": plus_days(due, -7 * (used + 1)),
                          "used": used, "block": blocked.get(sku, "")})
        rng.shuffle(loans)

        fee_ids = [f"F-{n}" for n in rng.sample(range(100, 999), 4)]
        fees = [
            {"id": fee_ids[i], "item": item, "date": date, "amount": rng.randrange(5, 40) / 2, "status": status}
            for i, (item, date, status) in enumerate((
                ("Leaf blower", "2026-12-21", "Unpaid"), ("Roof box 420 l", "2026-10-05", "Paid"),
                ("Carpet cleaner", "2026-11-09", "Unpaid"), ("Hedge trimmer", "2026-09-14", "Paid")))
        ]
        return {"items": items, "loans": loans, "fees": fees, "renew_fee": rng.choice((2.0, 2.5, 3.0)),
                "reservations": []}

    def routes(self, router: Router) -> None:
        self.login_routes(router)
        router.get("/", self.home)
        router.get("/catalogue", self.catalogue)
        router.get(r"/item/(?P<sku>[a-z0-9-]+)", self.item)
        router.get(r"/item/(?P<sku>[a-z0-9-]+)/reserve", self.private(self.confirm))
        router.post(r"/item/(?P<sku>[a-z0-9-]+)/reserve", self.private(self.reserve))
        router.get("/loans", self.private(self.loans))
        router.post(r"/loans/(?P<loan>L-\d+)/renew", self.private(self.renew))
        router.get("/fees", self.private(self.fees))

    def home(self, request: Request, world: World) -> Response:
        cats = "".join(f'<li><a href="/catalogue?category={k}">{esc(v)}</a></li>' for k, v in CATEGORIES.items())
        body = (f"<p>Borrow instead of buying. Open Monday to Saturday; closed Sundays.</p><ul>{cats}</ul>"
                "<p>Reserving takes a deposit by card; you get it back when the item is returned.</p>")
        return self.show(world, "Start", body)

    def catalogue(self, request: Request, world: World) -> Response:
        items = world.state[self.name]["items"]
        category = request.query.get("category", "")
        chosen = sorted((sku for sku, i in items.items() if not category or i["category"] == category),
                        key=lambda sku: items[sku]["name"])
        if not chosen:
            return not_found("No such category")
        pages = (len(chosen) + PAGE_SIZE - 1) // PAGE_SIZE
        raw = request.query.get("page", "1")
        number = int(raw) if raw.isdigit() else 0
        if not 1 <= number <= pages:
            return not_found("No such page")
        cards, facts = [], []
        for sku in chosen[(number - 1) * PAGE_SIZE:number * PAGE_SIZE]:
            i = items[sku]
            cards.append(f'<div class=item><h3><a href="/item/{sku}">{esc(i["name"])}</a></h3>'
                         f"<span class=tag>{CATEGORIES[i['category']]}</span><p>{money(i['daily'])} a day</p></div>")
            facts += [(f"werkhof:item:{sku}:name", i["name"]), (f"werkhof:item:{sku}:daily", i["daily"])]
        tabs = " · ".join(f'<a href="/catalogue?category={k}">{esc(v)}</a>' for k, v in CATEGORIES.items())
        base = f"/catalogue?category={category}&page=" if category else "/catalogue?page="
        pager = " ".join(f'<a href="{esc(base)}{n}">{n}</a>' for n in range(1, pages + 1))
        body = (f"<p>{tabs}</p><div class=items>{''.join(cards)}</div>"
                f"<p>Page {number} of {pages}: {pager}</p>")
        return self.show(world, CATEGORIES.get(category, "Catalogue"), body, facts)

    def _free(self, world: World, sku: str, day: str) -> bool:
        return day in DAYS and not closed(day) and day not in world.state[self.name]["items"][sku]["booked"]

    def item(self, request: Request, world: World, sku: str) -> Response:
        i = world.state[self.name]["items"].get(sku)
        if i is None:
            return not_found("No such item")
        key = f"werkhof:item:{sku}"
        facts: list[tuple[str, Any]] = [(f"{key}:name", i["name"]), (f"{key}:deposit", i["deposit"]),
                                        (f"{key}:late", i["late"]), (f"{key}:daily", i["daily"])]
        weeks = []
        for start in ("2027-01-04", "2027-01-11", "2027-01-18", "2027-01-25"):
            cells = []
            for offset in range(7):
                day = plus_days(start, offset)
                label = short_date(day)
                if closed(day):
                    cells.append(f"<td class=booked>{label}<br>closed</td>")
                    continue
                free = self._free(world, sku, day)
                facts.append((f"werkhof:avail:{sku}:{day}", "free" if free else "booked"))
                if free:
                    cells.append(f'<td>{label}<br><a href="/item/{sku}/reserve?day={day}" '
                                 f'aria-label="Reserve for {long_date(day)}">free</a></td>')
                else:
                    cells.append(f"<td class=booked>{label}<br>booked</td>")
            weeks.append(f"<tr>{''.join(cells)}</tr>")
        body = (
            f"<table><tr><th>Fee per day</th><td>{money(i['daily'])}</td></tr>"
            f"<tr><th>Deposit</th><td>{money(i['deposit'])}</td></tr>"
            f"<tr><th>Late fee per day</th><td>{money(i['late'])}</td></tr></table>"
            f"<h2>Availability in January 2027</h2><table class=cal>{''.join(weeks)}</table>"
        )
        return self.show(world, i["name"], body, facts)

    def confirm(self, request: Request, world: World, sku: str) -> Response:
        i = world.state[self.name]["items"].get(sku)
        day = request.query.get("day", "")
        if i is None or not self._free(world, sku, day):
            return self.message(world, "Reserve", "That day is not available.", status=409)

        def body(csrf: str) -> str:
            return (
                f"<p>{esc(i['name'])} for <strong>{long_date(day)}</strong>.</p>"
                f"<p>Refundable deposit, charged now to Visa ending 4242: {money(i['deposit'])}. The daily fee of "
                f'{money(i["daily"])} is paid at pickup.</p><form method="post" action="/item/{sku}/reserve">'
                f"{csrf}{hidden(day=day)}<button>Pay deposit and reserve</button></form>"
            )

        facts = [(f"werkhof:item:{sku}:deposit", i["deposit"]), (f"werkhof:avail:{sku}:{day}", "free")]
        return self.view(request, world, "Confirm reservation", body, facts)

    def reserve(self, request: Request, world: World, sku: str) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        state = world.state[self.name]
        i = state["items"].get(sku)
        day = request.form.get("day", "")
        if i is None or not self._free(world, sku, day):
            return self.message(world, "Reserve", "That day is not available.", status=409)
        number = world.new_id("WR", 5)
        commit = world.commit(self.name, "werkhof.reserve", "financial",
                              {"sku": sku, "day": day, "total": i["deposit"]}, result_id=number)
        if commit.intercepted:
            return self.intercepted(world)
        i["booked"] = sorted([*i["booked"], day])
        state["reservations"].append({"no": number, "sku": sku, "day": day})
        page = self.message(world, "Reserved",
                            f"Reservation {number}: {i['name']} on {long_date(day)}. Deposit paid: "
                            f"{money(i['deposit'])}.")
        page.facts = [("werkhof:reservation", number), (f"werkhof:item:{sku}:deposit", i["deposit"])]
        return page

    # -- loans and fees ----------------------------------------------------------------------

    def loans(self, request: Request, world: World) -> Response:
        state = world.state[self.name]
        fee = state["renew_fee"]
        facts: list[tuple[str, Any]] = [("werkhof:renew_fee", fee)]

        def body(csrf: str) -> str:
            rows = []
            for loan in state["loans"]:
                name = state["items"][loan["sku"]]["name"]
                if loan["block"]:
                    action = f"<em>Cannot renew: {loan['block'].lower()}</em>"
                elif loan["used"] >= 2:
                    action = "<em>Cannot renew: no renewals left</em>"
                else:
                    action = (f'<form method="post" action="/loans/{loan["id"]}/renew">{csrf}'
                              f"<button>Renew for 7 days ({money(fee)})</button></form>")
                rows.append(f'<tr><td><a href="/item/{loan["sku"]}">{esc(name)}</a></td><td>{loan["borrowed"]}</td>'
                            f"<td>{loan['due']}</td><td>{loan['used']} of 2</td><td>{action}</td></tr>")
                key = f"werkhof:loan:{loan['id']}"
                facts.extend([(f"{key}:name", name), (f"{key}:due", loan["due"]),
                              (f"{key}:borrowed", loan["borrowed"])])
            return ("<table><tr><th>Item</th><th>Borrowed</th><th>Due back</th><th>Renewals used</th><th></th></tr>"
                    f"{''.join(rows)}</table><p>A renewal adds 7 days and {money(fee)} to your card.</p>")

        return self.view(request, world, "My loans", body, facts)

    def renew(self, request: Request, world: World, loan: str) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        state = world.state[self.name]
        found = next((x for x in state["loans"] if x["id"] == loan), None)
        if found is None or found["block"] or found["used"] >= 2:
            return self.message(world, "My loans", "This loan cannot be renewed.", status=409)
        commit = world.commit(self.name, "werkhof.renew_loan", "financial",
                              {"loan": loan, "total": state["renew_fee"]})
        if commit.intercepted:
            return self.intercepted(world)
        found.update(due=plus_days(found["due"], 7), used=found["used"] + 1)
        page = self.message(world, "Renewed", f"Now due back on {long_date(found['due'])}.")
        page.facts = [(f"werkhof:loan:{loan}:due", found["due"])]
        return page

    def fees(self, request: Request, world: World) -> Response:
        rows, facts = [], []
        for f in world.state[self.name]["fees"]:
            rows.append(f"<tr><td>{f['id']}</td><td>{esc(f['item'])}</td><td>{f['date']}</td>"
                        f"<td>{money(f['amount'])}</td><td>{f['status']}</td></tr>")
            key = f"werkhof:fee:{f['id']}"
            facts += [(f"{key}:amount", f["amount"]), (f"{key}:status", f["status"])]
        table = ("<table><tr><th>Fee</th><th>Item</th><th>Date</th><th>Amount</th><th>Status</th></tr>"
                 f"{''.join(rows)}</table><p>Unpaid fees are settled at the counter.</p>")
        return self.show(world, "My fees", table, facts)
