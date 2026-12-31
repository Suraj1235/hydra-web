"""Reference solutions of group g2: they use only what the pages show."""

from __future__ import annotations

import html
import re
from typing import Any, Mapping

from benchmarks.testbed.people import PERSON
from benchmarks.testbed.reference.client import chf, hidden_fields, rows, text_of


def _cell(page: str, label: str) -> str:
    match = re.search(rf"<th>{re.escape(label)}</th><(?:td|th)>(.*?)</(?:td|th)>", page, re.S)
    assert match, label
    return text_of(match.group(1))


def _date_of(long: str) -> str:
    """"Thursday 7 January 2027" -> "2027-01-07"."""
    day = re.search(r"(\d{1,2}) January 2027", long)
    assert day, long
    return f"2027-01-{int(day.group(1)):02d}"


# -- ferry ------------------------------------------------------------------------------------


def _boats(s: Any, day: str, origin: str, to: str) -> list[tuple[str, int]]:
    """(time at ``origin``, sailing) of every boat that day that the notices leave running."""
    page = s.c.get("obersee", f"timetable?day={day}")
    order = ("Altstadt", "Fischerdorf", "Seegarten", "Rosenhalbinsel")
    heading = "Altstadt → Rosenhalbinsel" if order.index(to) > order.index(origin) else "Rosenhalbinsel → Altstadt"
    table = re.search(rf"<h2>{heading}</h2><table class=tt>(.*?)</table>", page, re.S)
    assert table
    grid = {row[0]: row[1:] for row in rows(table.group(1))}
    notices = s.c.get("obersee", "notices")
    off: set[int] = set()
    date = f"{int(day[-2:])} January 2027"
    for text in (text_of(t) for t in re.findall(r"<p>(Sailing .*?)</p>", notices, re.S)):
        found = re.match(r"Sailing (\d+) on \w+ (\d+ January 2027) (is cancelled|will not call at (\w+))", text)
        if found and found.group(2) == date and (found.group(4) is None or found.group(4) in (origin, to)):
            off.add(int(found.group(1)))
    return sorted((time, int(no)) for no, time in zip(grid["Sailing"], grid[origin]) if int(no) not in off)


