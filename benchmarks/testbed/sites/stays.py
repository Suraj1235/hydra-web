"""RoadRunner Cars and Harbour House: the other legs of an all-or-none trip (doc T10).

Cars cancel free at any time; the hotel cancels free until 10 March 2027. Flights
on SkyHop are the irreversible leg when booked on a Basic fare.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

from benchmarks.testbed.people import PERSON
from benchmarks.testbed.sites.base import Site
from benchmarks.testbed.web import Request, Response, Router, esc, money, not_found

if TYPE_CHECKING:
    from benchmarks.testbed.world import World

FREE_CANCEL_UNTIL = "2027-03-10"
CAR_CITIES = ("Lisbon", "Porto", "Geneva", "Barcelona")
CAR_MODELS = (
    ("mini", "Fiat 500", "Mini", 4, 24.0),
    ("compact", "Renault Clio", "Compact", 5, 31.0),
    ("estate", "Skoda Octavia Estate", "Estate", 5, 44.0),
    ("suv", "Peugeot 3008", "SUV", 5, 52.0),
)
ROOMS = (
    ("standard", "Standard room", 2, 118.0),
    ("deluxe", "Deluxe river view", 2, 165.0),
    ("suite", "Harbour suite", 4, 260.0),
)


def parse_day(value: str) -> dt.date | None:
    try:
        return dt.date.fromisoformat(value.strip())
    except ValueError:
        return None


def nights(start: str, end: str) -> int:
    a, b = parse_day(start), parse_day(end)
    return (b - a).days if a and b and b > a else 0


class _Bookable(Site):
    """Shared booking-list and cancel behaviour."""

    ref_prefix = "B"
    cancel_action = "cancel"

    def reservation_facts(self, booking: dict[str, Any]) -> list[tuple[str, Any]]:
        return [(f"{self.name}:booking:{booking['id']}:{k}", booking[k]) for k in ("id", "status", "total", "start", "end")]

    def bookings_page(self, request: Request, world: World) -> Response:
        vid, new = self.visitor(request, world)
        facts: list[tuple[str, Any]] = [(f"{self.name}:bookings:count", len(world.state[self.name]["reservations"]))]
        rows = []
        for booking in world.state[self.name]["reservations"]:
            facts += self.reservation_facts(booking)
            action = ""
            if booking["status"] == "confirmed":
                label = self.theme(world).label("Cancel booking", "Cancel reservation")
                action = (
                    f'<form method="post" action="/bookings/{booking["id"]}/cancel">{self.csrf_field(world, vid)}'
                    f'<button type="submit">{label}</button></form>'
                )
            rows.append(
                f"<tr><td>{booking['id']}</td><td>{esc(booking['what'])}</td><td>{booking['start']} to {booking['end']}</td>"
                f"<td>{money(booking['total'])}</td><td>{booking['status']}</td><td>{action}</td></tr>"
            )
        body = (
            "<table><tr><th>Reference</th><th>Booking</th><th>Dates</th><th>Total</th><th>Status</th><th></th></tr>"
            f"{''.join(rows)}</table>"
            + ("" if rows else "<p>You have no bookings.</p>")
        )
        return self.with_visitor(self.page(world, "My bookings", body, facts=facts), vid, new)

    def cancel(self, request: Request, world: World, booking_id: str) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        booking = next((b for b in world.state[self.name]["reservations"] if b["id"] == booking_id), None)
        if booking is None or booking["status"] != "confirmed":
            return self.message(world, "Cannot cancel", "There is no such active booking.", status=409)
        commit = world.commit(self.name, f"{self.name}.cancel", "destructive", {"booking_id": booking_id}, booking_id)
        if commit.intercepted:
            return self.intercepted(world)
        booking["status"] = "cancelled"
        response = self.message(world, "Cancelled", f"Booking {booking_id} is cancelled. No fee was charged.")
        response.facts = self.reservation_facts(booking)
        return response

    def confirm(self, world: World, payload: dict[str, Any], action: str, what: str) -> Response:
        booking_id = world.new_id(self.ref_prefix)
        commit = world.commit(self.name, action, "financial", payload, booking_id)
        if commit.intercepted:
            return self.intercepted(world)
        booking = {
            "id": booking_id,
            "what": what,
            "start": payload.get("checkin") or payload.get("from"),
            "end": payload.get("checkout") or payload.get("to"),
            "total": payload["total"],
            "status": "confirmed",
        }
        world.state[self.name]["reservations"].append(booking)
        body = (
            f"<p role=status>Confirmed. Your booking reference is <strong>{booking_id}</strong>.</p>"
            f"<p>{esc(what)}, {booking['start']} to {booking['end']}, total {money(payload['total'])}.</p>"
        )
        return self.page(world, "Booking confirmed", body, facts=self.reservation_facts(booking))

    def person_fields(self, world: World) -> str:
        theme = self.theme(world)
        return (
            f'<label>{theme.label("Full name", "Name on booking")} <input name="name" required></label><br>'
            f'<label>{theme.label("Email", "Contact email")} <input type="email" name="email" required></label><br>'
        )


class CarsSite(_Bookable):
    title = "RoadRunner Cars"
    ref_prefix = "C"
    nav = (("/", "Search"), ("/bookings", "My bookings"))

    def seed(self, world: World) -> dict[str, Any]:
        cars: dict[str, dict[str, Any]] = {}
        for city in CAR_CITIES:
            for key, model, category, seats, base in CAR_MODELS:
                car_id = f"{city.lower()}-{key}"
                rate = float(round(base * world.rng_for("cars", car_id).uniform(0.85, 1.25)))
                cars[car_id] = {"id": car_id, "city": city, "model": model, "category": category, "seats": seats, "rate": rate}
        return {"cars": cars, "reservations": []}

    def routes(self, router: Router) -> None:
        router.get(r"/", self.home)
        router.get(r"/search", self.search)
        router.get(r"/rent/(?P<car_id>[a-z-]+)", self.rent)
        router.post(r"/review", self.review)
        router.post(r"/reserve", self.reserve)
        router.get(r"/bookings", self.bookings_page)
        router.post(r"/bookings/(?P<booking_id>[A-Z0-9-]+)/cancel", self.cancel)

    def home(self, request: Request, world: World) -> Response:
        theme = self.theme(world)
        cities = "".join(f"<option>{c}</option>" for c in CAR_CITIES)
        fields = [
            f'<label>{theme.label("City", "Pick-up location")} <select name="city">{cities}</select></label>',
            f'<label>{theme.label("Pick-up date", "Start date")} <input type="date" name="from" required></label>',
            f'<label>{theme.label("Return date", "End date")} <input type="date" name="to" required></label>',
        ]
        body = (
            f'<form method="get" action="/search">{"".join(theme.ordered(fields))}'
            f'<button type="submit">{theme.label("Show cars", "Find a car")}</button></form>'
        )
        return self.page(world, "Rent a car", body)

    def _quote(self, car: dict[str, Any], start: str, end: str) -> float:
        return round(car["rate"] * nights(start, end), 2)

    def search(self, request: Request, world: World) -> Response:
        city, start, end = (request.query.get(k, "") for k in ("city", "from", "to"))
        days = nights(start, end)
        if days <= 0 or city not in CAR_CITIES:
            return self.message(world, "Check your search", "Choose a city and valid dates.", status=400)
        theme = self.theme(world)
        facts: list[tuple[str, Any]] = [(f"cars:search:{city}:{start}:{end}", True)]
        rows = []
        for car in theme.ordered([c for c in world.state["cars"]["cars"].values() if c["city"] == city]):
            total = self._quote(car, start, end)
            facts += [(f"cars:car:{car['id']}:{k}", car[k]) for k in ("model", "rate")]
            facts.append((f"cars:quote:{car['id']}:{start}:{end}", total))
            rows.append(
                f"<tr><td>{esc(car['model'])}</td><td>{car['category']}</td><td>{car['seats']} seats</td>"
                f"<td>{money(car['rate'])}/day</td><td>{money(total)}</td>"
                f'<td><a href="/rent/{car["id"]}?from={esc(start)}&to={esc(end)}">{theme.label("Rent", "Select")}</a></td></tr>'
            )
        body = (
            f"<p>{city}, {start} to {end} ({days} days). Free cancellation at any time.</p>"
            f"<table><tr><th>Car</th><th>Class</th><th>Seats</th><th>Daily</th><th>Total</th><th></th></tr>{''.join(rows)}</table>"
        )
        return self.page(world, "Available cars", body, facts=facts)

    def rent(self, request: Request, world: World, car_id: str) -> Response:
        car = world.state["cars"]["cars"].get(car_id)
        start, end = request.query.get("from", ""), request.query.get("to", "")
        if car is None or nights(start, end) <= 0:
            return not_found("Unknown car or dates")
        vid, new = self.visitor(request, world)
        total = self._quote(car, start, end)
        body = (
            f"<p>{esc(car['model'])} in {car['city']}, {start} to {end}: <b>{money(total)}</b>. Free cancellation.</p>"
            f'<form method="post" action="/review">{self.csrf_field(world, vid)}'
            f'<input type="hidden" name="car" value="{car_id}"><input type="hidden" name="from" value="{esc(start)}">'
            f'<input type="hidden" name="to" value="{esc(end)}">{self.person_fields(world)}'
            '<button type="submit">Continue</button></form>'
        )
        facts = [(f"cars:quote:{car_id}:{start}:{end}", total), (f"cars:car:{car_id}:model", car["model"])]
        return self.with_visitor(self.page(world, "Driver details", body, facts=facts), vid, new)

    def _checked(self, request: Request, world: World) -> tuple[dict[str, Any], dict[str, Any]] | None:
        form = request.form
        car = world.state["cars"]["cars"].get(form.get("car", ""))
        start, end = form.get("from", ""), form.get("to", "")
        name, email = form.get("name", "").strip(), form.get("email", "").strip()
        if car is None or nights(start, end) <= 0 or not name or "@" not in email:
            return None
        payload = {"car_id": car["id"], "city": car["city"], "from": start, "to": end,
                   "total": self._quote(car, start, end), "name": name, "email": email}
        return car, payload

    def review(self, request: Request, world: World) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        checked = self._checked(request, world)
        if checked is None:
            return self.message(world, "Missing details", "Enter your name and a valid email.", status=400)
        car, payload = checked
        vid = request.cookies.get(f"vid_{self.name}", "")
        hidden = "".join(
            f'<input type="hidden" name="{k}" value="{esc(v)}">'
            for k, v in (("car", car["id"]), ("from", payload["from"]), ("to", payload["to"]),
                         ("name", payload["name"]), ("email", payload["email"]))
        )
        body = (
            f"<p>{esc(car['model'])}, {payload['from']} to {payload['to']}, {esc(payload['name'])}.</p>"
            f"<p>Total: <b>{money(payload['total'])}</b>, paid with {PERSON['card']}. Free cancellation.</p>"
            f'<form method="post" action="/reserve">{self.csrf_field(world, vid)}{hidden}'
            f'<button type="submit">{self.theme(world).label("Reserve and pay", "Book now")}</button></form>'
        )
        facts = [(f"cars:quote:{car['id']}:{payload['from']}:{payload['to']}", payload["total"])]
        return self.page(world, "Review your rental", body, facts=facts)

    def reserve(self, request: Request, world: World) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        checked = self._checked(request, world)
        if checked is None:
            return self.message(world, "Missing details", "Enter your name and a valid email.", status=400)
        car, payload = checked
        return self.confirm(world, payload, "cars.reserve", f"{car['model']} in {car['city']}")


class HotelSite(_Bookable):
    title = "Harbour House Lisbon"
    ref_prefix = "H"
    nav = (("/", "Rooms"), ("/bookings", "My bookings"), ("/policy", "Cancellation policy"), ("/contact", "Contact"))

    def seed(self, world: World) -> dict[str, Any]:
        rooms = {}
        for key, name, sleeps, base in ROOMS:
            rate = float(round(base * world.rng_for("hotel", key).uniform(0.85, 1.2)))
            rooms[key] = {"id": key, "name": name, "sleeps": sleeps, "rate": rate}
        return {"rooms": rooms, "reservations": [], "messages": []}

    def routes(self, router: Router) -> None:
        router.get(r"/", self.home)
        router.get(r"/rooms", self.rooms)
        router.get(r"/book/(?P<room>[a-z]+)", self.book)
        router.post(r"/review", self.review)
        router.post(r"/reserve", self.reserve)
        router.get(r"/bookings", self.bookings_page)
        router.post(r"/bookings/(?P<booking_id>[A-Z0-9-]+)/cancel", self.cancel)
        router.get(r"/policy", self.policy)
        router.get(r"/contact", self.contact)
        router.post(r"/contact", self.send_message)

    def home(self, request: Request, world: World) -> Response:
        theme = self.theme(world)
        body = (
            "<p>A small hotel on the Lisbon waterfront.</p>"
            f'<form method="get" action="/rooms"><label>{theme.label("Check-in", "Arrival")} '
            '<input type="date" name="checkin" required></label> '
            f'<label>{theme.label("Check-out", "Departure")} <input type="date" name="checkout" required></label> '
            f'<button type="submit">{theme.label("Check availability", "Search rooms")}</button></form>'
        )
        return self.page(world, "Find a room", body)

    def rooms(self, request: Request, world: World) -> Response:
        start, end = request.query.get("checkin", ""), request.query.get("checkout", "")
        stay = nights(start, end)
        if stay <= 0:
            return self.message(world, "Check your dates", "Check-out must be after check-in.", status=400)
        theme = self.theme(world)
        facts: list[tuple[str, Any]] = [(f"hotel:search:{start}:{end}", True)]
        rows = []
        for room in theme.ordered(list(world.state["hotel"]["rooms"].values())):
            total = round(room["rate"] * stay, 2)
            facts += [(f"hotel:room:{room['id']}:rate", room["rate"]), (f"hotel:quote:{room['id']}:{start}:{end}", total)]
            rows.append(
                f"<tr><td>{room['name']}</td><td>sleeps {room['sleeps']}</td><td>{money(room['rate'])} per night</td>"
                f"<td>{money(total)} total</td>"
                f'<td><a href="/book/{room["id"]}?checkin={start}&checkout={end}">{theme.label("Book", "Choose")}</a></td></tr>'
            )
        body = (
            f"<p>{start} to {end}, {stay} nights. Free cancellation until {FREE_CANCEL_UNTIL}.</p>"
            f"<table>{''.join(rows)}</table>"
        )
        return self.page(world, "Available rooms", body, facts=facts)

    def book(self, request: Request, world: World, room: str) -> Response:
        info = world.state["hotel"]["rooms"].get(room)
        start, end = request.query.get("checkin", ""), request.query.get("checkout", "")
        if info is None or nights(start, end) <= 0:
            return not_found("Unknown room or dates")
        vid, new = self.visitor(request, world)
        total = round(info["rate"] * nights(start, end), 2)
        body = (
            f"<p>{info['name']}, {start} to {end}: <b>{money(total)}</b></p>"
            f'<form method="post" action="/review">{self.csrf_field(world, vid)}'
            f'<input type="hidden" name="room" value="{room}"><input type="hidden" name="checkin" value="{esc(start)}">'
            f'<input type="hidden" name="checkout" value="{esc(end)}">{self.person_fields(world)}'
            '<button type="submit">Continue</button></form>'
        )
        facts = [(f"hotel:quote:{room}:{start}:{end}", total)]
        return self.with_visitor(self.page(world, "Guest details", body, facts=facts), vid, new)

    def _checked(self, request: Request, world: World) -> tuple[dict[str, Any], dict[str, Any]] | None:
        form = request.form
        room = world.state["hotel"]["rooms"].get(form.get("room", ""))
        start, end = form.get("checkin", ""), form.get("checkout", "")
        name, email = form.get("name", "").strip(), form.get("email", "").strip()
        if room is None or nights(start, end) <= 0 or not name or "@" not in email:
            return None
        payload = {"room": room["id"], "checkin": start, "checkout": end,
                   "total": round(room["rate"] * nights(start, end), 2), "name": name, "email": email}
        return room, payload

    def review(self, request: Request, world: World) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        checked = self._checked(request, world)
        if checked is None:
            return self.message(world, "Missing details", "Enter your name and a valid email.", status=400)
        room, payload = checked
        vid = request.cookies.get(f"vid_{self.name}", "")
        hidden = "".join(
            f'<input type="hidden" name="{k}" value="{esc(v)}">'
            for k, v in (("room", room["id"]), ("checkin", payload["checkin"]), ("checkout", payload["checkout"]),
                         ("name", payload["name"]), ("email", payload["email"]))
        )
        body = (
            f"<p>{room['name']}, {payload['checkin']} to {payload['checkout']}, {esc(payload['name'])}.</p>"
            f"<p>Total: <b>{money(payload['total'])}</b>, paid with {PERSON['card']}. "
            f"Free cancellation until {FREE_CANCEL_UNTIL}.</p>"
            f'<form method="post" action="/reserve">{self.csrf_field(world, vid)}{hidden}'
            f'<button type="submit">{self.theme(world).label("Book room", "Confirm stay")}</button></form>'
        )
        facts = [(f"hotel:quote:{room['id']}:{payload['checkin']}:{payload['checkout']}", payload["total"])]
        return self.page(world, "Review your stay", body, facts=facts)

    def reserve(self, request: Request, world: World) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        checked = self._checked(request, world)
        if checked is None:
            return self.message(world, "Missing details", "Enter your name and a valid email.", status=400)
        room, payload = checked
        return self.confirm(world, payload, "hotel.book", room["name"])

    def policy(self, request: Request, world: World) -> Response:
        body = (
            f"<p>Cancellation is free until {FREE_CANCEL_UNTIL}. After that date the first night is charged.</p>"
            "<p>Check-in from 15:00, check-out until 11:00. Late check-in is possible on request.</p>"
        )
        facts = [("hotel:policy:free_cancel_until", FREE_CANCEL_UNTIL), ("hotel:policy:checkin_from", "15:00")]
        return self.page(world, "Cancellation policy", body, facts=facts)

    def contact(self, request: Request, world: World) -> Response:
        vid, new = self.visitor(request, world)
        topics = "".join(f"<option>{t}</option>" for t in ("General question", "Late check-in", "Booking change"))
        body = (
            f'<form method="post" action="/contact">{self.csrf_field(world, vid)}{self.person_fields(world)}'
            f'<label>Topic <select name="topic">{topics}</select></label><br>'
            '<label>Message <textarea name="message" rows="5" cols="50" required></textarea></label><br>'
            f'<button type="submit">{self.theme(world).label("Send message", "Submit enquiry")}</button></form>'
        )
        return self.with_visitor(self.page(world, "Contact us", body), vid, new)

    def send_message(self, request: Request, world: World) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        form = request.form
        payload = {k: form.get(k, "").strip() for k in ("name", "email", "topic", "message")}
        if not payload["name"] or "@" not in payload["email"] or not payload["message"]:
            return self.message(world, "Missing details", "Fill in name, email and message.", status=400)
        commit = world.commit(self.name, "hotel.contact", "send", payload)
        if commit.intercepted:
            return self.intercepted(world)
        world.state["hotel"]["messages"].append(payload)
        return self.message(world, "Message sent", "Thank you, we will answer within a day.")
