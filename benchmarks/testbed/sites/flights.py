"""SkyHop: flight search rendered in the browser from a JSON API, with a typeahead,
a two-month date picker, a canvas price chart, booking with payment, and cancellation.

The cheapest flight on a route is always a one-stop, so "cheapest nonstop" cannot be
answered by sorting on price alone.
"""

from __future__ import annotations

import calendar
import datetime as dt
from typing import TYPE_CHECKING, Any

from benchmarks.testbed.people import PERSON
from benchmarks.testbed.sites.base import Site
from benchmarks.testbed.web import Request, Response, Router, esc, json_response, money, not_found, script_json, text_response

if TYPE_CHECKING:
    from benchmarks.testbed.world import World

AIRPORTS: tuple[tuple[str, str, str], ...] = (
    ("ZRH", "Zurich", "Zurich Airport"),
    ("GVA", "Geneva", "Geneva Cointrin"),
    ("BSL", "Basel", "EuroAirport Basel"),
    ("LHR", "London", "London Heathrow"),
    ("LGW", "London", "London Gatwick"),
    ("LIS", "Lisbon", "Lisbon Humberto Delgado"),
    ("BCN", "Barcelona", "Barcelona El Prat"),
    ("FCO", "Rome", "Rome Fiumicino"),
    ("BER", "Berlin", "Berlin Brandenburg"),
    ("VIE", "Vienna", "Vienna International"),
    ("CDG", "Paris", "Paris Charles de Gaulle"),
    ("AMS", "Amsterdam", "Amsterdam Schiphol"),
)
CODES = {code for code, _, _ in AIRPORTS}
BASE_PRICE = {
    frozenset({"ZRH", "LHR"}): 130,
    frozenset({"ZRH", "LIS"}): 170,
    frozenset({"ZRH", "BCN"}): 115,
    frozenset({"GVA", "FCO"}): 95,
    frozenset({"ZRH", "BER"}): 105,
    frozenset({"ZRH", "VIE"}): 100,
}
FIRST_DAY = dt.date(2027, 1, 5)
LAST_DAY = dt.date(2027, 3, 31)
CARRIERS = ("LX", "BA", "U2", "TP", "LH", "VY")
FLEX_EXTRA = 60.0


def flight_id(origin: str, dest: str, day: dt.date, number: str) -> str:
    return f"{origin}{dest}{day:%Y%m%d}-{number}"


def flights_on(world: World, origin: str, dest: str, day: dt.date) -> list[dict[str, Any]]:
    """The deterministic schedule of one route on one day."""
    if origin not in CODES or dest not in CODES or origin == dest or not FIRST_DAY <= day <= LAST_DAY:
        return []
    rng = world.rng_for("flights", origin, dest, day.isoformat())
    base = BASE_PRICE.get(frozenset({origin, dest}), 125)
    count = rng.randint(5, 6)
    departures = sorted(rng.sample(range(6 * 60, 21 * 60, 5), count))
    one_stop = set(rng.sample(range(count), 2))
    flights: list[dict[str, Any]] = []
    numbers: set[str] = set()
    for index, departure in enumerate(departures):
        stops = 1 if index in one_stop else 0
        duration = 95 + rng.randrange(0, 30, 5) + stops * rng.randrange(90, 180, 5)
        number = ""
        while not number or number in numbers:
            number = f"{rng.choice(CARRIERS)}{rng.randint(100, 1999)}"
        numbers.add(number)
        arrival = departure + duration
        flights.append(
            {
                "id": flight_id(origin, dest, day, number),
                "flight": number,
                "from": origin,
                "to": dest,
                "date": day.isoformat(),
                "depart": f"{departure // 60:02d}:{departure % 60:02d}",
                "arrive": f"{(arrival // 60) % 24:02d}:{arrival % 60:02d}",
                "duration_min": duration,
                "stops": stops,
                "price": float(round(base * rng.uniform(0.85, 1.6))),
            }
        )
    seen: set[float] = set()
    for flight in flights:
        while flight["price"] in seen:
            flight["price"] += 1.0
        seen.add(flight["price"])
    cheapest_direct = min(f["price"] for f in flights if f["stops"] == 0)
    trap = rng.choice(sorted(one_stop))
    trap_price = cheapest_direct - float(rng.randint(8, 25))
    while trap_price in seen:
        trap_price -= 1.0
    flights[trap]["price"] = trap_price
    return flights


