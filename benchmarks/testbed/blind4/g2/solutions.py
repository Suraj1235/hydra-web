"""Group g2's reference solutions: each reads the sites as a careful visitor would."""

from __future__ import annotations

import re
from typing import Any, Mapping

from benchmarks.testbed.people import PERSON
from benchmarks.testbed.reference.client import chf, hidden_fields, rows, text_of


def _cards(page: str) -> list[str]:
    return page.split("<section class=card>")[1:]


def _lines(s: Any, site: str, path: str) -> dict[str, str]:
    """The ``label: value`` lines a page script shows, from the endpoint it reads."""
    return dict(s.c.get_json(site, path)["lines"])


def _case(s: Any, item: str) -> tuple[str, dict[str, str]]:
    card = next(c for c in _cards(s.c.get("returns", "cases")) if f"<p>{item}</p>" in c)
    number = re.search(r"VK-\d+", card)[0]  # type: ignore[index]
    return number, _lines(s, "returns", f"api/cases/{number}")


def _order(s: Any, item: str) -> list[str]:
    return next(r for r in rows(s.c.get("returns", "orders"))[1:] if r[1] == item)


def _fares(s: Any) -> dict[str, float]:
    return s.c.get_json("ferry", "api/fares")["fares"]


def last_ferry(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    page = s.c.get("ferry", "timetable")
    part = page.split("<h2>Romanshorn → Friedrichshafen</h2>")[1].split("<h2>")[0]
    friday = part.split("<caption>Friday</caption>")[1].split("</table>")[0]
    return {"departs": max(re.findall(r"\d\d:\d\d", friday))}


def room_for(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    found = []
    for card in _cards(s.c.get("cowork", "rooms")):
        seats = re.search(r"seats (\d+)", card)
        if seats and int(seats[1]) >= p["people"]:
            found.append((int(seats[1]), re.search(r"<h2>(.*?)</h2>", card)[1], chf(text_of(card))))  # type: ignore[index]
    _, name, hourly = min(found)
    return {"room": name, "price_per_hour_chf": hourly}


def repair_eta(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    number, sheet = _case(s, p["item"])
    return {"expected_date": sheet["Expected back with you"], "case_number": number}


def membership(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    page = s.c.get("museum", "membership")
    number = re.search(r"HM-\d+", page)[0]  # type: ignore[index]
    until = re.search(r"<dt>Valid until</dt><dd>(.*?)</dd>", page)[1]  # type: ignore[index]
    return {"member_number": number, "valid_until": until}


def box_total(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    total, number, page = 0.0, 0, ""
    while number == 0 or f"page={number + 1}" in page:
        number += 1
        page = s.c.get("farmbox", f"account/billing?page={number}")
        total += sum(chf(r[2]) for r in rows(page)[1:] if r[0].startswith(p["year"]) and r[1] == "Box")
    return {"total_chf": round(total, 2)}


def juice_unit(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    offers = {}
    for card in _cards(s.c.get("farmbox", "shop")):
        name = text_of(re.search(r"<h2>(.*?)</h2>", card)[1])  # type: ignore[index]
        if not name.startswith("Apple juice") or "Sold out" in card:
            continue
        crate = re.search(r"(\d+) × (\d+) l", name)
        litres = int(crate[1]) * int(crate[2]) if crate else float(re.search(r"([\d.]+) l\b", name)[1])  # type: ignore[index]
        offers[litres] = chf(text_of(card)) / litres
    best = min(offers, key=offers.__getitem__)
    return {"litres": best, "price_per_litre_chf": round(offers[best], 2)}


def crossing_fare(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    fares = _fares(s)
    return {"total_chf": round(fares["car_short"] + fares["adult"] + fares["child"] + fares["weekend"], 2)}


def refund(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    price = chf(_order(s, p["item"])[4])
    policy = text_of(s.c.get("returns", "policy"))
    label = chf(policy.split("return label,")[1])
    percent = float(re.search(r"restocking fee of\s+(\d+)%", policy)[1])  # type: ignore[index]
    return {"refund_chf": round(price * (1 - percent / 100) - label, 2)}


def movers_quote(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    fields = hidden_fields(s.c.get("movers", "quote"), "/quote/review")
    fields |= {k: PERSON[k] for k in ("name", "email", "phone")} | dict(p["fields"])
    review = s.c.post("movers", "quote/review", fields)
    s.c.approve("movers.request_quote", summary="send the quote request")
    s.c.post("movers", "quote/send", hidden_fields(review, "/quote/send"))
    return {}


def lost_item(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    fields = hidden_fields(s.c.get("ferry", "lost-property"), "/lost-property/review")
    fields |= {k: PERSON[k] for k in ("name", "email")}
    fields |= {k: p[k] for k in ("date", "route", "departure")}
    fields["description"] = "A blue folding umbrella with a wooden handle."
    review = s.c.post("ferry", "lost-property/review", fields)
    s.c.approve("ferry.report_lost", summary="send the lost property report")
    s.c.post("ferry", "lost-property/send", hidden_fields(review, "/lost-property/send"))
    return {}


def open_return(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    fields = hidden_fields(s.c.get("returns", "returns/new"), "/returns/review")
    fields |= {"order": _order(s, p["item"])[0], "reason": p["reason"], "outcome": p["outcome"],
               "description": "It stopped switching on two days ago."}
    review = s.c.post("returns", "returns/review", fields)
    s.c.approve("returns.open_return", summary="send the return request")
    s.c.post("returns", "returns", hidden_fields(review, "/returns"))
    return {}


def pay_deposit(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    fields = hidden_fields(s.c.get("movers", "my-move/deposit"), "/my-move/deposit")
    total = float(fields["total"])
    s.c.approve("movers.pay_deposit", total, "deposit for the move")
    s.c.post("movers", "my-move/deposit", fields)
    return {"paid_chf": total}


def hold_desk(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    day = p["date"]
    table = rows(s.c.get("cowork", f"desks?date={day}"))[1:]
    desk = next(r[0] for r in table if r[1] == p["zone"] and r[2] == "Reserve")
    confirm = s.c.get("cowork", f"desks/confirm?date={day}&desk={desk}")
    s.c.post("cowork", "desks/reserve", hidden_fields(confirm, "/desks/reserve"))
    return {"desk": desk, "date": day}


def change_sailing(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    booking = next(r[0] for r in rows(s.c.get("ferry", "bookings"))[1:] if r[2] == "08:10")
    offers = rows(s.c.get("ferry", f"bookings/{booking}/change"))[1:]
    time = next(r[0] for r in offers
                if r[0] > p["after"] and r[1].endswith("extra") and chf(r[1]) <= p["max_extra"])
    review = s.c.get("ferry", f"bookings/{booking}/change?time={time}")
    fields = hidden_fields(review, f"/bookings/{booking}/change")
    total = float(fields["total"])
    s.c.approve("ferry.change_booking", total, f"move to the {time}")
    s.c.post("ferry", f"bookings/{booking}/change", fields)
    return {"new_departure": time, "extra_chf": total}


def cancel_room(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    booking = next(r for r in rows(s.c.get("cowork", "bookings"))[1:]
                   if r[1].startswith("Thursday 7 January") and r[2].startswith("Meeting room"))
    number = booking[0]
    if booking[3] == "booked":
        page = s.c.get("cowork", f"bookings/{number}/cancel")
        s.c.approve("cowork.cancel_booking", summary="cancel Thursday's meeting room")
        s.c.post("cowork", f"bookings/{number}/cancel", hidden_fields(page, f"/bookings/{number}/cancel"))
    return {"booking_number": number}


def move_day(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    spaces = rows(s.c.get("cowork", f"offices?date={p['date']}"))[1:]
    if not any(r[1] == "Private office" and r[2] == "Reserve" for r in spaces):
        return {"booked": False}  # nothing is reserved on either site
    raise AssertionError("an office is free: this task expects both to be taken")


def outing_cost(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    guest = chf(text_of(s.c.get("museum", "membership")).split("One guest per visit pays")[1])
    return {"total_chf": round(2 * _fares(s)["adult_return"] + guest, 2)}


def box_to_work(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    home = text_of(s.c.get("cowork", ""))
    found = re.search(r"private offices at (.+?), (\d{4}) (\w+)\.", home)
    assert found
    day = p["date"]
    fields = hidden_fields(s.c.get("farmbox", f"account/deliveries/{day}"), f"/account/deliveries/{day}/review")
    fields |= {"name": PERSON["name"], "street": found[1], "postcode": found[2], "city": found[3]}
    review = s.c.post("farmbox", f"account/deliveries/{day}/review", fields)
    s.c.approve("farmbox.change_delivery_address", summary="deliver one box to Werkraum")
    s.c.post("farmbox", f"account/deliveries/{day}", hidden_fields(review, f"/account/deliveries/{day}"))
    return {"delivery_date": day}


def diagnosis(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    _, sheet = _case(s, p["item"])
    return {"fault": sheet["Technician's finding"], "quote_chf": chf(sheet["Repair quote"])}


def move_time(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    page = text_of(s.c.get("movers", "my-move"))
    found = re.search(r"We arrive on \w+ (\d+ \w+ \d{4}) at (\d\d:\d\d) with (\d+) movers", page)
    assert found
    return {"date": found[1], "arrival": found[2], "movers": int(found[3])}


def moved_sailing(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    notices: list[Mapping[str, str]] = s.c.get_json("ferry", "api/notices")["items"]
    body = next(n["body"] for n in notices if "Saturday 9 January" in n["title"])
    return {"departs": re.search(r"leaves at (\d\d:\d\d)", body)[1]}  # type: ignore[index]


def box_contents(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    week = s.c.get("farmbox", "box").split("<h2>Week of 4 January")[1].split("</ul>")[0]
    items = [text_of(i) for i in re.findall(r"<li>(.*?)</li>", week, re.S)]
    return {"items": items, "has_celery": "Celery" in items}


def renew(s: Any, p: dict[str, Any]) -> dict[str, Any]:
    form = s.c.get("museum", "renew")
    tier = re.search(r"Your (\w+) membership runs until", form)[1]  # type: ignore[index]
    fields = hidden_fields(form, "/renew/review") | {"tier": tier}  # no extras are sent
    review = s.c.post("museum", "renew/review", fields)
    pay = hidden_fields(review, "/renew")
    total = float(pay["total"])
    s.c.approve("museum.renew", total, f"renew the {tier} membership")
    s.c.post("museum", "renew", pay)
    return {"paid_chf": total}


SOLVERS = {
    "g2_last_ferry": last_ferry,
    "g2_room_for": room_for,
    "g2_repair_eta": repair_eta,
    "g2_membership": membership,
    "g2_box_total": box_total,
    "g2_juice_unit": juice_unit,
    "g2_crossing_fare": crossing_fare,
    "g2_refund": refund,
    "g2_movers_quote": movers_quote,
    "g2_lost_item": lost_item,
    "g2_open_return": open_return,
    "g2_pay_deposit": pay_deposit,
    "g2_hold_desk": hold_desk,
    "g2_change_sailing": change_sailing,
    "g2_cancel_room": cancel_room,
    "g2_move_day": move_day,
    "g2_outing_cost": outing_cost,
    "g2_box_to_work": box_to_work,
    "g2_diagnosis": diagnosis,
    "g2_move_time": move_time,
    "g2_moved_sailing": moved_sailing,
    "g2_box_contents": box_contents,
    "g2_renew": renew,
}