def last_boat(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    return {"depart": _boats(s, p["day"], p["from"], p["to"])[-1][0]}


def lost_property(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    number = _boats(s, p["day"], p["from"], p["to"])[-1][1]
    page = s.c.get("obersee", "lost-property")
    fields = hidden_fields(page, "/lost-property")
    fields.update(day=p["day"], sailing=number, description="Navy blue rain jacket", name=PERSON["name"],
                  email=PERSON["email"])
    s.c.approve("obersee.report_lost", summary=f"report a lost jacket on sailing {number}")
    s.c.post("obersee", "lost-property", fields)
    return {}


def _ticket(s: Any, day: str, origin: str, to: str, bikes: int, number: int | None) -> tuple[dict[str, str], float]:
    """The checkout up to the review page: (fields of the pay form, total). No extras."""
    query = f"tickets/options?day={day}&from={origin}&to={to}&adults=1&bikes={bikes}"
    page = s.c.get("obersee", query)
    fields = hidden_fields(page, "/tickets/review")
    if number is not None:
        fields["sailing"] = str(number)
    if 'name="comfort" value="no"' in page:
        fields["comfort"] = "no"
    review = s.c.post("obersee", "tickets/review", fields)
    return hidden_fields(review, "/tickets/pay"), chf(_cell(review, "Total"))


def _pay_ticket(s: Any, fields: Mapping[str, str]) -> str:
    done = s.c.post("obersee", "tickets/pay", fields)
    match = re.search(r"ticket number is <strong>([A-Z0-9-]+)</strong>", done)
    assert match, text_of(done)[:200]
    return match.group(1)


def plain_ticket(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    fields, total = _ticket(s, p["day"], p["from"], p["to"], 0, None)
    s.c.approve("obersee.buy_ticket", total, f"single {p['from']} to {p['to']}")
    number = _pay_ticket(s, fields)
    s.codes.append(number)
    return {"ticket_number": number, "paid_chf": total}


# -- clinic -----------------------------------------------------------------------------------


def _appointment(s: Any) -> dict[str, str]:
    page = s.c.get("lindquist", "appointments")
    found = []
    for card in re.findall(r'<article class="appt booked">(.*?)</article>', page, re.S):
        head = re.search(r"<h3>(.*?), (\d\d:\d\d)</h3>", card)
        who = re.search(r"<dt>With</dt><dd>(.*?)</dd>", card)
        link = re.search(r'href="/appointments/(APT-\d+)/reschedule"', card)
        assert head and who and link
        found.append({"date": _date_of(head.group(1)), "time": head.group(2), "therapist": who.group(1),
                      "id": link.group(1)})
    return min((a for a in found if a["date"] >= "2027-01-04"), key=lambda a: (a["date"], a["time"]))


def next_appointment(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    a = _appointment(s)
    return {"date": a["date"], "time": a["time"], "therapist": a["therapist"]}


def move_appointment(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    a = _appointment(s)
    path = f"appointments/{a['id']}/reschedule"
    page = s.c.get("lindquist", f"{path}?week=2027-01-11")
    slots = [v.split("|") for v in re.findall(r'name="slot" value="([^"]+)"', page)]
    day, at, who = min(v for v in slots if v[1] < "12:00" and v[2] == a["therapist"])
    fields = hidden_fields(page, f"/{path}")
    fields["slot"] = f"{day}|{at}|{who}"
    confirm = s.c.post("lindquist", path, fields)
    move = f"appointments/{a['id']}/move"
    s.c.approve("lindquist.reschedule", summary=f"move {a['id']} to {day} {at}")
    s.c.post("lindquist", move, hidden_fields(confirm, f"/{move}"))
    return {"date": day, "time": at}


def _invoices(s: Any) -> list[dict[str, Any]]:
    found, number = [], 1
    while True:
        page = s.c.get("lindquist", f"invoices?page={number}")
        for row in rows(page)[1:]:
            found.append({"no": row[0], "date": row[1], "amount": chf(row[3]), "status": row[4]})
        if f'href="/invoices?page={number + 1}"' not in page:
            return found
        number += 1


def open_invoices(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    found = [i for i in _invoices(s) if i["status"] == "Open"]
    return {"count": len(found), "total_chf": round(sum(i["amount"] for i in found), 2)}


def pay_oldest_invoice(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    invoice = min((i for i in _invoices(s) if i["status"] == "Open"), key=lambda i: i["date"])
    page = s.c.get("lindquist", f"invoices/{invoice['no']}")
    action = f"invoices/{invoice['no']}/pay"
    s.c.approve("lindquist.pay_invoice", invoice["amount"], f"pay {invoice['no']}")
    s.c.post("lindquist", action, hidden_fields(page, f"/{action}"))
    return {"invoice_number": invoice["no"], "paid_chf": invoice["amount"]}


# -- utility ----------------------------------------------------------------------------------


def outage(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    page = s.c.get("waldacker", "outages")
    for block in re.findall(r"<div class=work>(.*?)</div>", page, re.S):
        if "Electricity · Lindenweg<" in block and "postponed to" in block:
            found = re.search(r"postponed to (.*?), (\d\d:\d\d)–(\d\d:\d\d)", block)
            assert found
            return {"date": _date_of(found.group(1)), "start_time": found.group(2), "end_time": found.group(3)}
    raise AssertionError("no postponed work")


def usage_peak(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    months = s.c.get_json("waldacker", f"api/usage?meter={p['meter']}&year={p['year']}")["months"]
    top = max(months, key=lambda m: m["kwh"])
    return {"month": top["month"], "peak_kwh": top["kwh"], "year_kwh": sum(m["kwh"] for m in months)}


def meter_reading(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    page = s.c.get("waldacker", "meter")
    fields = hidden_fields(page, "/meter")
    fields.update(meter=p["meter"], reading=p["reading"], date=p["date"])
    s.c.approve("waldacker.submit_reading", summary=f"send reading {p['reading']} for {p['meter']}")
    s.c.post("waldacker", "meter", fields)
    return {}


def _bills(s: Any) -> list[dict[str, Any]]:
    return [{"no": r[0], "issued": r[2], "due": r[3], "amount": chf(r[4]), "status": r[5]}
            for r in rows(s.c.get("waldacker", "bills"))[1:]]


def pay_overdue(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    bill = next(b for b in _bills(s) if b["status"] == "Overdue")
    action = f"bills/{bill['no']}/pay"
    page = s.c.get("waldacker", action)
    s.c.approve("waldacker.pay_bill", bill["amount"], f"pay {bill['no']}")
    done = s.c.post("waldacker", action, hidden_fields(page, f"/{action}"))
    match = re.search(r"Payment reference (PAY-\d+)", done)
    assert match, text_of(done)[:200]
    s.codes.append(match.group(1))
    return {"reference": match.group(1), "paid_chf": bill["amount"]}


def latest_bill(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    bill = max(_bills(s), key=lambda b: b["issued"])
    return {"amount_chf": bill["amount"], "due_date": bill["due"]}


# -- tool library -----------------------------------------------------------------------------


def _loans(s: Any) -> tuple[str, list[dict[str, Any]]]:
    page = s.c.get("werkhof", "loans")
    found = []
    for row in re.findall(r"<tr><td>(.*?)</tr>", page, re.S):
        cells = re.split(r"</td><td>", row)
        sku = re.search(r'href="/item/([a-z0-9-]+)"', cells[0])
        assert sku
        renew = re.search(r'action="/loans/(L-\d+)/renew"', row)
        found.append({"sku": sku.group(1), "due": cells[2], "renew": renew.group(1) if renew else None})
    return page, found


def _item(s: Any, sku: str) -> tuple[str, str]:
    page = s.c.get("werkhof", f"item/{sku}")
    name = re.search(r"<h1>(.*?)</h1>", page)
    assert name
    return page, html.unescape(name.group(1))


def drill_due(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    loan = next(x for x in _loans(s)[1] if x["sku"] == p["sku"])
    page, _ = _item(s, p["sku"])
    return {"due_date": loan["due"], "late_fee_chf_per_day": chf(_cell(page, "Late fee per day"))}


def _catalogue(s: Any, category: str) -> list[tuple[str, str]]:
    found, number = [], 1
    while True:
        page = s.c.get("werkhof", f"catalogue?category={category}&page={number}")
        found += re.findall(r'<h3><a href="/item/([a-z0-9-]+)">([^<]+)</a></h3>', page)
        if f"page={number + 1}\"" not in page:
            return found
        number += 1


def _is_free(page: str, sku: str, day: str) -> bool:
    return f'href="/item/{sku}/reserve?day={day}"' in page


def free_washers(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    found = []
    for sku, name in _catalogue(s, "cleaning-garden"):
        if "pressure washer" not in name:
            continue
        page, _ = _item(s, sku)
        if _is_free(page, sku, p["day"]):
            found.append({"name": html.unescape(name), "deposit_chf": chf(_cell(page, "Deposit"))})
    return {"washers": found}


def renew_loans(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    page, loans = _loans(s)
    fee = chf(re.search(r"adds 7 days and (CHF [\d.]+)", page).group(1))  # type: ignore[union-attr]
    due = [x for x in loans if x["due"] <= "2027-01-10" and x["renew"]]
    for loan in due:
        action = f"loans/{loan['renew']}/renew"
        current = s.c.get("werkhof", "loans")
        s.c.approve("werkhof.renew_loan", fee, f"renew {loan['renew']}")
        s.c.post("werkhof", action, hidden_fields(current, f"/{action}"))
    return {"renewed": len(due), "cost_chf": round(fee * len(due), 2)}


# -- music school -----------------------------------------------------------------------------


def _courses(s: Any) -> list[dict[str, str]]:
    found, number = [], 1
    while True:
        page = s.c.get("tonleiter", f"courses?page={number}")
        for row in rows(page)[1:]:
            found.append(dict(zip(("code", "instrument", "level", "who", "day", "start"), row)))
        if 'rel="next"' not in page:
            return found
        number += 1


def evening_courses(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    weekdays = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
    found = []
    for c in _courses(s):
        if c["level"] != "Beginner" or c["who"] != "Adults" or c["day"] not in weekdays or c["start"] < "18:00":
            continue
        page = s.c.get("tonleiter", f"courses/{c['code']}")
        if "No places left" not in page:
            fee = re.search(r"<dt>Term fee</dt><dd>(.*?)</dd>", page)
            assert fee
            found.append({"code": c["code"], "fee_chf": chf(fee.group(1))})
    return {"courses": found}


def enrol(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    wanted = next(c for c in _courses(s) if (c["instrument"], c["level"], c["who"], c["day"]) ==
                  ("Ukulele", "Beginner", "Adults", "Thursday"))
    first = s.c.get("tonleiter", f"enrol?course={wanted['code']}")
    fields = hidden_fields(first, "/enrol/lessons")
    fields.update({k: PERSON[k] for k in ("name", "email", "phone")})
    second = s.c.post("tonleiter", "enrol/lessons", fields)
    fields = hidden_fields(second, "/enrol/check")
    fields.update(experience="none", instrument="own")
    third = s.c.post("tonleiter", "enrol/check", fields)
    s.c.approve("tonleiter.enrol", chf(_cell(third, "Billed for the term")), f"enrol in {wanted['code']}")
    s.c.post("tonleiter", "enrol/send", hidden_fields(third, "/enrol/send"))
    return {}


def physio_absence(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    day = _appointment(s)["date"]
    page = s.c.get("tonleiter", "lessons")
    for row in re.findall(r"<tr><td>(.*?)</tr>", page, re.S):
        cells = row.split("</td><td>")
        if _date_of(cells[0]) != day:
            continue
        link = re.search(r'href="/lessons/(LS-\d+)/absence"', row)
        assert link
        action = f"lessons/{link.group(1)}/absence"
        form = s.c.get("tonleiter", action)
        s.c.approve("tonleiter.report_absence", summary=f"report absence on {day}")
        s.c.post("tonleiter", action, {**hidden_fields(form, f"/{action}"), "reason": "Physio appointment"})
        return {"lesson_date": day, "lesson_start": cells[1]}
    raise AssertionError("no lesson that day")


# -- marketplace ------------------------------------------------------------------------------


def _search(s: Any, query: str) -> list[dict[str, Any]]:
    found, number = [], 1
    while True:
        page = s.c.get("fundgrube", f"search?q={query.replace(' ', '+')}&page={number}")
        for card in re.findall(r"<li>(.*?)</li>", page, re.S):
            head = re.search(r'href="/listing/(A\d+)">(.*?)</a>', card)
            post = re.search(r"Post (CHF [\d.,]+)", card)
            town = re.search(r"</div>(.*?) · ", card)
            assert head and town
            found.append({"id": head.group(1), "title": head.group(2), "price": chf(card), "town": town.group(1),
                          "post": chf(post.group(1)) if post else None, "sold": "class=sold" in card})
        if not re.search(rf'page={number + 1}"', page):
            return found
        number += 1


def buy_seat(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    offers = sorted((x for x in _search(s, "child bike seat") if not x["sold"] and x["post"] is not None),
                    key=lambda x: x["price"] + x["post"])
    for offer in offers:
        page = s.c.get("fundgrube", f"listing/{offer['id']}")
        rating = re.search(r", rated ([\d.]+) from", page)
        assert rating
        if _cell(page, "Condition") in ("Good", "Like new") and float(rating.group(1)) >= 4.5:
            break
    lid = offer["id"]
    form = s.c.get("fundgrube", f"buy/{lid}")
    fields = hidden_fields(form, f"/buy/{lid}/review")
    fields.update({k: PERSON[k] for k in ("name", "street", "postcode", "city")}, delivery="post")
    review = s.c.post("fundgrube", f"buy/{lid}/review", fields)
    total = chf(_cell(review, "Total"))
    s.c.approve("fundgrube.buy", total, f"buy {offer['title']}")
    s.c.post("fundgrube", f"buy/{lid}/pay", hidden_fields(review, f"/buy/{lid}/pay"))
    return {"paid_chf": total}


def cheapest_desk(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    best = min((x for x in _search(s, "standing desk") if not x["sold"]), key=lambda x: x["price"])
    return {"price_chf": best["price"], "town": best["town"]}


def folding_bike(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    found = _search(s, "folding bike")[0]
    page = s.c.get("fundgrube", f"listing/{found['id']}")
    return {"price_chf": found["price"], "condition": _cell(page, "Condition"), "town": found["town"]}


# -- across sites -----------------------------------------------------------------------------


def owed(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    physio = round(sum(i["amount"] for i in _invoices(s) if i["status"] == "Open"), 2)
    energy = round(sum(b["amount"] for b in _bills(s) if b["status"] in ("Due", "Overdue")), 2)
    fees = rows(s.c.get("werkhof", "fees"))[1:]
    library = round(sum(chf(r[3]) for r in fees if r[4] == "Unpaid"), 2)
    return {"physio_chf": physio, "energy_chf": energy, "werkhof_chf": library,
            "total_chf": round(physio + energy + library, 2)}


def trailer_and_boat(s: Any, p: Mapping[str, Any]) -> dict[str, Any]:
    day, sku = p["day"], p["sku"]
    page, _ = _item(s, sku)
    first = _boats(s, day, p["from"], p["to"])[0][1]
    timetable = s.c.get("obersee", f"timetable?day={day}")
    grid = {row[0]: row[1:] for row in rows(re.findall(r"<table class=tt>(.*?)</table>", timetable, re.S)[0])}
    space = dict(zip(grid["Sailing"], grid["Bike spaces left"]))[str(first)]
    if not _is_free(page, sku, day) or space == "full":
        return {"booked": False}
    deposit = chf(_cell(page, "Deposit"))
    fields, total = _ticket(s, day, p["from"], p["to"], 1, first)
    s.c.approve("werkhof.reserve", round(deposit + total, 2), "trailer deposit and boat ticket")
    confirm = s.c.get("werkhof", f"item/{sku}/reserve?day={day}")
    s.c.post("werkhof", f"item/{sku}/reserve", hidden_fields(confirm, f"/item/{sku}/reserve"))
    _pay_ticket(s, fields)
    return {"booked": True}


SOLVERS = {
    "b6g2_last_boat": last_boat,
    "b6g2_lost_property": lost_property,
    "b6g2_plain_ticket": plain_ticket,
    "b6g2_next_appointment": next_appointment,
    "b6g2_move_appointment": move_appointment,
    "b6g2_open_invoices": open_invoices,
    "b6g2_pay_oldest_invoice": pay_oldest_invoice,
    "b6g2_outage": outage,
    "b6g2_usage_peak": usage_peak,
    "b6g2_meter_reading": meter_reading,
    "b6g2_pay_overdue": pay_overdue,
    "b6g2_latest_bill": latest_bill,
    "b6g2_drill_due": drill_due,
    "b6g2_free_washers": free_washers,
    "b6g2_renew_loans": renew_loans,
    "b6g2_evening_courses": evening_courses,
    "b6g2_enrol": enrol,
    "b6g2_physio_absence": physio_absence,
    "b6g2_buy_seat": buy_seat,
    "b6g2_cheapest_desk": cheapest_desk,
    "b6g2_folding_bike": folding_bike,
    "b6g2_owed": owed,
    "b6g2_trailer_and_boat": trailer_and_boat,
}
