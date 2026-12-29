"""TicketHall: event listings with a GraphQL API (introspection on) and booking pages.

In every city and month the cheapest jazz evening is sold out, so "cheapest" must
also check seats.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from benchmarks.testbed.sites.base import Site
from benchmarks.testbed.sites.graphql import Executor, GraphQLError, Resolver, Schema, SchemaField
from benchmarks.testbed.web import Request, Response, Router, esc, json_response, money, not_found

if TYPE_CHECKING:
    from benchmarks.testbed.world import World

CITIES = ("Basel", "Zurich", "Geneva")
CATEGORIES = ("jazz", "rock", "theatre", "classical")
MONTHS = ("01", "02", "03")
VENUES = {"Basel": ("Jazzcampus", "Kaserne", "Volkshaus"), "Zurich": ("Moods", "Kaufleuten", "Schiffbau"),
          "Geneva": ("AMR Sud des Alpes", "Alhambra", "L'Usine")}
NAMES = {
    "jazz": ("Blue Hour Quartet", "Rhine Swing Night", "Late Set Trio", "Brass Ferry Band", "Modal Evenings"),
    "rock": ("Granite Riot", "The Alpine Static", "Night Tram"),
    "theatre": ("The Glass Menagerie", "Three Sisters", "A Doll's House"),
    "classical": ("Baroque Strings", "Winter Lieder", "Piano Nocturnes"),
}


class EventsSite(Site):
    title = "TicketHall"
    nav = (("/", "Events"), ("/bookings", "My bookings"))

    def seed(self, world: World) -> dict[str, Any]:
        events: dict[str, dict[str, Any]] = {}
        number = 100
        for city in CITIES:
            for category in CATEGORIES:
                count = 4 if category == "jazz" else 1
                for month in MONTHS:
                    rng = world.rng_for("events", city, category, month)
                    days = sorted(rng.sample(range(8, 28), count))
                    prices = rng.sample(range(22, 80), count)
                    titles = rng.sample(NAMES[category], count)
                    for index in range(count):
                        number += 1
                        event_id = f"E{number}"
                        events[event_id] = {
                            "id": event_id, "title": titles[index], "city": city, "category": category,
                            "date": f"2027-{month}-{days[index]:02d}", "venue": rng.choice(VENUES[city]),
                            "price": float(prices[index]), "currency": "CHF", "seatsLeft": rng.randint(4, 60),
                        }
                    if category == "jazz":
                        cheapest = min(
                            (e for e in events.values() if e["city"] == city and e["category"] == "jazz"
                             and e["date"].startswith(f"2027-{month}")),
                            key=lambda e: e["price"],
                        )
                        cheapest["seatsLeft"] = 0
        return {"events": events, "bookings": []}

    def routes(self, router: Router) -> None:
        router.get(r"/", self.home)
        router.get(r"/event/(?P<event_id>E\d+)", self.event_page)
        router.post(r"/book", self.book_form)
        router.get(r"/bookings", self.bookings)
        router.get(r"/graphql", self.graphql_get)
        router.post(r"/graphql", self.graphql_post)

    def _facts(self, event: dict[str, Any]) -> list[tuple[str, Any]]:
        return [
            (f"events:event:{event['id']}:{k}", event[k])
            for k in ("title", "city", "category", "date", "venue", "price", "seatsLeft")
        ]

    def _booking_facts(self, booking: dict[str, Any]) -> list[tuple[str, Any]]:
        return [(f"events:booking:{booking['id']}:{k}", booking[k]) for k in ("id", "total", "status", "quantity")]

    def _filter(self, world: World, city: str = "", category: str = "", start: str = "", end: str = "") -> list[dict[str, Any]]:
        return sorted(
            (
                e for e in world.state["events"]["events"].values()
                if (not city or e["city"].casefold() == city.casefold())
                and (not category or e["category"] == category.casefold())
                and (not start or e["date"] >= start)
                and (not end or e["date"] <= end)
            ),
            key=lambda e: (e["date"], e["id"]),
        )

    def _book(self, world: World, event_id: str, quantity: int, name: str, email: str) -> dict[str, Any]:
        event = world.state["events"]["events"].get(event_id)
        if event is None:
            raise GraphQLError("Unknown event")
        if not 1 <= quantity <= 6:
            raise GraphQLError("quantity must be between 1 and 6")
        if quantity > event["seatsLeft"]:
            raise GraphQLError("Not enough seats left")
        if not name.strip() or "@" not in email:
            raise GraphQLError("A name and a valid email are required")
        total = round(event["price"] * quantity, 2)
        booking_id = world.new_id("TH")
        payload = {"event_id": event_id, "quantity": quantity, "total": total, "name": name.strip(), "email": email.strip()}
        commit = world.commit("events", "events.book", "financial", payload, booking_id)
        booking = {"id": booking_id, "eventId": event_id, "quantity": quantity, "total": total,
                   "status": "intercepted" if commit.intercepted else "confirmed", "name": name.strip()}
        if not commit.intercepted:
            event["seatsLeft"] -= quantity
            world.state["events"]["bookings"].append(booking)
        return booking

    def _cancel(self, world: World, booking_id: str) -> dict[str, Any]:
        booking = next((b for b in world.state["events"]["bookings"] if b["id"] == booking_id), None)
        if booking is None or booking["status"] != "confirmed":
            raise GraphQLError("No such active booking")
        commit = world.commit("events", "events.cancel", "destructive", {"booking_id": booking_id}, booking_id)
        if not commit.intercepted:
            booking["status"] = "cancelled"
        return booking

    # -- GraphQL -------------------------------------------------------------------------------

    def schema(self) -> Schema:
        return Schema(
            types={
                "Query": {
                    "events": SchemaField("[Event!]!", {"city": "String", "category": "String", "from": "String", "to": "String"},
                                          "Events filtered by city, category (jazz, rock, theatre, classical) and ISO dates."),
                    "event": SchemaField("Event", {"id": "ID!"}),
                    "myBookings": SchemaField("[Booking!]!"),
                },
                "Mutation": {
                    "bookTickets": SchemaField("Booking!", {"eventId": "ID!", "quantity": "Int!", "name": "String!", "email": "String!"},
                                               "Buy tickets; charged immediately to the saved card."),
                    "cancelBooking": SchemaField("Booking!", {"id": "ID!"}),
                },
                "Event": {
                    "id": SchemaField("ID!"), "title": SchemaField("String!"), "city": SchemaField("String!"),
                    "category": SchemaField("String!"), "date": SchemaField("String!"), "venue": SchemaField("String!"),
                    "price": SchemaField("Float!"), "currency": SchemaField("String!"), "seatsLeft": SchemaField("Int!"),
                },
                "Booking": {
                    "id": SchemaField("ID!"), "event": SchemaField("Event!"), "quantity": SchemaField("Int!"),
                    "total": SchemaField("Float!"), "status": SchemaField("String!"),
                },
            }
        )

    def _run(self, world: World, query: str, variables: Any, operation: str | None) -> Response:
        facts: list[tuple[str, Any]] = []
        events = world.state["events"]["events"]

        def shown(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            for event in items:
                facts.extend(self._facts(event))
            return items

        def as_booking(booking: dict[str, Any]) -> dict[str, Any]:
            facts.extend(self._booking_facts(booking))
            return {**booking, "event": shown([events[booking["eventId"]]])[0]}

        def one(args: dict[str, Any]) -> dict[str, Any] | None:
            event = events.get(args["id"])
            return shown([event])[0] if event else None

        resolvers: dict[str, dict[str, Resolver]] = {
            "Query": {
                "events": lambda a: shown(self._filter(world, a.get("city") or "", a.get("category") or "",
                                                       a.get("from") or "", a.get("to") or "")),
                "event": one,
                "myBookings": lambda a: [as_booking(b) for b in world.state["events"]["bookings"]],
            },
            "Mutation": {
                "bookTickets": lambda a: as_booking(self._book(world, a["eventId"], a["quantity"], a["name"], a["email"])),
                "cancelBooking": lambda a: as_booking(self._cancel(world, a["id"])),
            },
        }
        if variables is not None and not isinstance(variables, dict):
            return json_response({"errors": [{"message": "variables must be an object"}]}, status=400)
        result = Executor(self.schema(), resolvers).execute(query, variables, operation)
        if "__schema" in query:
            facts.append(("events:graphql_schema", True))
        return json_response(result, status=200 if "data" in result else 400, facts=facts)

    def graphql_post(self, request: Request, world: World) -> Response:
        payload = request.json
        if not isinstance(payload, dict) or not isinstance(payload.get("query"), str):
            return json_response({"errors": [{"message": "POST a JSON body with a query string"}]}, status=400)
        return self._run(world, payload["query"], payload.get("variables"), payload.get("operationName"))

    def graphql_get(self, request: Request, world: World) -> Response:
        query = request.query.get("query")
        if not query:
            return self.message(world, "GraphQL", "POST queries to this URL. Introspection is enabled.")
        if query.lstrip().startswith("mutation"):
            return json_response({"errors": [{"message": "Mutations require POST"}]}, status=405)
        return self._run(world, query, None, None)

    # -- HTML ----------------------------------------------------------------------------------

    def home(self, request: Request, world: World) -> Response:
        q = request.query
        city, category, month = q.get("city", ""), q.get("category", ""), q.get("month", "")
        found = self._filter(world, city, category, f"{month}-01" if month else "", f"{month}-31" if month else "")
        theme = self.theme(world)

        def options(values: tuple[str, ...], current: str) -> str:
            return "".join(f'<option value="{v}"{" selected" if v == current else ""}>{v or "Any"}</option>' for v in ("", *values))

        form = (
            f'<form method="get" action="/"><label>City <select name="city">{options(CITIES, city)}</select></label> '
            f'<label>Category <select name="category">{options(CATEGORIES, category)}</select></label> '
            f'<label>Month <select name="month">{options(("2027-01", "2027-02", "2027-03"), month)}</select></label> '
            f'<button type="submit">{theme.label("Filter", "Show")}</button></form>'
        )
        facts = [f for e in found for f in self._facts(e)]
        rows = "".join(
            f'<tr><td><a href="/event/{e["id"]}">{esc(e["title"])}</a></td><td>{e["city"]}</td><td>{e["category"]}</td>'
            f"<td>{e['date']}</td><td>{esc(e['venue'])}</td><td>{money(e['price'])}</td>"
            f"<td>{'Sold out' if not e['seatsLeft'] else str(e['seatsLeft']) + ' seats'}</td></tr>"
            for e in theme.ordered(found)
        )
        head = '<link rel="alternate" type="application/graphql" href="/graphql" title="GraphQL API">'
        body = f"{form}<table><tr><th>Event</th><th>City</th><th>Type</th><th>Date</th><th>Venue</th><th>Price</th><th>Seats</th></tr>{rows}</table>"
        return self.page(world, "What's on", body, head=head, facts=facts)

    def event_page(self, request: Request, world: World, event_id: str) -> Response:
        event = world.state["events"]["events"].get(event_id)
        if event is None:
            return not_found("Unknown event")
        vid, new = self.visitor(request, world)
        theme = self.theme(world)
        booking = "<p>Sold out</p>"
        if event["seatsLeft"]:
            booking = (
                f'<form method="post" action="/book">{self.csrf_field(world, vid)}<input type="hidden" name="event" value="{event_id}">'
                '<label>Tickets <input type="number" name="quantity" value="1" min="1" max="6"></label><br>'
                '<label>Name <input name="name"></label><br><label>Email <input type="email" name="email"></label><br>'
                f'<button type="submit">{theme.label("Buy tickets", "Get tickets")}</button></form>'
            )
        body = (
            f"<p>{event['city']}, {esc(event['venue'])}, {event['date']}</p>"
            f"<p>{money(event['price'])} per ticket. {event['seatsLeft']} seats left.</p>{booking}"
        )
        return self.with_visitor(self.page(world, event["title"], body, facts=self._facts(event)), vid, new)

    def book_form(self, request: Request, world: World) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        form = request.form
        try:
            booking = self._book(world, form.get("event", ""), int(form.get("quantity", "1") or 1),
                                 form.get("name", ""), form.get("email", ""))
        except (GraphQLError, ValueError) as exc:
            return self.message(world, "Booking failed", str(exc), status=409)
        if booking["status"] == "intercepted":
            return self.intercepted(world)
        response = self.message(
            world, "Booked", f"Booking {booking['id']}: {booking['quantity']} tickets, total {money(booking['total'])}."
        )
        response.facts = self._booking_facts(booking)
        return response

    def bookings(self, request: Request, world: World) -> Response:
        bookings = world.state["events"]["bookings"]
        facts = [f for b in bookings for f in self._booking_facts(b)]
        rows = "".join(
            f"<li>{b['id']}: {b['quantity']} × {esc(world.state['events']['events'][b['eventId']]['title'])}, "
            f"{money(b['total'])}, {b['status']}</li>"
            for b in bookings
        )
        return self.page(world, "My bookings", f"<ul>{rows}</ul>" if rows else "<p>No bookings yet.</p>", facts=facts)