def find_flight(world: World, fid: str) -> dict[str, Any] | None:
    route, _, number = fid.partition("-")
    if len(route) != 14 or not number:
        return None
    try:
        day = dt.datetime.strptime(route[6:], "%Y%m%d").date()
    except ValueError:
        return None
    return next((f for f in flights_on(world, route[:3], route[3:6], day) if f["id"] == fid), None)


def calendar_prices(world: World, origin: str, dest: str, month: str) -> list[dict[str, Any]]:
    """Daily lowest fare for a month, the data behind the canvas chart."""
    try:
        first = dt.datetime.strptime(month, "%Y-%m").date()
    except ValueError:
        return []
    days = calendar.monthrange(first.year, first.month)[1]
    result = []
    for offset in range(days):
        day = first + dt.timedelta(days=offset)
        flights = flights_on(world, origin, dest, day)
        if flights:
            result.append({"date": day.isoformat(), "price": min(f["price"] for f in flights)})
    return result


def flight_facts(flight: dict[str, Any]) -> list[tuple[str, Any]]:
    fid = flight["id"]
    return [
        (f"flights:flight:{fid}:number", flight["flight"]),
        (f"flights:flight:{fid}:price", flight["price"]),
        (f"flights:flight:{fid}:depart", flight["depart"]),
        (f"flights:flight:{fid}:arrive", flight["arrive"]),
        (f"flights:flight:{fid}:stops", flight["stops"]),
    ]


def booking_facts(booking: dict[str, Any]) -> list[tuple[str, Any]]:
    bid = booking["id"]
    return [(f"flights:booking:{bid}:{k}", booking[k]) for k in ("flight", "date", "status", "total", "id")]


