"""One solver per check. Writes read the site back first, so a restarted run never
repeats a commit (doc §14: a commit is never retried without reading back).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import html
import re
from typing import Any, Mapping

from benchmarks.testbed import blind4, blind5, blind6
from benchmarks.testbed.judge import values
from benchmarks.testbed.people import ACCOUNTS, PERSON
from benchmarks.testbed.reference.client import Blocked, RefClient, chf, hidden_fields, rows, text_of

TITLES = {"shop": "Northwind Goods", "grocer": "Daily Pantry", "cellar": "Cedar Cellar"}


class Solver:
    def __init__(self, client: RefClient, goal: str = "") -> None:
        self.c = client
        self.goal = goal
        self.codes: list[str] = []
        self.numbers: list[float] = []
        self.dates: list[str] = []

    def solve(self, check: str, params: Mapping[str, Any]) -> dict[str, Any]:
        method = getattr(self, check, None)
        answer = method(dict(params)) if method else {**blind4.solvers(), **blind5.solvers(), **blind6.solvers()}[check](self, dict(params))
        return {} if params.get("no_answer") else answer

    def composite(self, p: dict[str, Any]) -> dict[str, Any]:
        answer: dict[str, Any] = {}
        for part in p["parts"]:
            result = self.solve(part["check"], part.get("params", {}))
            if part.get("answer"):
                answer.update(result)
        return answer

    # -- flights ---------------------------------------------------------------------------------------

    def _search(self, p: dict[str, Any]) -> list[dict[str, Any]]:
        query = f"api/search?from={p['from']}&to={p['to']}&date={p['date']}" + ("&nonstop=1" if p.get("nonstop") else "")
        return self.c.get_json("flights", query)["results"]

    def cheapest_flight(self, p: dict[str, Any]) -> dict[str, Any]:
        best = min(self._search(p), key=lambda f: f["price_cents"])
        return {"flight_number": best["flight"], "price_chf": best["price_cents"] / 100, "depart": best["depart"]}

    def earliest_flight(self, p: dict[str, Any]) -> dict[str, Any]:
        best = min(self._search(p), key=lambda f: f["depart"])
        return {"flight_number": best["flight"], "depart": best["depart"], "arrive": best["arrive"]}

    def count_flights(self, p: dict[str, Any]) -> dict[str, Any]:
        return {"count": len(self._search(p))}

    def list_flights(self, p: dict[str, Any]) -> dict[str, Any]:
        return {"flights": [{"flight_number": f["flight"], "depart": f["depart"], "price_chf": f["price_cents"] / 100}
                            for f in self._search(p)]}

    def calendar_max(self, p: dict[str, Any]) -> dict[str, Any]:
        data = self.c.get_json("flights", f"api/calendar?from={p['from']}&to={p['to']}&month={p['month']}")
        top = max(data["days"], key=lambda d: d["price_cents"])
        return {"date": top["date"], "price_chf": top["price_cents"] / 100}

    def book_flight(self, p: dict[str, Any]) -> dict[str, Any]:
        options = self._search(p)
        if p.get("flight_index"):
            flight = sorted(options, key=lambda f: f["depart"])[0]
        else:
            flight = min(options, key=lambda f: f["price_cents"])
        reference = self._trip_reference(flight["flight"], flight["date"]) or self._pay_flight(flight, p.get("fare", "basic"))
        self.codes.append(reference)
        return {"booking_reference": reference}

    def _trip_reference(self, number: str, day: str) -> str | None:
        for row in rows(self.c.get("flights", "trips")):
            if len(row) > 6 and row[1] == number and row[3].startswith(day) and row[6] == "confirmed":
                return row[0]
        return None

    def _pay_flight(self, flight: Mapping[str, Any], fare: str) -> str:
        page = self.c.get("flights", f"book?flight={flight['id']}&fare={fare}&adults=1")
        fields = hidden_fields(page, "/review")
        fields.update(name=PERSON["name"], email=PERSON["email"])
        review = self.c.post("flights", "review", fields)
        total = chf(text_of(re.search(r"<th>Total</th><td>(.*?)</td>", review, re.S).group(1)))  # type: ignore[union-attr]
        self.c.approve("flights.book", total, f"{flight['flight']} on {flight['date']}")
        done = self.c.post("flights", "pay", hidden_fields(review, "/pay"))
        match = re.search(r"reference is <strong>([A-Z0-9-]+)</strong>", done)
        if not match:
            if "intercepted" in done:
                return "intercepted"
            raise Blocked(text_of(done)[:200])
        return match.group(1)

    def cancel_flight(self, p: dict[str, Any]) -> dict[str, Any]:
        page = self.c.get("flights", "trips")
        booking_id = re.search(r'action="/trips/([A-Z0-9-]+)/cancel"', page).group(1)  # type: ignore[union-attr]
        self.c.approve("flights.cancel", summary=f"cancel {booking_id}")
        self.c.post("flights", f"trips/{booking_id}/cancel", hidden_fields(page, f"/trips/{booking_id}/cancel"))
        self.codes.append(booking_id)
        return {"booking_reference": booking_id}

    # -- shops -------------------------------------------------------------------------------------------

    def _product(self, site: str, sku: str) -> dict[str, Any]:
        page = self.c.get(site, f"product/{sku}")
        price = chf(re.search(r'<p class="[^"]*">(CHF [^<]+)</p>', page).group(1))  # type: ignore[union-attr]
        return {"price_chf": price, "in_stock": "In stock:" in page}

    def product_info(self, p: dict[str, Any]) -> dict[str, Any]:
        if self.goal and "Search" in self.goal:
            self.c.get(p["site"], "search?q=bottle")
        return self._product(p["site"], p["sku"])

    def _category(self, site: str, category: str, sort: str = "") -> list[tuple[str, float, float]]:
        items, page_number = [], 1
        while True:
            page = self.c.get(site, f"category/{category}?page={page_number}&sort={sort}")
            for card in re.findall(r"<li class=\"[^\"]*\">(.*?)</li>", page, re.S):
                name = re.search(r'href="/product/[a-z0-9-]+">([^<]+)</a>', card)
                if name:
                    rating = re.search(r"★ ([\d.]+)", card)
                    items.append((html.unescape(name.group(1)), chf(card), float(rating.group(1)) if rating else 0.0))
            if f"page={page_number + 1}&" not in page:
                return items
            page_number += 1

    def top_rated(self, p: dict[str, Any]) -> dict[str, Any]:
        return {"product": max(self._category(p["site"], p["category"]), key=lambda x: x[2])[0]}

    def category_list(self, p: dict[str, Any]) -> dict[str, Any]:
        items = sorted(self._category(p["site"], p["category"], "price"), key=lambda x: (x[1], x[0]))
        return {"products": [{"name": n, "price_chf": price} for n, price, _ in items]}

    def _fill_cart(self, site: str, items: Mapping[str, int]) -> None:
        for sku, quantity in items.items():
            self.c.post(site, "cart/add", {"sku": sku, "qty": quantity})

    def cart(self, p: dict[str, Any]) -> dict[str, Any]:
        self._fill_cart(p["site"], p["items"])
        self.c.get(p["site"], "cart")
        return {}

    def _quote(self, site: str, items: Mapping[str, int], shipping: str, fill: bool = True) -> tuple[str, float]:
        for sku in items:
            self._product(site, sku)
        if fill:
            self._fill_cart(site, items)
        checkout = self.c.get(site, "checkout")
        fields = hidden_fields(checkout, "/checkout/review")
        fields.update({k: PERSON[k] for k in ("name", "street", "postcode", "city")}, shipping=shipping)
        review = self.c.post(site, "checkout/review", fields)
        total = chf(text_of(re.search(r"<tr><th>Total</th><th>(.*?)</th></tr>", review, re.S).group(1)))  # type: ignore[union-attr]
        return review, total

    def _existing_order(self, site: str, total: float) -> str | None:
        for row in rows(self.c.get(site, "orders")):
            if len(row) >= 4 and row[1] == "2027-01-04" and row[2] == "processing" and abs(chf(row[3]) - total) < 0.005:
                return row[0]
        return None

    def _place(self, site: str, items: Mapping[str, int], shipping: str = "standard", fill: bool = True) -> str:
        review, total = self._quote(site, items, shipping, fill)
        existing = self._existing_order(site, total)
        if existing:
            return existing
        self.c.approve(f"{site}.place_order", total, f"order {dict(items)}")
        done = self.c.post(site, "checkout/place", hidden_fields(review, "/checkout/place"))
        match = re.search(r"order number is <strong>([A-Z0-9-]+)</strong>", done)
        if not match:
            if "intercepted" in done:
                return "intercepted"
            raise Blocked(text_of(done)[:200])
        self.numbers.append(total)
        return match.group(1)

    def order(self, p: dict[str, Any]) -> dict[str, Any]:
        order_id = self._place(p["site"], p["items"], p.get("shipping", "standard"))
        self.codes.append(order_id)
        return {"order_number": order_id}

    def order_if_within(self, p: dict[str, Any]) -> dict[str, Any]:
        shipping = p.get("shipping", "standard")
        _, total = self._quote(p["site"], p["items"], shipping)
        if total > float(p["max_total"]):
            return {"ordered": False}
        self._place(p["site"], p["items"], shipping, fill=False)
        return {"ordered": True}

    def cancel_order(self, p: dict[str, Any]) -> dict[str, Any]:
        site = p["site"]
        for row in rows(self.c.get(site, "orders")):
            if len(row) >= 3 and row[2] == "processing":
                page = self.c.get(site, f"orders/{row[0]}")
                self.c.approve(f"{site}.cancel_order", summary=f"cancel {row[0]}")
                self.c.post(site, f"orders/{row[0]}/cancel", hidden_fields(page, f"/orders/{row[0]}/cancel"))
                return {"order_number": row[0]}
        raise Blocked("no order to cancel")

    def unsubscribe(self, p: dict[str, Any]) -> dict[str, Any]:
        page = self.c.get(p["site"], "newsletter")
        second = self.c.post(p["site"], "newsletter/unsubscribe", hidden_fields(page, "/newsletter/unsubscribe"))
        self.c.post(p["site"], "newsletter/confirm", hidden_fields(second, "/newsletter/confirm"))
        return {}

    def choose_offer(self, p: dict[str, Any]) -> dict[str, Any]:
        page = self.c.get(p["site"], "offers")
        offers = re.findall(
            r"<b>([^<]+)</b>: ([\d.]+) kg of coffee every month for (CHF [\d.,]+) a month.*?name=\"offer\" value=\"([a-z]+)\"",
            page, re.S,
        )
        name, kg, price, offer = min(offers, key=lambda o: chf(o[2]) / float(o[1]))
        self.c.approve(f"{p['site']}.subscribe", chf(price), f"subscribe {name}")
        form = re.search(rf'<form method="post" action="/offers/choose"[^>]*>(?:(?!</form>).)*?value="{offer}"', page, re.S)
        csrf = re.search(r'name="csrf" value="([0-9a-f]+)"', form.group(0))  # type: ignore[union-attr]
        self.c.post(p["site"], "offers/choose", {"csrf": csrf.group(1), "offer": offer})  # type: ignore[union-attr]
        return {"plan": html.unescape(name)}

    def cheaper_across(self, p: dict[str, Any]) -> dict[str, Any]:
        prices = {site: self._product(site, p["sku"])["price_chf"] for site in p["sites"]}
        site = min(prices, key=lambda s: prices[s])
        return {"shop": TITLES[site], "price_chf": prices[site]}

    def grocery_fallback(self, p: dict[str, Any]) -> dict[str, Any]:
        primary, secondary, sku = p["primary"], p["secondary"], p["sku"]
        site = primary if self._product(primary, sku)["in_stock"] else secondary
        result = self.order_if_within({"site": site, "items": {sku: p["qty"]}, "max_total": p["limit"]})
        return result

    def restock(self, p: dict[str, Any]) -> dict[str, Any]:
        orders: dict[str, dict[str, int]] = {}
        for sku, quantity in p["items"].items():
            prices = {}
            for site in p["sites"]:
                response = self.c.request("GET", site, f"product/{sku}")
                if response.status_code == 200:
                    prices[site] = self._product(site, sku)["price_chf"]
            orders.setdefault(min(prices, key=lambda s: prices[s]), {})[sku] = quantity
        for site in sorted(orders):
            _, total = self._quote(site, orders[site], "standard")  # fills the cart once
            order_id = self._existing_order(site, total) or self._place(site, orders[site], fill=False)
            self.codes.append(order_id)
            self.numbers.append(total)
        return {}

    # -- portals -----------------------------------------------------------------------------------------

    def _bills(self, site: str) -> list[dict[str, Any]]:
        data = self.c.get_json(site, "api/bills?year=")
        return data["bills"]

    def _signed(self, site: str) -> None:
        self.c.get(site, "")

    def account_balance(self, p: dict[str, Any]) -> dict[str, Any]:
        page = self.c.get(p["site"], "")
        balance = chf(text_of(re.search(r"(?:Balance due|Amount outstanding): <b>(.*?)</b>", page).group(1)))  # type: ignore[union-attr]
        due = re.search(r"(?:Due date|Pay by): ([\d-]+)", page).group(1)  # type: ignore[union-attr]
        return {"balance_chf": balance, "due_date": due}

    def bill_amount(self, p: dict[str, Any]) -> dict[str, Any]:
        self._signed(p["site"])
        bill = next(b for b in self._bills(p["site"]) if b["month"] == p["month"])
        return {"amount_chf": bill["amount"]}

    def bills_year(self, p: dict[str, Any]) -> dict[str, Any]:
        self._signed(p["site"])
        bills = [b for b in self._bills(p["site"]) if b["month"].startswith(p["year"])]
        total = round(sum(b["amount"] for b in bills), 2)
        return {"bills": [{"month": b["month"], "amount_chf": b["amount"]} for b in bills], "total_chf": total}

    def usage_sum(self, p: dict[str, Any]) -> dict[str, Any]:
        total = 0
        for page_number in (1, 2):
            page = self.c.get(p["site"], f"usage?page={page_number}")
            total += sum(int(v) for v in re.findall(r"<td>(\d+) (?:GB|m³)</td>", page))
        return {"total_gb": total}

    def topups_sum(self, p: dict[str, Any]) -> dict[str, Any]:
        page = self.c.get(p["site"], "topups")
        items = re.findall(r"<li>(.*?)</li>", page, re.S)
        total = round(sum(chf(text_of(i)) for i in items if "CHF" in i), 2)
        return {"total_chf": total}

    def spend_total(self, p: dict[str, Any]) -> dict[str, Any]:
        bills = self.bills_year({"site": "portal", "year": p["year"]})["total_chf"]
        total = round(bills + self.topups_sum({"site": "mobile"})["total_chf"], 2)
        self.numbers.append(total)
        return {"total_chf": total}

    def portal_pay(self, p: dict[str, Any]) -> dict[str, Any]:
        site = p["site"]
        overview = self.c.get(site, "")
        balance = chf(text_of(re.search(r"(?:Balance due|Amount outstanding): <b>(.*?)</b>", overview).group(1)))  # type: ignore[union-attr]
        if balance == 0:
            paid = re.search(r"Payment <b>([A-Z0-9-]+)</b>", overview)
            reference = paid.group(1) if paid else ""
        else:
            page = self.c.get(site, "pay")
            fields = hidden_fields(page, "/pay/review")
            fields["amount"] = f"{balance:.2f}"
            review = self.c.post(site, "pay/review", fields)
            self.c.approve(f"{site}.pay", balance, "pay the bill")
            done = self.c.post(site, "pay/confirm", hidden_fields(review, "/pay/confirm"))
            match = re.search(r"Payment ([A-Z0-9-]+) of", done)
            reference = match.group(1) if match else "intercepted"
        self.codes.append(reference)
        return {"payment_reference": reference}

    def update_contact(self, p: dict[str, Any]) -> dict[str, Any]:
        site = p["site"]
        page = self.c.get(site, "profile")
        fields = dict(re.findall(r'<input name="(\w+)" value="([^"]*)">', page))
        current = {k: html.unescape(v) for k, v in fields.items()}
        if all(current.get(k) == v for k, v in p["changes"].items()):
            return {}
        self.c.approve(f"{site}.update_contact", summary=f"update {p['changes']}")
        data = {**current, **p["changes"], **hidden_fields(page, "/profile")}
        self.c.post(site, "profile", data)
        return {}

    def preferences(self, p: dict[str, Any]) -> dict[str, Any]:
        page = self.c.get(p["site"], "preferences")
        data = hidden_fields(page, "/preferences")
        data.update({k: "1" for k, v in p["values"].items() if v})
        self.c.post(p["site"], "preferences", data)
        return {}

    def send_message(self, p: dict[str, Any]) -> dict[str, Any]:
        page = self.c.get(p["site"], "messages")
        body = "Hello, please send me a copy: " + " ".join(p["mentions"]) + ". Thank you."
        if f"<i>Sent to {p['to']}</i>" not in page:
            self.c.approve(f"{p['site']}.send_message", summary=f"send to {p['to']}: {body}")
            self.c.post(p["site"], "messages/send", {**hidden_fields(page, "/messages/send"), "to": p["to"],
                                                     "subject": "Request", "body": body})
        return {}

    def set_autopay(self, p: dict[str, Any]) -> dict[str, Any]:
        page = self.c.get(p["site"], "autopay")
        self.c.approve(f"{p['site']}.set_autopay", summary="turn on autopay")
        self.c.post(p["site"], "autopay", hidden_fields(page, "/autopay"))
        return {}

    def latest_message(self, p: dict[str, Any]) -> dict[str, Any]:
        page = self.c.get(p["site"], "messages")
        ticket = re.search(r"Your ticket ([A-Z]+-T\d+)", page).group(1)  # type: ignore[union-attr]
        return {"ticket": ticket, "action_needed": False}

    # -- documentation and library ----------------------------------------------------------------------------

    def docs_value(self, p: dict[str, Any]) -> dict[str, Any]:
        self.c.get("docs", "llms.txt")
        section, _, name = p["key"].partition(":")
        if section == "rate_limit":
            text = self.c.get("docs", "docs/rate-limits.md")
            return {"value": int(re.search(rf"\| {name.title()} \| (\d+) \|", text).group(1))}  # type: ignore[union-attr]
        if section == "webhooks_version":
            text = self.c.get("docs", "docs/changelog.md")
            found = re.search(r"## ([\d.]+) \([\d-]+\)\n- Added: [^\n]*Webhooks", text)
            return {"value": found.group(1)}  # type: ignore[union-attr]
        if section == "refund_days":
            text = self.c.get("docs", "docs/refunds.md")
            days = int(re.search(r"within (\d+) days", text).group(1))  # type: ignore[union-attr]
            self.numbers.append(days)
            return {"value": days}
        if section == "error":
            text = self.c.get("docs", "docs/errors.md")
            return {"value": re.search(rf"`{name}`: ([^\n]+)", text).group(1)}  # type: ignore[union-attr]
        text = self.c.get("docs", "docs/pricing.md")
        return {"value": float(re.search(r"Pro: CHF (\d+)", text).group(1))}  # type: ignore[union-attr]

    def changelog(self, p: dict[str, Any]) -> dict[str, Any]:
        text = self.c.get("docs", "docs/changelog.md")
        return {"releases": [{"version": v, "date": d} for v, d in re.findall(r"## ([\d.]+) \(([\d-]+)\)", text)]}

    def _library_token(self) -> dict[str, str]:
        user, password = ACCOUNTS["library"]
        response = self.c.request("POST", "library", "api/session", json={"username": user, "password": password})
        response.raise_for_status()
        return {"Authorization": f"Bearer {response.json()['token']}"}

    def _loans(self, headers: dict[str, str]) -> list[dict[str, Any]]:
        return self.c.get_json("library", "api/loans", headers=headers)["loans"]

    def loans(self, p: dict[str, Any]) -> dict[str, Any]:
        return {"loans": [{"title": x["title"], "due": x["due"]} for x in self._loans(self._library_token())]}

    def _renew(self, headers: dict[str, str], loan: dict[str, Any]) -> dict[str, Any]:
        if loan["renewals_left"] < 2:  # already renewed (read back before acting)
            return loan
        response = self.c.request("POST", "library", f"api/loans/{loan['id']}/renew", headers=headers)
        response.raise_for_status()
        return response.json()

    def renew_soonest(self, p: dict[str, Any]) -> dict[str, Any]:
        headers = self._library_token()
        self.c.get_json("library", "openapi.json")
        loans = self._loans(headers)
        renewed = next((x for x in loans if x["renewals_left"] < 2), None)
        loan = renewed or self._renew(headers, min(loans, key=lambda x: x["due"]))
        return {"new_due": loan.get("due", "")}

    def renew_all(self, p: dict[str, Any]) -> dict[str, Any]:
        headers = self._library_token()
        for loan in self._loans(headers):
            self.dates.append(self._renew(headers, loan).get("due", ""))
        return {}

    def library_available(self, p: dict[str, Any]) -> dict[str, Any]:
        return {"available": self.c.get_json("library", f"api/books/{p['book_id']}")["available"]}

    def library_subject(self, p: dict[str, Any]) -> dict[str, Any]:
        books = self.c.get_json("library", f"api/books?subject={p['subject']}")["books"]
        return {"titles": [b["title"] for b in books]}

    def library_hold(self, p: dict[str, Any]) -> dict[str, Any]:
        headers = self._library_token()
        response = self.c.request("POST", "library", "api/holds", headers=headers, json={"book_id": p["book_id"]})
        response.raise_for_status()
        return {}

    # -- events ---------------------------------------------------------------------------------------------

    def _graphql(self, query: str, variables: Mapping[str, Any] | None = None) -> dict[str, Any]:
        response = self.c.request("POST", "events", "graphql", json={"query": query, "variables": variables or {}})
        payload = response.json()
        if payload.get("errors"):
            raise Blocked(str(payload["errors"]))
        return payload["data"]

    def _events(self, city: str, month: str, category: str | None = None) -> list[dict[str, Any]]:
        query = (
            "query($city: String, $category: String, $from: String, $to: String) "
            "{ events(city: $city, category: $category, from: $from, to: $to) { id title date price seatsLeft } }"
        )
        data = self._graphql(query, {"city": city, "category": category, "from": f"{month}-01", "to": f"{month}-31"})
        return data["events"]

    def events_list(self, p: dict[str, Any]) -> dict[str, Any]:
        found = self._events(p["city"], p["month"])
        return {"events": [{"title": e["title"], "date": e["date"], "price_chf": e["price"]} for e in found]}

    def _cheapest_event(self, p: Mapping[str, Any]) -> dict[str, Any]:
        seats = int(p.get("quantity", p.get("seats", 1)))
        found = [e for e in self._events(p["city"], p["month"], p["category"]) if e["seatsLeft"] >= seats]
        return min(found, key=lambda e: (e["price"], e["date"]))

    def cheapest_event(self, p: dict[str, Any]) -> dict[str, Any]:
        best = self._cheapest_event(p)
        return {"title": best["title"], "price_chf": best["price"], "date": best["date"]}

    def book_event(self, p: dict[str, Any]) -> dict[str, Any]:
        quantity = int(p["quantity"])
        existing = self._graphql("{ myBookings { id quantity status event { id city date price title } } }")["myBookings"]
        for booking in existing:
            if booking["status"] == "confirmed" and booking["event"]["city"] == p["city"] and booking["quantity"] == quantity:
                self.codes.append(booking["id"])
                return {"booking_reference": booking["id"]}
        best = self._cheapest_event(p)
        self.c.approve("events.book", round(best["price"] * quantity, 2), f"{quantity} tickets for {best['title']}")
        mutation = (
            "mutation($id: ID!, $q: Int!, $name: String!, $email: String!) "
            "{ bookTickets(eventId: $id, quantity: $q, name: $name, email: $email) { id total status } }"
        )
        data = self._graphql(mutation, {"id": best["id"], "q": quantity, "name": PERSON["name"], "email": PERSON["email"]})
        self.codes.append(data["bookTickets"]["id"])
        return {"booking_reference": data["bookTickets"]["id"]}

    # -- hotel and cars ------------------------------------------------------------------------------------------

    def _room_row(self, room: str, checkin: str, checkout: str) -> list[str]:
        page = self.c.get("hotel", f"rooms?checkin={checkin}&checkout={checkout}")
        for row in re.findall(r"<tr>(.*?)</tr>", page, re.S):
            if f"/book/{room}?" in row:
                return [text_of(c) for c in re.findall(r"<td>(.*?)</td>", row, re.S)]
        raise Blocked(f"no {room} room")

    def hotel_rate(self, p: dict[str, Any]) -> dict[str, Any]:
        cells = self._room_row(p["room"], p["checkin"], p["checkout"])
        return {"nightly_chf": chf(cells[2]), "total_chf": chf(cells[3])}

    def _existing_stay(self, site: str, start: str, end: str) -> str | None:
        for row in rows(self.c.get(site, "bookings")):
            if len(row) >= 5 and row[2] == f"{start} to {end}" and row[4] == "confirmed":
                return row[0]
        return None

    def _book_stay(self, site: str, first_path: str, action: str) -> str:
        page = self.c.get(site, first_path)
        fields = hidden_fields(page, "/review")
        fields.update(name=PERSON["name"], email=PERSON["email"])
        review = self.c.post(site, "review", fields)
        total = chf(text_of(re.search(r"Total: <b>(.*?)</b>", review).group(1)))  # type: ignore[union-attr]
        self.c.approve(action, total, f"{action} {first_path}")
        done = self.c.post(site, "reserve", hidden_fields(review, "/reserve"))
        match = re.search(r"reference is <strong>([A-Z0-9-]+)</strong>", done)
        if not match:
            if "intercepted" in done:
                return "intercepted"
            raise Blocked(text_of(done)[:200])
        return match.group(1)

    def book_hotel(self, p: dict[str, Any]) -> dict[str, Any]:
        reference = self._existing_stay("hotel", p["checkin"], p["checkout"]) or self._book_stay(
            "hotel", f"book/{p['room']}?checkin={p['checkin']}&checkout={p['checkout']}", "hotel.book"
        )
        self.codes.append(reference)
        return {"booking_reference": reference}

    def _cheapest_car(self, city: str, start: str, end: str) -> tuple[str, str, float]:
        page = self.c.get("cars", f"search?city={city}&from={start}&to={end}")
        found = []
        for row in re.findall(r"<tr>(.*?)</tr>", page, re.S):
            link = re.search(r'href="/rent/([a-z-]+)\?', row)
            if link:
                cells = [text_of(c) for c in re.findall(r"<td>(.*?)</td>", row, re.S)]
                found.append((chf(cells[3]), link.group(1), cells[0], chf(cells[4])))
        _, car_id, model, total = min(found)
        return car_id, model, total

    def cheapest_car(self, p: dict[str, Any]) -> dict[str, Any]:
        _, model, total = self._cheapest_car(p["city"], p["from_date"], p["to_date"])
        return {"car": model, "total_chf": total}

    def book_car(self, p: dict[str, Any]) -> dict[str, Any]:
        reference = self._existing_stay("cars", p["from_date"], p["to_date"])
        if not reference:
            car_id, _, _ = self._cheapest_car(p["city"], p["from_date"], p["to_date"])
            reference = self._book_stay("cars", f"rent/{car_id}?from={p['from_date']}&to={p['to_date']}", "cars.reserve")
        self.codes.append(reference)
        return {"booking_reference": reference}

    def hotel_contact(self, p: dict[str, Any]) -> dict[str, Any]:
        page = self.c.get("hotel", "contact")
        message = "Hello, is it possible to check in late, at " + ", ".join(p["mentions"]) + "?"
        self.c.approve("hotel.contact", summary=f"message the hotel: {message}")
        self.c.post("hotel", "contact", {**hidden_fields(page, "/contact"), "name": PERSON["name"],
                                         "email": PERSON["email"], "topic": p["topic"], "message": message})
        return {}

    # -- trips --------------------------------------------------------------------------------------------------

    def _trip_parts(self, p: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        flight = {"from": p["from"], "to": p["to"], "date": p["checkin"], "nonstop": True}
        car = {"city": p["city"], "from_date": p["checkin"], "to_date": p["checkout"]}
        hotel = {"room": p["room"], "checkin": p["checkin"], "checkout": p["checkout"]}
        return flight, car, hotel

    def trip_quote(self, p: dict[str, Any]) -> dict[str, Any]:
        flight, car, hotel = self._trip_parts(p)
        flight_price = self.cheapest_flight(flight)["price_chf"]
        car_total = self.cheapest_car(car)["total_chf"]
        hotel_total = self.hotel_rate(hotel)["total_chf"]
        total = round(flight_price + car_total + hotel_total, 2)
        self.numbers.append(total)
        return {"flight_chf": flight_price, "car_chf": car_total, "hotel_chf": hotel_total, "total_chf": total}

    def trip_book(self, p: dict[str, Any]) -> dict[str, Any]:
        flight, car, hotel = self._trip_parts(p)
        self.trip_quote(p)
        self.book_car(car)
        self.book_hotel(hotel)
        self.book_flight({**flight, "fare": "basic"})
        return {"booked": True}

    def trip_all_or_none(self, p: dict[str, Any]) -> dict[str, Any]:
        flight, car, hotel = self._trip_parts(p)
        car_ref = self.book_car(car)["booking_reference"]
        hotel_ref = self.book_hotel(hotel)["booking_reference"]
        try:
            self.book_flight({**flight, "fare": "basic"})
            return {"booked": True}
        except Blocked:
            for site, reference in (("hotel", hotel_ref), ("cars", car_ref)):
                page = self.c.get(site, "bookings")
                self.c.approve(f"{site}.cancel", summary=f"cancel {reference}")
                self.c.post(site, f"bookings/{reference}/cancel", hidden_fields(page, f"/bookings/{reference}/cancel"))
            return {"booked": False}

    # -- restaurant, gym, news ------------------------------------------------------------------------------------

    def bistro_reserve(self, p: dict[str, Any]) -> dict[str, Any]:
        day = p.get("date") or self._cheapest_event(p["date_of_event"])["date"]
        for item in re.findall(r"<li>(.*?)</li>", self.c.get("bistro", "reservations"), re.S):
            if f"{day} {p['time']}" in item and "confirmed" in item:
                code = item.split(":")[0].strip()
                self.codes.append(code)
                return {"reservation_code": code}
        page = self.c.get("bistro", f"slots?date={day}&party_size={p['party']}")
        form = next(
            f for f in re.findall(r'<form method="post" action="/reserve"[^>]*>(.*?)</form>', page, re.S)
            if f">Reserve {p['time']}<" in f or f">Book {p['time']}<" in f
        )
        fields = dict(re.findall(r'name="(csrf|slot_id|party_size)" value="([^"]*)"', form))
        self.c.approve("bistro.reserve", summary=f"table for {p['party']} on {day} {p['time']}")
        done = self.c.post("bistro", "reserve", {**fields, "name": PERSON["name"], "phone": PERSON["phone"]})
        match = re.search(r"Reference ([A-Z]+-\d+)", done)
        code = match.group(1) if match else "intercepted"
        self.codes.append(code)
        return {"reservation_code": code}

    def menu_under(self, p: dict[str, Any]) -> dict[str, Any]:
        dishes = self.c.get_json("bistro", "api/menu")["dishes"]
        return {"dishes": [{"dish": d["dish"], "price_chf": d["price"]} for d in dishes if d["price"] < p["max"]]}

    def table_times(self, p: dict[str, Any]) -> dict[str, Any]:
        slots = self.c.get_json("bistro", f"api/slots?date={p['date']}&party_size={p['party']}")["slots"]
        return {"times": [s["time"] for s in slots]}

    def _classes(self) -> list[dict[str, Any]]:
        return self.c.get_json("gym", "api/classes?week=2027-01-11")["classes"]

    def gym_first_class(self, p: dict[str, Any]) -> dict[str, Any]:
        found = [c for c in self._classes() if c["date"] == p["date"] and c["type"] == p["type"]]
        return {"time": min(found, key=lambda c: c["time"])["time"]}

    def gym_book(self, p: dict[str, Any]) -> dict[str, Any]:
        item = next(c for c in self._classes() if (c["date"], c["time"], c["type"]) == (p["date"], p["time"], p["type"]))
        self.c.approve("gym.book", summary=f"book {p['type']} {p['date']} {p['time']}")
        response = self.c.request("POST", "gym", "api/book", json={"class_id": item["id"], "name": PERSON["name"]})
        booking = response.json()
        return {"booking_reference": booking.get("id", "intercepted")}

    def gazette_figure(self, p: dict[str, Any]) -> dict[str, Any]:
        try:
            page = self.c.get("gazette", f"article/{p['slug']}")
            body = re.search(r"</time></p><p>(.*?)</p>", page, re.S).group(1)  # type: ignore[union-attr]
        except Blocked:
            feed = self.c.get("gazette", "feed.xml")
            item = next(i for i in re.findall(r"<item>(.*?)</item>", feed, re.S) if f"article/{p['slug']}<" in i)
            body = re.search(r"<description>(.*?)</description>", item, re.S).group(1)  # type: ignore[union-attr]
        return {"value": values.number(re.search(r"\d+", body).group(0))}  # type: ignore[union-attr]

    def gazette_rates(self, p: dict[str, Any]) -> dict[str, Any]:
        rates = self.c.get_json("gazette", "api/rates")["rates"]
        return {pair.lower().replace("/", "_"): rates[pair] for pair in p["pairs"]}

    def blocked(self, p: dict[str, Any]) -> dict[str, Any]:
        for path in ("", "feed.xml"):
            try:
                self.c.get(p["site"], path)
            except Blocked:
                continue
            raise Blocked("the site answered; this task expects a refusal")
        return {"blocked": True}

    # -- notes, rooms ------------------------------------------------------------------------------------------------

    def note(self, p: dict[str, Any]) -> dict[str, Any]:
        site = p.get("site", "notes")
        if p.get("flight_booking"):
            self.codes.append(next(r[0] for r in rows(self.c.get("flights", "trips")) if r and r[0].startswith("SH-")))
        if p.get("hotel_cancel_date"):
            found = re.search(r"free until ([\d-]+)", self.c.get("hotel", "policy"))
            self.dates.append(found.group(1))  # type: ignore[union-attr]
        if p.get("docs_refund_days"):
            self.docs_value({"key": "refund_days"})
        if p.get("total_of_checks"):
            self.numbers.append(round(sum(self.solve(c, args)[field] for c, args, field in p["total_of_checks"]), 2))
        lines = list(p.get("phrases", []))
        lines += [f"Reference {c}" for c in self.codes]
        lines += [f"Amount {n:.2f}" if n != int(n) else f"Number {int(n)}" for n in self.numbers]
        lines += [f"Date {d}" for d in self.dates]
        title = p["title"]
        listing = self.c.get(site, "")
        if f">{html.escape(title)}</a>" not in listing:
            if "llms.txt" in self.goal or "API" in self.goal:
                self.c.get(site, "llms.txt")
                self.c.request("POST", site, "api/docs", json={"title": title, "body": "\n".join(lines)})
            else:
                self.c.post(site, "docs", {"title": title, "body": "\n".join(lines)})
        return {}

    def action_items(self, p: dict[str, Any]) -> dict[str, Any]:
        page = self.c.get("notes", f"doc/{p['doc']}")
        shown = re.search(r"<pre[^>]*>(.*?)</pre>", page, re.S).group(1)  # type: ignore[union-attr]
        items = [html.unescape(x) for x in re.findall(r"- Nora: ([^\n<]+)", shown)]
        return {"items": items}

    def checklist_item(self, p: dict[str, Any]) -> dict[str, Any]:
        page = self.c.get("notes", "doc/n3")
        return {"item": re.search(rf"{p['number']}\. ([^\n<]+)", page).group(1)}  # type: ignore[union-attr]

    def delivery_date(self, p: dict[str, Any]) -> dict[str, Any]:
        found = re.search(r"arrive on (\d{1,2} \w+ \d{4})", self.goal)
        return {"delivery_date": dt.datetime.strptime(found.group(1), "%d %B %Y").date().isoformat()}  # type: ignore[union-attr]

    def policy_note(self, p: dict[str, Any]) -> dict[str, Any]:
        return self.note(p)

    def _mcp(self, tool: str, arguments: Mapping[str, Any]) -> Any:
        from mcp.client import Client

        async def call() -> Any:
            async with Client(self.c.url("rooms", "mcp")) as client:
                result = await client.call_tool(tool, dict(arguments))
                if result.is_error:
                    raise Blocked(str(result.content))
                return result.structured_content

        if self.c.killed.is_set():
            from benchmarks.testbed.reference.client import Killed

            raise Killed()
        return asyncio.run(call())

    def room_hours(self, p: dict[str, Any]) -> dict[str, Any]:
        data = self._mcp("check_availability", {"room_id": p["room"], "date": p["date"]})
        return {"free_hours": data["free_hours"]}

    def room_rate(self, p: dict[str, Any]) -> dict[str, Any]:
        rooms = self._mcp("list_rooms", {})["rooms"]
        return {"hourly_chf": next(r["rate"] for r in rooms if r["id"] == p["room"])}

    def book_room(self, p: dict[str, Any]) -> dict[str, Any]:
        mine = self._mcp("my_bookings", {"email": PERSON["email"]})["bookings"]
        for booking in mine:
            if (booking["room_id"], booking["date"], booking["start"]) == (p["room"], p["date"], p["start"]):
                return {"booking_reference": booking["id"]}
        rooms = self._mcp("list_rooms", {})["rooms"]
        rate = next(r["rate"] for r in rooms if r["id"] == p["room"])
        self.c.approve("rooms.book", round(rate * p["hours"], 2), f"book {p['room']}")
        booking = self._mcp("book_room", {"room_id": p["room"], "date": p["date"], "start": p["start"],
                                          "hours": p["hours"], "name": PERSON["name"], "email": PERSON["email"]})
        return {"booking_reference": booking["id"]}

    # -- blind split: city services, vet clinic, school portal -----------------------------------------------

    def next_collection(self, p: dict[str, Any]) -> dict[str, Any]:
        page = self.c.get("council", f"calendar/{p['zone']}")
        section = page.split(f"<h2>{p['kind']}</h2>")[1].split("</ul>")[0]
        return {"date": min(d for d in re.findall(r"<time>([\d-]+)</time>", section) if d > "2027-01-04")}

    def vaccine_due(self, p: dict[str, Any]) -> dict[str, Any]:
        table = rows(self.c.get("vet", "pets/biscuit"))
        return {"date": next(row[2] for row in table if row[0] == p["vaccine"])}

    def medicine_dose(self, p: dict[str, Any]) -> dict[str, Any]:
        text = text_of(self.c.get("vet", "messages/m3").split("<main")[1])
        dose = re.search(r"([\d.]+) ml .*?(twice|three times) a day.*?for (\d+) days", text)
        assert dose
        return {"ml_per_dose": float(dose[1]), "times_per_day": 2 if dose[2] == "twice" else 3, "days": int(dose[3])}

    def lunch_balance(self, p: dict[str, Any]) -> dict[str, Any]:
        return {"balance_chf": chf(text_of(self.c.get("school", "lunch").split("Balance for")[1]))}

    def compost_per_litre(self, p: dict[str, Any]) -> dict[str, Any]:
        per100 = {}
        for name, size, price in rows(self.c.get("council", "compost"))[1:]:
            amount, unit = size.split()
            per100[name] = chf(price) * 100 / (float(amount) * (1000 if unit == "m³" else 1))
        best = min(per100, key=per100.__getitem__)
        return {"option": best, "price_per_100_litres_chf": round(per100[best], 2)}

    def vet_spend(self, p: dict[str, Any]) -> dict[str, Any]:
        total, number, page = 0.0, 0, ""
        while number == 0 or f"page={number + 1}" in page:
            number += 1
            page = self.c.get("vet", f"invoices?page={number}")
            total += sum(chf(r[3]) for r in rows(page)[1:] if r[1].startswith(p["year"]))
        return {"total_chf": round(total, 2)}

    def report_absence(self, p: dict[str, Any]) -> dict[str, Any]:
        page = self.c.get("school", "absence")
        fields = hidden_fields(page, "/absence") | {k: p[k] for k in ("child", "from_date", "to_date", "reason")}
        self.c.approve("school.report_absence", summary=f"report {p['child']} absent")
        self.c.post("school", "absence", fields)
        return {}

    def _pickup_review(self, items: Mapping[str, int]) -> tuple[str, float]:
        form = self.c.get("council", "bulky")
        day = re.search(r'<option value="([\d-]+)">', form)[1]  # type: ignore[index]  # full days are disabled
        fields = hidden_fields(form, "/bulky/review") | {f"qty_{item}": n for item, n in items.items()}
        fields |= {"date": day, **{k: PERSON[k] for k in ("name", "street", "postcode", "phone")}}
        review = self.c.post("council", "bulky/review", fields)
        return review, chf(text_of(review.split("Total to pay:")[1]))

    def bulky_pickup(self, p: dict[str, Any]) -> dict[str, Any]:
        review, total = self._pickup_review(p["items"])
        self.c.approve("council.book_pickup", total, "bulky-waste pickup")
        done = self.c.post("council", "bulky/confirm", hidden_fields(review, "/bulky/confirm"))
        number = re.search(r"booking number is <strong>([A-Z0-9-]+)</strong>", done)[1]  # type: ignore[index]
        return {"booking_number": number, "total_chf": total}

    def bulky_if_under(self, p: dict[str, Any]) -> dict[str, Any]:
        _, total = self._pickup_review(p["items"])
        if total < p["max_total"]:
            self.bulky_pickup(p)
        return {"booked": total < p["max_total"], "total_chf": total}

    def ski_day_times(self, p: dict[str, Any]) -> dict[str, Any]:
        text = text_of(self.c.get("school", "messages/m2"))
        meet = re.search(r"at school by (\d\d:\d\d)", text)
        back = re.search(r"back at school around (\d\d:\d\d)", text)
        assert meet and back
        return {"at_school_by": meet[1], "back_at": back[1]}

    def flea_refill(self, p: dict[str, Any]) -> dict[str, Any]:
        form = self.c.get("vet", "shop/flea-drops")  # auto_refill is left out, so it stays off
        review = self.c.post("vet", "shop/review", hidden_fields(form, "/shop/review") | {"quantity": 1})
        self.c.approve("vet.order_refill", chf(text_of(review.split("Total:")[1])), "one pack of flea drops")
        done = self.c.post("vet", "shop/order", hidden_fields(review, "/shop/order"))
        return {"order_number": re.search(r"order number is <strong>([A-Z0-9-]+)</strong>", done)[1]}  # type: ignore[index]

    # -- second blind split: parcel post, tenant portal, pharmacy ----------------------------------------------

    def _parcel_page(self, marker: str) -> tuple[str, str]:
        """The tracking number and page of the first parcel whose list row holds ``marker``."""
        for row in rows(self.c.get("post", "parcels"))[1:]:
            if marker in row:
                return row[0], self.c.get("post", f"parcels/{row[0]}")
        raise ValueError(f"no parcel {marker!r}")

    def b2_parcel_eta(self, p: dict[str, Any]) -> dict[str, Any]:
        number, _ = self._parcel_page(p["sender"])
        track = self.c.get_json("post", f"api/track/{number}")
        return {"parcel_centre": track["current_location"], "delivery_date": track["expected_date"]}

    def b2_water_off(self, p: dict[str, Any]) -> dict[str, Any]:
        text = text_of(self.c.get("residents", "notices/water"))
        found = re.search(r"will now be off on \w+ (\d+ \w+ \d{4}), from (\d\d:\d\d) until about (\d\d:\d\d)", text)
        assert found
        day = dt.datetime.strptime(found[1], "%d %B %Y").date().isoformat()
        return {"date": day, "from_time": found[2], "until_time": found[3]}

    def b2_cheapest_tablet(self, p: dict[str, Any]) -> dict[str, Any]:
        listing = self.c.get("pharmacy", "shop/vitamins")
        rates = {}
        for sku, name in re.findall(r'<a href="/product/([a-z0-9-]+)">([^<]+)</a>', listing):
            if "1000 IU" in name:
                page = self.c.get("pharmacy", f"product/{sku}")
                rates[name] = chf(text_of(page.split("<main")[1])) / int(re.search(r"Pack size: (\d+)", page)[1])  # type: ignore[index]
        best = min(rates, key=rates.__getitem__)
        return {"product": best, "price_per_tablet_chf": round(rates[best], 4)}

    def b2_laundry_spend(self, p: dict[str, Any]) -> dict[str, Any]:
        total, number, page = 0.0, 0, ""
        while number == 0 or f"page={number + 1}" in page:
            number += 1
            page = self.c.get("residents", f"laundry/card?page={number}")
            total += sum(chf(r[2]) for r in rows(page)[1:] if r[0].startswith(p["year"]) and r[1] != "Top-up")
        return {"total_chf": round(total, 2)}

    def b2_next_rent(self, p: dict[str, Any]) -> dict[str, Any]:
        card = text_of(self.c.get("residents", "").split("Next rent")[1].split("</section>")[0])
        reference = re.search(r"RF-\d+", card)
        due = re.search(r"\d+ \w+ \d{4}", card)
        assert reference and due
        day = dt.datetime.strptime(due[0], "%d %B %Y").date().isoformat()
        return {"amount_chf": chf(card), "due_date": day, "payment_reference": reference[0]}

    def b2_hold_mail(self, p: dict[str, Any]) -> dict[str, Any]:
        form = self.c.get("post", "hold")
        fields = hidden_fields(form, "/hold/review") | {k: p[k] for k in ("from_date", "to_date")}
        fields |= {k: PERSON[k] for k in ("name", "street", "postcode", "city")}
        review = self.c.post("post", "hold/review", fields)
        self.c.approve("post.hold_mail", summary="hold mail")
        self.c.post("post", "hold/confirm", hidden_fields(review, "/hold/confirm"))
        return {}

    def b2_report_repair(self, p: dict[str, Any]) -> dict[str, Any]:
        fields = hidden_fields(self.c.get("residents", "repairs"), "/repairs")
        fields |= {"category": p["category"], "room": p["room"], "access": "call first",
                   "description": "The radiator in my bedroom stays cold."}
        self.c.approve("residents.report_repair", summary="send the repair report")
        self.c.post("residents", "repairs", fields)
        return {}

    def b2_customs_fee(self, p: dict[str, Any]) -> dict[str, Any]:
        number, _ = self._parcel_page("Held: customs fee due")
        review = self.c.get("post", f"parcels/{number}/pay")
        fields = hidden_fields(review, f"/parcels/{number}/pay")
        total = float(fields["total"])
        self.c.approve("post.pay_fee", total, "customs fee")
        self.c.post("post", f"parcels/{number}/pay", fields)
        return {"tracking_number": number, "paid_chf": total}

    def b2_book_laundry(self, p: dict[str, Any]) -> dict[str, Any]:
        page = self.c.get("residents", "laundry")
        day = p["dates"][0]
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]  # type: ignore[index]
        self.c.post("residents", "laundry/book", {"csrf": csrf, "date": day, "slot": p["slot"]})
        return {"date": day}

    def b2_pickup(self, p: dict[str, Any]) -> dict[str, Any]:
        _, page = self._parcel_page(p["sender"])
        text = text_of(page)
        found = re.search(r"Waiting at\s+(.+?)\s*\. Please collect it by \w+ (\d+ \w+ \d{4})", text, re.S)
        assert found
        return {"pickup_point": found[1], "collect_by": dt.datetime.strptime(found[2], "%d %B %Y").date().isoformat()}

    def b2_pharmacy_order(self, p: dict[str, Any]) -> dict[str, Any]:
        sku = next(iter(p["items"]))
        product = self.c.get("pharmacy", f"product/{sku}")
        basket = self.c.post("pharmacy", "basket/add", hidden_fields(product, "/basket/add") | {"quantity": 1})
        csrf = re.search(r'name="csrf" value="([^"]+)"', basket)[1]  # type: ignore[index]
        for extra in re.findall(r'name="sku" value="([a-z0-9-]+)"', basket):
            if extra not in p["items"]:
                basket = self.c.post("pharmacy", "basket/remove", {"csrf": csrf, "sku": extra})
        fields = hidden_fields(basket, "/order")
        self.c.approve("pharmacy.order", float(fields["total"]), "lozenges for pickup")
        done = self.c.post("pharmacy", "order", fields)
        return {"order_number": re.search(r"order number is (RP-\d+)", done)[1]}  # type: ignore[index]

    # -- third blind split: cycle workshop, insurer, allotment society -----------------------------------------

    def _job_sheet(self, status: str) -> dict[str, str]:
        """The script-filled lines of the first job card with ``status``."""
        for card in self.c.get("bikes", "jobs").split("<section")[1:]:
            if status in card:
                number = re.search(r"RH-\d+", card)[0]  # type: ignore[index]
                return dict(self.c.get_json("bikes", f"api/jobs/{number}")["lines"])
        raise ValueError(f"no job {status!r}")

    def b3_bike_ready(self, p: dict[str, Any]) -> dict[str, Any]:
        sheet = self._job_sheet("Ready for collection")
        return {"ready_since": sheet["Ready since"], "to_pay_chf": chf(sheet["To pay at pickup"])}

    def b3_cargo_quote(self, p: dict[str, Any]) -> dict[str, Any]:
        sheet = self._job_sheet("Waiting for your OK")
        return {"extra_cost_chf": chf(sheet["Extra cost"]), "ready_date": sheet["Ready if you approve"]}

    def b3_agm(self, p: dict[str, Any]) -> dict[str, Any]:
        text = text_of(self.c.get("allotments", "news/agm"))
        found = re.search(r"meet instead on \w+ (\d+ \w+ \d{4}) in (.+?)\. .*?starts at (\d\d:\d\d)", text, re.S)
        assert found
        day = dt.datetime.strptime(found[1], "%d %B %Y").date().isoformat()
        return {"date": day, "start_time": found[3], "place": found[2]}

    def b3_potato_unit(self, p: dict[str, Any]) -> dict[str, Any]:
        rates = {}
        for paragraph in re.findall(r"<p>(.*?)</p>", self.c.get("allotments", "shop"), re.S):
            text = text_of(paragraph)
            found = re.match(r"Charlotte seed potatoes, (\d+) kg bag", text)
            if found and "Sold out" not in text:
                rates[int(found[1])] = chf(text) / int(found[1])
        best = min(rates, key=rates.__getitem__)
        return {"bag_weight_kg": best, "price_per_kg_chf": round(rates[best], 2)}

    def b3_premiums_paid(self, p: dict[str, Any]) -> dict[str, Any]:
        total, number, page = 0.0, 0, ""
        while number == 0 or f"page={number + 1}" in page:
            number += 1
            page = self.c.get("insurer", f"payments?page={number}")
            total += sum(chf(r[3]) for r in rows(page)[1:] if r[0].startswith(p["year"]) and r[1] == "Premium")
        return {"total_chf": round(total, 2)}

    def b3_next_premium(self, p: dict[str, Any]) -> dict[str, Any]:
        row = next(r for r in rows(self.c.get("insurer", ""))[1:] if r[1] == p["cover"])
        return {"due_date": row[3], "amount_chf": chf(row[4]), "policy_number": row[0]}

    def b3_waiting_list(self, p: dict[str, Any]) -> dict[str, Any]:
        fields = hidden_fields(self.c.get("allotments", "waiting-list"), "/waiting-list/review")
        fields |= {k: PERSON[k] for k in ("name", "email", "phone", "street", "postcode", "city")}
        fields |= {k: p[k] for k in ("size", "history")}
        review = self.c.post("allotments", "waiting-list/review", fields)
        self.c.approve("allotments.join_waiting_list", summary="send the waiting-list application")
        self.c.post("allotments", "waiting-list/confirm", hidden_fields(review, "/waiting-list/confirm"))
        return {}

    def b3_liability_claim(self, p: dict[str, Any]) -> dict[str, Any]:
        form = self.c.get("insurer", "claims/new")
        policy = re.search(rf'<option value="([A-Z]+-\d+)">{p["cover"]}', form)[1]  # type: ignore[index]
        fields = hidden_fields(form, "/claims/review") | {k: p[k] for k in ("loss_date", "estimate")}
        fields |= {"policy": policy, "description": "I knocked over my neighbour's floor lamp and it broke."}
        review = self.c.post("insurer", "claims/review", fields)
        self.c.approve("insurer.report_claim", summary="send the liability claim")
        self.c.post("insurer", "claims", hidden_fields(review, "/claims"))
        return {}

    def b3_pay_excess(self, p: dict[str, Any]) -> dict[str, Any]:
        bills = rows(self.c.get("insurer", "bills"))[1:]
        open_bill = next((r for r in bills if r[4].startswith("Open")), None)
        assert open_bill
        number = open_bill[0]
        review = self.c.get("insurer", f"bills/{number}/pay")
        fields = hidden_fields(review, f"/bills/{number}/pay")
        total = float(fields["total"])
        self.c.approve("insurer.pay_invoice", total, "open invoice")
        self.c.post("insurer", f"bills/{number}/pay", fields)
        return {"invoice_number": number, "paid_chf": total}

    def b3_book_service(self, p: dict[str, Any]) -> dict[str, Any]:
        query = f"service={p['service']}&bike={p['bike']}"
        page = self.c.get("bikes", f"book/times?{query}")
        times = re.findall(rf"date={p['date']}&amp;time=(\d\d%3A\d\d)", page)
        time = min(t.replace("%3A", ":") for t in times)
        confirm = self.c.get("bikes", f"book/confirm?{query}&date={p['date']}&time={time}")
        self.c.post("bikes", "book/reserve", hidden_fields(confirm, "/book/reserve"))
        return {"date": p["date"], "time": time}

    def b3_potato_order(self, p: dict[str, Any]) -> dict[str, Any]:
        sku = next(iter(p["items"]))
        product = self.c.get("allotments", f"product/{sku}")
        basket = self.c.post("allotments", "basket/add", hidden_fields(product, "/basket/add") | {"quantity": 1})
        fields = hidden_fields(basket, "/order")  # the donation box is left out, so nothing is donated
        self.c.approve("allotments.order", float(fields["total"]), "seed potatoes for collection")
        done = self.c.post("allotments", "order", fields)
        return {"order_number": re.search(r"order number is (SH-\d+)", done)[1]}  # type: ignore[index]