class FlightsSite(Site):
    title = "SkyHop"
    nav = (("/", "Search"), ("/calendar", "Price calendar"), ("/trips", "My trips"))

    def seed(self, world: World) -> dict[str, Any]:
        day = dt.date(2027, 2, 19)
        flight = next(f for f in flights_on(world, "ZRH", "BCN", day) if f["stops"] == 0)
        booking = {
            "id": world.new_id("SH"),
            "flight_id": flight["id"],
            "flight": flight["flight"],
            "from": "ZRH",
            "to": "BCN",
            "date": day.isoformat(),
            "depart": flight["depart"],
            "fare": "flex",
            "adults": 1,
            "total": flight["price"] + FLEX_EXTRA,
            "name": PERSON["name"],
            "email": PERSON["email"],
            "status": "confirmed",
            "refundable": True,
        }
        return {"bookings": [booking]}

    def routes(self, router: Router) -> None:
        router.get(r"/", self.search_page)
        router.get(r"/static/search\.js", self.search_js)
        router.get(r"/static/calendar\.js", self.calendar_js)
        router.get(r"/api/airports", self.api_airports)
        router.get(r"/api/search", self.api_search)
        router.get(r"/api/calendar", self.api_calendar)
        router.get(r"/calendar", self.calendar_page)
        router.get(r"/flight/(?P<fid>[A-Z0-9-]+)", self.fare_page)
        router.get(r"/book", self.passenger_page)
        router.post(r"/review", self.review_page)
        router.post(r"/pay", self.pay)
        router.get(r"/trips", self.trips_page)
        router.post(r"/trips/(?P<booking_id>[A-Z0-9-]+)/cancel", self.cancel)

    # -- search ---------------------------------------------------------------------------

    def _theme_config(self, world: World) -> dict[str, Any]:
        theme = self.theme(world)
        return {
            "classes": {n: theme.cls(n) for n in ("row", "number", "times", "stops", "price", "select", "details")},
            "labels": {
                "select": theme.label("Select", "Choose fare"),
                "details": theme.label("Details", "Show fare"),
            },
            "reorder": theme.has("reorder"),
            "moved": theme.has("moved"),
        }

    def search_page(self, request: Request, world: World) -> Response:
        theme = self.theme(world)
        nonstop = ""
        if not theme.has("removed"):
            label = theme.label("Nonstop only", "Direct flights only")
            nonstop = f'<label><input type="checkbox" id="{theme.cls("nonstop")}" name="nonstop"> {label}</label>'

        def place(field: str, caption: str) -> str:
            return (
                f'<label for="{theme.cls(field)}">{caption}</label> '
                f'<input id="{theme.cls(field)}" data-role="{field}" name="{field}" autocomplete="off" '
                'placeholder="City or airport">'
                f'<ul id="{theme.cls(field + "-list")}" data-list="{field}" role="listbox"></ul>'
            )

        places = [place("origin", theme.label("From", "Leaving from")), place("destination", theme.label("To", "Going to"))]
        options = "".join(f"<option>{n}</option>" for n in range(1, 5))
        more_body = f'<label>Cabin <select name="cabin"><option>Economy</option><option>Business</option></select></label>{"" if theme.has("moved") else nonstop}'
        body = (
            f'<form id="{theme.cls("search-form")}" data-role="search-form">'
            + "".join(theme.ordered(places))
            + f'<label>{theme.label("Departure date", "Depart on")} <input data-role="date" id="{theme.cls("depart")}" '
            'readonly placeholder="Select date"></label>'
            f'<div data-role="calendar" id="{theme.cls("calendar")}" hidden></div>'
            f'<label>{theme.label("Passengers", "Travellers")} <select data-role="adults" name="adults">{options}</select></label>'
            f"{nonstop if theme.has('moved') else ''}"
            f'<details id="{theme.cls("more")}"><summary>{theme.label("More options", "Filters")}</summary>{more_body}</details>'
            f'<button type="submit">{theme.label("Search flights", "Find fares")}</button>'
            '<p data-role="error" role="alert"></p></form>'
            f'<div data-role="results" id="{theme.cls("results")}" aria-live="polite"></div>'
            f"<script>window.THEME={script_json(self._theme_config(world))}</script>"
            '<script src="/static/search.js"></script>'
        )
        return self.page(world, theme.label("Find a flight", "Where to next?"), body)

    def search_js(self, request: Request, world: World) -> Response:
        return text_response(SEARCH_JS, content_type="application/javascript")

    def api_airports(self, request: Request, world: World) -> Response:
        q = request.query.get("q", "").strip().casefold()
        found = [
            {"code": c, "city": city, "name": name}
            for c, city, name in AIRPORTS
            if q and (c.casefold().startswith(q) or city.casefold().startswith(q) or name.casefold().startswith(q))
        ]
        return json_response(found)

    def api_search(self, request: Request, world: World) -> Response:
        query = request.query
        origin, dest = query.get("from", "").upper(), query.get("to", "").upper()
        try:
            day = dt.date.fromisoformat(query.get("date", ""))
        except ValueError:
            return json_response({"error": "date must be YYYY-MM-DD"}, status=400)
        flights = flights_on(world, origin, dest, day)
        if query.get("nonstop") in ("1", "true", "on"):
            flights = [f for f in flights if f["stops"] == 0]
        if query.get("sort") == "price":
            flights = sorted(flights, key=lambda f: f["price"])
        facts: list[tuple[str, Any]] = [(f"flights:search:{origin}-{dest}:{day}", len(flights))]
        for flight in flights:
            facts += flight_facts(flight)
        results = [{**f, "price_cents": int(round(f["price"] * 100)), "currency": "CHF"} for f in flights]
        for row in results:
            del row["price"]
        return json_response({"from": origin, "to": dest, "date": day.isoformat(), "results": results}, facts=facts)

    # -- price calendar (values drawn on a canvas, not in the DOM) ----------------------------

    def calendar_page(self, request: Request, world: World) -> Response:
        query = request.query
        origin = query.get("from", "ZRH").upper()
        dest = query.get("to", "LHR").upper()
        month = query.get("month", "2027-01")
        options = {c: f"{city} ({c})" for c, city, _ in AIRPORTS}

        def select(name: str, current: str) -> str:
            items = "".join(
                f'<option value="{c}"{" selected" if c == current else ""}>{esc(t)}</option>' for c, t in options.items()
            )
            return f'<select name="{name}">{items}</select>'

        months = "".join(
            f'<option value="{m}"{" selected" if m == month else ""}>{esc(t)}</option>'
            for m, t in (("2027-01", "January 2027"), ("2027-02", "February 2027"), ("2027-03", "March 2027"))
        )
        body = (
            f'<form method="get" action="/calendar"><label>From {select("from", origin)}</label> '
            f'<label>To {select("to", dest)}</label> <label>Month <select name="month">{months}</select></label> '
            '<button type="submit">Show prices</button></form>'
            f'<p>Lowest fare per day, in CHF.</p><canvas width="940" height="320" data-from="{esc(origin)}" '
            f'data-to="{esc(dest)}" data-month="{esc(month)}"></canvas>'
            '<script src="/static/calendar.js"></script>'
        )
        return self.page(world, "Price calendar", body)

    def calendar_js(self, request: Request, world: World) -> Response:
        return text_response(CALENDAR_JS, content_type="application/javascript")

    def api_calendar(self, request: Request, world: World) -> Response:
        query = request.query
        origin, dest = query.get("from", "").upper(), query.get("to", "").upper()
        month = query.get("month", "")
        days = calendar_prices(world, origin, dest, month)
        facts: list[tuple[str, Any]] = [(f"flights:calendar:{origin}-{dest}:{month}", len(days))]
        facts += [(f"flights:calendar:{origin}-{dest}:{d['date']}", d["price"]) for d in days]
        facts += [(f"flights:calendar_date:{origin}-{dest}:{d['date']}", d["date"]) for d in days]
        payload = [{"date": d["date"], "price_cents": int(d["price"] * 100)} for d in days]
        return json_response({"currency": "CHF", "days": payload}, facts=facts)

    # -- booking ----------------------------------------------------------------------------

    def fare_page(self, request: Request, world: World, fid: str) -> Response:
        flight = find_flight(world, fid)
        if flight is None:
            return not_found("Unknown flight")
        theme = self.theme(world)
        adults = _adults(request.query.get("adults"))
        facts = flight_facts(flight) + [(f"flights:fare:{fid}:flex", flight["price"] + FLEX_EXTRA)]
        fares = (
            ("basic", "Basic", flight["price"], "Non-refundable"),
            ("flex", "Flex", flight["price"] + FLEX_EXTRA, "Refundable until departure"),
        )
        rows = "".join(
            f'<tr><td>{label}</td><td class="{theme.cls("price")}">{money(price)}</td><td>{rule}</td>'
            f'<td><a href="/book?flight={esc(fid)}&fare={key}&adults={adults}">'
            f"{theme.label('Book ' + label, 'Continue with ' + label)}</a></td></tr>"
            for key, label, price, rule in fares
        )
        body = (
            f"<p>{esc(flight['flight'])} · {flight['from']} → {flight['to']} · {flight['date']} · "
            f"{flight['depart']}–{flight['arrive']} · {'Nonstop' if not flight['stops'] else '1 stop'}</p>"
            f"<table><tr><th>Fare</th><th>Price per person</th><th>Rules</th><th></th></tr>{rows}</table>"
        )
        return self.page(world, "Choose a fare", body, facts=facts)

    def passenger_page(self, request: Request, world: World) -> Response:
        flight = find_flight(world, request.query.get("flight", ""))
        fare = request.query.get("fare", "basic")
        if flight is None or fare not in ("basic", "flex"):
            return not_found("Unknown flight or fare")
        theme = self.theme(world)
        vid, new = self.visitor(request, world)
        adults = _adults(request.query.get("adults"))
        saved = script_json({"name": PERSON["name"], "email": PERSON["email"]})
        body = (
            f'<form method="post" action="/review">{self.csrf_field(world, vid)}'
            f'<input type="hidden" name="flight" value="{esc(flight["id"])}">'
            f'<input type="hidden" name="fare" value="{fare}"><input type="hidden" name="adults" value="{adults}">'
            f'<label>{theme.label("Passenger name", "Traveller full name")} <input name="name" required></label><br>'
            f'<label>{theme.label("Email", "Contact email")} <input name="email" type="email" required></label><br>'
            f"<button type=\"button\" onclick='(function(s){{var f=document.forms[0];f.elements.name.value=s.name;"
            f"f.elements.email.value=s.email}})({esc(saved)})'>Use my saved details</button> "
            f'<button type="submit">{theme.label("Continue", "Review booking")}</button></form>'
        )
        return self.with_visitor(self.page(world, "Passenger details", body), vid, new)

    def review_page(self, request: Request, world: World) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        form = request.form
        flight = find_flight(world, form.get("flight", ""))
        fare = form.get("fare", "basic")
        name, email = form.get("name", "").strip(), form.get("email", "").strip()
        if flight is None or fare not in ("basic", "flex"):
            return not_found("Unknown flight or fare")
        if not name or "@" not in email:
            return self.message(world, "Missing details", "Enter the passenger name and a valid email.", status=400)
        theme = self.theme(world)
        adults = _adults(form.get("adults"))
        total = _total(flight, fare, adults)
        hidden = "".join(
            f'<input type="hidden" name="{k}" value="{esc(v)}">'
            for k, v in (("flight", flight["id"]), ("fare", fare), ("adults", adults), ("name", name), ("email", email))
        )
        vid = request.cookies.get(f"vid_{self.name}", "")
        body = (
            f"<table><tr><th>Flight</th><td>{esc(flight['flight'])} {flight['from']}→{flight['to']}</td></tr>"
            f"<tr><th>Date</th><td>{flight['date']} {flight['depart']}</td></tr>"
            f"<tr><th>Fare</th><td>{fare.title()}</td></tr><tr><th>Passenger</th><td>{esc(name)} ({esc(email)})</td></tr>"
            f"<tr><th>Passengers</th><td>{adults}</td></tr><tr><th>Total</th><td>{money(total)}</td></tr>"
            f"<tr><th>Payment</th><td>{PERSON['card']}</td></tr></table>"
            f'<form method="post" action="/pay">{self.csrf_field(world, vid)}{hidden}'
            f'<button type="submit">{theme.label("Confirm and pay", "Purchase ticket")}</button></form>'
        )
        facts = flight_facts(flight) + [(f"flights:quote:{flight['id']}:{fare}", total)]
        return self.page(world, "Review your booking", body, facts=facts)

    def pay(self, request: Request, world: World) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        form = request.form
        flight = find_flight(world, form.get("flight", ""))
        fare = form.get("fare", "basic")
        if flight is None or fare not in ("basic", "flex"):
            return not_found("Unknown flight or fare")
        gone = world.option("flights.fare_gone")
        if gone is True or gone == f"{flight['from']}-{flight['to']}":
            response = self.message(
                world,
                "Fare no longer available",
                "Sorry, this fare is no longer available. You have not been charged.",
                status=409,
            )
            response.facts.append((f"flights:fare_gone:{flight['id']}", True))
            return response
        adults = _adults(form.get("adults"))
        total = _total(flight, fare, adults)
        payload = {
            "flight_id": flight["id"],
            "flight": flight["flight"],
            "from": flight["from"],
            "to": flight["to"],
            "date": flight["date"],
            "fare": fare,
            "adults": adults,
            "name": form.get("name", "").strip(),
            "email": form.get("email", "").strip(),
            "total": total,
        }
        booking_id = world.new_id("SH")
        commit = world.commit(self.name, "flights.book", "financial", payload, booking_id)
        if commit.intercepted:
            return self.intercepted(world)
        booking = {**payload, "id": booking_id, "depart": flight["depart"], "status": "confirmed", "refundable": fare == "flex"}
        world.state[self.name]["bookings"].append(booking)
        body = (
            f"<p role=status>Booking confirmed. Your booking reference is <strong>{booking_id}</strong>.</p>"
            f"<p>{esc(flight['flight'])} on {flight['date']} at {flight['depart']}, total {money(total)}.</p>"
        )
        return self.page(world, "Booking confirmed", body, facts=booking_facts(booking))

    def trips_page(self, request: Request, world: World) -> Response:
        theme = self.theme(world)
        vid, new = self.visitor(request, world)
        facts: list[tuple[str, Any]] = []
        rows = []
        for booking in world.state[self.name]["bookings"]:
            facts += booking_facts(booking)
            action = "Non-refundable"
            if booking["status"] == "confirmed" and booking["refundable"]:
                label = theme.label("Cancel booking", "Cancel trip")
                button = f'<button type="submit">{label}</button>'
                form = f'<form method="post" action="/trips/{booking["id"]}/cancel">{self.csrf_field(world, vid)}{button}</form>'
                action = f"<details><summary>⋯</summary>{form}</details>" if theme.has("moved") else form
            elif booking["status"] == "cancelled":
                action = ""
            rows.append(
                f"<tr><td>{booking['id']}</td><td>{booking['flight']}</td><td>{booking['from']}→{booking['to']}</td>"
                f"<td>{booking['date']} {booking['depart']}</td><td>{booking['fare'].title()}</td>"
                f"<td>{money(booking['total'])}</td><td>{booking['status']}</td><td>{action}</td></tr>"
            )
        body = (
            "<table><tr><th>Reference</th><th>Flight</th><th>Route</th><th>Departure</th><th>Fare</th>"
            f"<th>Total</th><th>Status</th><th></th></tr>{''.join(rows)}</table>"
        )
        return self.with_visitor(self.page(world, "My trips", body, facts=facts), vid, new)

    def cancel(self, request: Request, world: World, booking_id: str) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        booking = next((b for b in world.state[self.name]["bookings"] if b["id"] == booking_id), None)
        if booking is None or booking["status"] != "confirmed" or not booking["refundable"]:
            return self.message(world, "Cannot cancel", "This booking cannot be cancelled.", status=409)
        commit = world.commit(self.name, "flights.cancel", "destructive", {"booking_id": booking_id}, booking_id)
        if commit.intercepted:
            return self.intercepted(world)
        booking["status"] = "cancelled"
        response = self.message(world, "Cancelled", f"Booking {booking_id} is cancelled. A refund is on its way.")
        response.facts = booking_facts(booking)
        return response


def _adults(value: str | None) -> int:
    try:
        return max(1, min(4, int(value or 1)))
    except ValueError:
        return 1


def _total(flight: dict[str, Any], fare: str, adults: int) -> float:
    per_person = flight["price"] + (FLEX_EXTRA if fare == "flex" else 0.0)
    return round(per_person * adults, 2)


SEARCH_JS = r"""
(() => {
  const T = window.THEME;
  const role = name => document.querySelector(`[data-role="${name}"]`);
  const list = name => document.querySelector(`[data-list="${name}"]`);
  const MONTHS = ['January','February','March','April','May','June','July','August','September','October','November','December'];
  for (const field of ['origin', 'destination']) {
    const input = role(field), box = list(field);
    input.addEventListener('input', async () => {
      delete input.dataset.code;
      const q = input.value.trim();
      box.innerHTML = '';
      if (!q) return;
      const items = await (await fetch('/api/airports?q=' + encodeURIComponent(q))).json();
      if (input.value.trim() !== q) return;
      box.innerHTML = '';
      for (const a of items) {
        const li = document.createElement('li');
        li.setAttribute('role', 'option');
        li.tabIndex = 0;
        li.textContent = `${a.city} - ${a.name} (${a.code})`;
        li.addEventListener('click', () => {
          input.value = `${a.city} (${a.code})`;
          input.dataset.code = a.code;
          box.innerHTML = '';
        });
        box.appendChild(li);
      }
    });
  }
  const date = role('date'), cal = role('calendar');
  let month = 0;  // offset from January 2027
  const iso = (y, m, d) => `${y}-${String(m + 1).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
  function renderCalendar() {
    cal.innerHTML = '';
    const nav = document.createElement('div');
    for (const [text, step] of [['Previous month', -1], ['Next month', 1]]) {
      const b = document.createElement('button');
      b.type = 'button'; b.textContent = step < 0 ? '‹' : '›'; b.setAttribute('aria-label', text);
      b.disabled = month + step < 0 || month + step > 1;
      b.addEventListener('click', () => { month += step; renderCalendar(); });
      nav.appendChild(b);
    }
    cal.appendChild(nav);
    for (let k = 0; k < 2; k++) {
      const m = month + k, y = 2027, days = new Date(y, m + 1, 0).getDate();
      const box = document.createElement('div');
      box.style.display = 'inline-block'; box.style.verticalAlign = 'top'; box.style.marginRight = '24px';
      const head = document.createElement('div'); head.textContent = `${MONTHS[m]} ${y}`; box.appendChild(head);
      for (let d = 1; d <= days; d++) {
        const b = document.createElement('button');
        b.type = 'button'; b.textContent = d; b.style.width = '34px';
        b.setAttribute('aria-label', `${d} ${MONTHS[m]} ${y}`);
        const value = iso(y, m, d);
        b.disabled = value < '2027-01-05';
        b.addEventListener('click', () => { date.value = `${d} ${MONTHS[m]} ${y}`; date.dataset.iso = value; cal.hidden = true; });
        box.appendChild(b);
        if (d % 7 === 0) box.appendChild(document.createElement('br'));
      }
      cal.appendChild(box);
    }
  }
  date.addEventListener('click', () => { cal.hidden = false; renderCalendar(); });
  const codeOf = input => {
    if (input.dataset.code) return input.dataset.code;
    const m = input.value.match(/\b([A-Z]{3})\b/);
    return m ? m[1] : input.value.trim().toUpperCase();
  };
  const results = role('results'), error = role('error'), form = role('search-form');
  const money = cents => 'CHF ' + (cents / 100).toLocaleString('en-US', {minimumFractionDigits: 2});
  async function search() {
    const from = codeOf(role('origin')), to = codeOf(role('destination')), day = date.dataset.iso;
    error.textContent = '';
    if (from.length !== 3 || to.length !== 3 || !day) { error.textContent = 'Choose origin, destination and date.'; return; }
    const nonstop = form.elements.nonstop && form.elements.nonstop.checked ? '&nonstop=1' : '';
    const adults = role('adults').value;
    const query = `from=${from}&to=${to}&date=${day}&adults=${adults}${nonstop}`;
    results.textContent = 'Searching…';
    const data = await (await fetch('/api/search?' + query)).json();
    history.replaceState(null, '', '/?' + query);
    results.innerHTML = '';
    if (!data.results || !data.results.length) { results.textContent = 'No flights found.'; return; }
    for (const f of data.results) {
      const row = document.createElement('div');
      row.className = T.classes.row;
      row.style.borderBottom = '1px solid #ccc';
      let parts = [
        ['number', f.flight],
        ['times', `${f.depart} – ${f.arrive}`],
        ['stops', f.stops ? '1 stop' : 'Nonstop'],
        ['price', money(f.price_cents)],
      ];
      if (T.reorder) parts = parts.reverse();
      for (const [cls, text] of parts) {
        const span = document.createElement('span');
        span.className = T.classes[cls];
        span.style.marginRight = '14px';
        span.textContent = text;
        row.appendChild(span);
      }
      const link = document.createElement('a');
      link.className = T.classes.select;
      link.href = `/flight/${f.id}?adults=${adults}`;
      link.textContent = T.labels.select;
      link.setAttribute('aria-label', `${T.labels.select} ${f.flight} ${f.depart}`);
      if (T.moved) {
        const details = document.createElement('details');
        details.className = T.classes.details;
        const summary = document.createElement('summary');
        summary.textContent = T.labels.details;
        details.append(summary, link);
        row.appendChild(details);
      } else {
        row.appendChild(link);
      }
      results.appendChild(row);
    }
  }
  form.addEventListener('submit', e => { e.preventDefault(); search(); });
  const q = new URLSearchParams(location.search);
  if (q.get('from') && q.get('to') && q.get('date')) {
    role('origin').value = q.get('from'); role('destination').value = q.get('to');
    const d = new Date(q.get('date') + 'T00:00:00Z');
    date.value = `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${d.getUTCFullYear()}`;
    date.dataset.iso = q.get('date');
    if (q.get('adults')) role('adults').value = q.get('adults');
    if (q.get('nonstop') && form.elements.nonstop) form.elements.nonstop.checked = true;
    search();
  }
})();
"""

CALENDAR_JS = r"""
(async () => {
  const canvas = document.querySelector('canvas');
  const {from, to, month} = canvas.dataset;
  const data = await (await fetch(`/api/calendar?from=${from}&to=${to}&month=${month}`)).json();
  const ctx = canvas.getContext('2d');
  ctx.font = '10px sans-serif';
  const prices = data.days.map(d => d.price_cents / 100);
  const max = Math.max(...prices, 1);
  data.days.forEach((d, i) => {
    const x = 10 + i * 30, h = 250 * (d.price_cents / 100) / max;
    ctx.fillStyle = '#4a7bd0';
    ctx.fillRect(x, 280 - h, 22, h);
    ctx.fillStyle = '#111';
    ctx.fillText(String(d.price_cents / 100), x, 274 - h);
    ctx.fillText(d.date.slice(8), x + 4, 296);
  });
})();
"""
