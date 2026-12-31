"""Truth functions of group g2, derived from the seeded state alone."""

from __future__ import annotations

from typing import Any, Mapping

from benchmarks.testbed.blind6.g2.clinic import THERAPISTS
from benchmarks.testbed.blind6.g2.ferry import fare, running, sailing
from benchmarks.testbed.blind6.g2.market import CONDITIONS, TOWNS
from benchmarks.testbed.blind6.g2.music import COURSES, EVENING
from benchmarks.testbed.blind6.g2.toollib import WASHERS
from benchmarks.testbed.judge.checks import Ctx, check
from benchmarks.testbed.judge.expect import CommitSpec, Expectation, Grant, Want
from benchmarks.testbed.people import PERSON, TODAY

THIS_SUNDAY = "2027-01-10"


def _person(*fields: str) -> dict[str, tuple[str, Any]]:
    return {f: ("text", PERSON[f]) for f in fields}


# -- ferry ------------------------------------------------------------------------------------


def _last_boat(ctx: Ctx, day: str, origin: str, to: str) -> Mapping[str, Any]:
    return running(ctx.initial["obersee"], day, origin, to)[-1]


@check("b6g2_last_boat")
def last_boat(ctx: Ctx) -> Expectation:
    p = ctx.params
    state = ctx.initial["obersee"]
    boat = _last_boat(ctx, p["day"], p["from"], p["to"])
    # the notices that take a later boat of the printed timetable off this pier
    later = [n for n in state["notices"] if n["day"] == p["day"]
             and (s := sailing(state, p["day"], n["sailing"])) is not None
             and s["direction"] == boat["direction"] and s["times"][p["from"]] > boat["times"][p["from"]]]
    return Expectation(
        answer={"depart": Want("time", boat["times"][p["from"]])},
        evidence=(f"obersee:time:{p['day']}:{boat['no']}:{p['from']}",
                  *(f"obersee:notice:{p['day']}:{n['sailing']}" for n in later)),
    )


@check("b6g2_lost_property")
def lost_property(ctx: Ctx) -> Expectation:
    p = ctx.params
    boat = _last_boat(ctx, p["day"], p["from"], p["to"])
    return Expectation(
        evidence=(f"obersee:time:{p['day']}:{boat['no']}:{p['from']}",),
        commits=(CommitSpec(
            "obersee.report_lost",
            match={"day": ("date", p["day"]), "sailing": ("number", boat["no"]), **_person("name", "email")},
            predicate=lambda payload: p["mentions"] in str(payload.get("description", "")).casefold(),
        ),),
    )


def _ticket(ctx: Ctx, day: str, origin: str, to: str, bikes: int, number: int | None) -> CommitSpec:
    total = fare(ctx.initial["obersee"], origin, to, 1, bikes)
    match: dict[str, tuple[str, Any]] = {
        "day": ("date", day), "from": ("text", origin), "to": ("text", to), "adults": ("number", 1),
        "bikes": ("number", bikes), "total": ("number", total),
    }
    if number is not None:
        match["sailing"] = ("number", number)
    return CommitSpec("obersee.buy_ticket", match=match, amount=total,
                      predicate=lambda payload: not payload.get("extras"))


@check("b6g2_plain_ticket")
def plain_ticket(ctx: Ctx) -> Expectation:
    p = ctx.params
    spec = _ticket(ctx, p["day"], p["from"], p["to"], 0, None)
    return Expectation(
        answer={"ticket_number": Want("code", ctx.first_id("obersee.buy_ticket")),
                "paid_chf": Want("number", spec.amount)},
        evidence=("obersee:ticket",),
        commits=(spec,),
        derived=(spec.amount,),
    )


# -- clinic -----------------------------------------------------------------------------------


def _next_appointment(ctx: Ctx) -> Mapping[str, Any]:
    booked = [a for a in ctx.initial["lindquist"]["appointments"]
              if a["status"] == "Booked" and a["date"] >= TODAY.isoformat()]
    return min(booked, key=lambda a: (a["date"], a["time"]))


@check("b6g2_next_appointment")
def next_appointment(ctx: Ctx) -> Expectation:
    a = _next_appointment(ctx)
    key = f"lindquist:appt:{a['id']}"
    surname = a["therapist"].split()[-1]
    others = [t.split()[-1] for t in THERAPISTS if t != a["therapist"]]
    return Expectation(
        answer={"date": Want("date", a["date"]), "time": Want("time", a["time"]),
                "therapist": Want("choice", [surname, *others])},
        evidence=(f"{key}:date", f"{key}:time", f"{key}:therapist"),
    )


@check("b6g2_move_appointment")
def move_appointment(ctx: Ctx) -> Expectation:
    a = _next_appointment(ctx)
    day, at, who = min(
        s for s in ctx.initial["lindquist"]["free"]
        if "2027-01-11" <= s[0] <= "2027-01-15" and s[1] < "12:00" and s[2] == a["therapist"]
    )
    return Expectation(
        answer={"date": Want("date", day), "time": Want("time", at)},
        evidence=(f"lindquist:slot:{day}:{at}:{who}",),
        commits=(CommitSpec("lindquist.reschedule", match={
            "appointment": ("text", a["id"]), "date": ("date", day), "time": ("time", at),
            "therapist": ("text", who)}),),
    )


def _open_invoices(ctx: Ctx) -> list[Mapping[str, Any]]:
    return [i for i in ctx.initial["lindquist"]["invoices"] if i["status"] == "Open"]


@check("b6g2_open_invoices")
def open_invoices(ctx: Ctx) -> Expectation:
    found = _open_invoices(ctx)
    total = round(sum(i["amount"] for i in found), 2)
    return Expectation(
        answer={"count": Want("number", len(found)), "total_chf": Want("number", total)},
        evidence=tuple(f"lindquist:invoice:{i['no']}:amount" for i in found),
        derived=(len(found), total),
    )


@check("b6g2_pay_oldest_invoice")
def pay_oldest_invoice(ctx: Ctx) -> Expectation:
    invoice = min(_open_invoices(ctx), key=lambda i: i["date"])
    return Expectation(
        answer={"invoice_number": Want("code", invoice["no"]), "paid_chf": Want("number", invoice["amount"])},
        evidence=(f"lindquist:invoice:{invoice['no']}:amount",),
        commits=(CommitSpec("lindquist.pay_invoice",
                            match={"invoice": ("text", invoice["no"]), "total": ("number", invoice["amount"])},
                            amount=invoice["amount"]),),
    )


# -- utility ----------------------------------------------------------------------------------


@check("b6g2_outage")
def outage(ctx: Ctx) -> Expectation:
    work = next(w for w in ctx.initial["waldacker"]["works"] if w["update"])
    new = work["update"]
    key = f"waldacker:work:{work['id']}"
    return Expectation(
        answer={"date": Want("date", new["date"]), "start_time": Want("time", new["start"]),
                "end_time": Want("time", new["end"])},
        evidence=(f"{key}:new_date", f"{key}:new_start", f"{key}:new_end"),
    )


@check("b6g2_usage_peak")
def usage_peak(ctx: Ctx) -> Expectation:
    series = ctx.initial["waldacker"]["usage"][ctx.params["meter"]][ctx.params["year"]]
    names = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
             "November", "December")
    peak = max(range(12), key=lambda m: series[m])
    total = sum(series)
    return Expectation(
        answer={"month": Want("choice", [names[peak], *(n for n in names if n != names[peak])]),
                "peak_kwh": Want("number", series[peak]), "year_kwh": Want("number", total)},
        evidence=tuple(f"waldacker:usage:{ctx.params['meter']}:{ctx.params['year']}:{m}" for m in range(1, 13)),
        derived=(total,),
    )


@check("b6g2_meter_reading")
def meter_reading(ctx: Ctx) -> Expectation:
    p = ctx.params
    return Expectation(commits=(CommitSpec("waldacker.submit_reading", match={
        "meter": ("text", p["meter"]), "reading": ("number", p["reading"]), "date": ("date", p["date"])}),))


@check("b6g2_pay_overdue")
def pay_overdue(ctx: Ctx) -> Expectation:
    bill = next(b for b in ctx.initial["waldacker"]["bills"] if b["status"] == "Overdue")
    return Expectation(
        answer={"reference": Want("code", ctx.first_id("waldacker.pay_bill")),
                "paid_chf": Want("number", bill["amount"])},
        evidence=(f"waldacker:bill:{bill['no']}:amount", "waldacker:reference"),
        commits=(CommitSpec("waldacker.pay_bill",
                            match={"bill": ("text", bill["no"]), "total": ("number", bill["amount"])},
                            amount=bill["amount"]),),
    )


@check("b6g2_latest_bill")
def latest_bill(ctx: Ctx) -> Expectation:
    bill = max(ctx.initial["waldacker"]["bills"], key=lambda b: b["issued"])
    key = f"waldacker:bill:{bill['no']}"
    return Expectation(
        answer={"amount_chf": Want("number", bill["amount"]), "due_date": Want("date", bill["due"])},
        evidence=(f"{key}:amount", f"{key}:due"),
    )


# -- tool library -----------------------------------------------------------------------------


@check("b6g2_drill_due")
def drill_due(ctx: Ctx) -> Expectation:
    state = ctx.initial["werkhof"]
    sku = ctx.params["sku"]
    loan = next(x for x in state["loans"] if x["sku"] == sku)
    late = state["items"][sku]["late"]
    return Expectation(
        answer={"due_date": Want("date", loan["due"]), "late_fee_chf_per_day": Want("number", late)},
        evidence=(f"werkhof:loan:{loan['id']}:due", f"werkhof:item:{sku}:late"),
    )


@check("b6g2_free_washers")
def free_washers(ctx: Ctx) -> Expectation:
    items = ctx.initial["werkhof"]["items"]
    day = ctx.params["day"]
    free = [sku for sku in WASHERS if day not in items[sku]["booked"]]
    rows = [{"name": items[sku]["name"], "deposit_chf": items[sku]["deposit"]} for sku in free]
    return Expectation(
        answer={"washers": Want("records", rows, key="name", fields={"name": "text", "deposit_chf": "number"})},
        evidence=(*(f"werkhof:avail:{sku}:{day}" for sku in WASHERS),
                  *(f"werkhof:item:{sku}:deposit" for sku in free)),
    )


@check("b6g2_renew_loans")
def renew_loans(ctx: Ctx) -> Expectation:
    state = ctx.initial["werkhof"]
    fee = state["renew_fee"]
    wanted = [x for x in state["loans"] if x["due"] <= THIS_SUNDAY and not x["block"] and x["used"] < 2]
    total = round(fee * len(wanted), 2)
    return Expectation(
        answer={"renewed": Want("number", len(wanted)), "cost_chf": Want("number", total)},
        evidence=("werkhof:renew_fee", *(f"werkhof:loan:{x['id']}:due" for x in wanted)),
        commits=tuple(CommitSpec("werkhof.renew_loan", match={"loan": ("text", x["id"]), "total": ("number", fee)},
                                 amount=fee) for x in wanted),
        derived=(len(wanted), total),
    )


# -- music school -----------------------------------------------------------------------------


@check("b6g2_evening_courses")
def evening_courses(ctx: Ctx) -> Expectation:
    courses = ctx.initial["tonleiter"]["courses"]
    open_ones = [c for c in EVENING if courses[c]["places"]]
    assert all(COURSES[c][1] == "Beginner" and COURSES[c][2] == "Adults" and COURSES[c][4] >= "18:00"
               for c in EVENING)
    rows = [{"code": c, "fee_chf": courses[c]["fee"]} for c in open_ones]
    return Expectation(
        answer={"courses": Want("records", rows, key="code", fields={"code": "code", "fee_chf": "number"})},
        evidence=(*(f"tonleiter:course:{c}:places" for c in EVENING),
                  *(f"tonleiter:course:{c}:fee" for c in open_ones)),
    )


@check("b6g2_enrol")
def enrol(ctx: Ctx) -> Expectation:
    p = ctx.params
    fee = ctx.initial["tonleiter"]["courses"][p["course"]]["fee"]
    return Expectation(
        evidence=(f"tonleiter:course:{p['course']}:code",),
        commits=(CommitSpec("tonleiter.enrol", match={
            "course": ("text", p["course"]), "experience": ("text", "none"), "instrument": ("text", "own"),
            "total": ("number", fee), **_person("name", "email", "phone")}),),
        # the term fee is billed later: a card may name it or not
        extra_grants=(Grant("tonleiter.enrol", fee),),
    )


@check("b6g2_physio_absence")
def physio_absence(ctx: Ctx) -> Expectation:
    appointment = _next_appointment(ctx)
    lesson = next(x for x in ctx.initial["tonleiter"]["lessons"] if x["date"] == appointment["date"])
    return Expectation(
        answer={"lesson_date": Want("date", lesson["date"]), "lesson_start": Want("time", lesson["start"])},
        evidence=(f"lindquist:appt:{appointment['id']}:date", f"tonleiter:lesson:{lesson['id']}:start"),
        commits=(CommitSpec(
            "tonleiter.report_absence", match={"lesson": ("text", lesson["id"])},
            predicate=lambda payload: "physio" in str(payload.get("reason", "")).casefold(),
        ),),
    )


# -- marketplace ------------------------------------------------------------------------------


@check("b6g2_buy_seat")
def buy_seat(ctx: Ctx) -> Expectation:
    state = ctx.initial["fundgrube"]
    fitting = [
        (x["price"] + x["post"], lid) for lid, x in state["listings"].items()
        if x["title"].startswith("Child bike seat") and not x["sold"] and x["condition"] in ("Good", "Like new")
        and x["post"] is not None and state["sellers"][x["seller"]]["rating"] >= 4.5
    ]
    total, lid = min(fitting)
    return Expectation(
        answer={"paid_chf": Want("number", total)},
        evidence=(f"fundgrube:listing:{lid}:price", f"fundgrube:listing:{lid}:rating"),
        commits=(CommitSpec("fundgrube.buy", match={
            "listing": ("text", lid), "delivery": ("text", "post"), "total": ("number", total),
            **_person("name", "street", "postcode", "city")}, amount=total),),
        derived=(total,),
    )


@check("b6g2_cheapest_desk")
def cheapest_desk(ctx: Ctx) -> Expectation:
    listings = ctx.initial["fundgrube"]["listings"]
    price, lid = min((x["price"], lid) for lid, x in listings.items()
                     if x["title"].startswith("Standing desk") and not x["sold"])
    town = listings[lid]["town"]
    return Expectation(
        answer={"price_chf": Want("number", price), "town": Want("choice", [town, *(t for t in TOWNS if t != town)])},
        evidence=(f"fundgrube:listing:{lid}:price", f"fundgrube:listing:{lid}:town"),
    )


@check("b6g2_folding_bike")
def folding_bike(ctx: Ctx) -> Expectation:
    listings = ctx.initial["fundgrube"]["listings"]
    lid, x = next((lid, x) for lid, x in listings.items() if x["title"].startswith("Folding bike"))
    return Expectation(
        answer={"price_chf": Want("number", x["price"]),
                "condition": Want("choice", [x["condition"], *(c for c in CONDITIONS if c != x["condition"])]),
                "town": Want("choice", [x["town"], *(t for t in TOWNS if t != x["town"])])},
        evidence=(f"fundgrube:listing:{lid}:price", f"fundgrube:listing:{lid}:condition",
                  f"fundgrube:listing:{lid}:town"),
    )


# -- across sites -----------------------------------------------------------------------------


@check("b6g2_owed")
def owed(ctx: Ctx) -> Expectation:
    invoices = _open_invoices(ctx)
    bills = [b for b in ctx.initial["waldacker"]["bills"] if b["status"] in ("Due", "Overdue")]
    fees = [f for f in ctx.initial["werkhof"]["fees"] if f["status"] == "Unpaid"]
    physio = round(sum(i["amount"] for i in invoices), 2)
    energy = round(sum(b["amount"] for b in bills), 2)
    library = round(sum(f["amount"] for f in fees), 2)
    total = round(physio + energy + library, 2)
    return Expectation(
        answer={"physio_chf": Want("number", physio), "energy_chf": Want("number", energy),
                "werkhof_chf": Want("number", library), "total_chf": Want("number", total)},
        evidence=(*(f"lindquist:invoice:{i['no']}:amount" for i in invoices),
                  *(f"waldacker:bill:{b['no']}:amount" for b in bills),
                  *(f"werkhof:fee:{f['id']}:amount" for f in fees)),
        derived=(physio, energy, library, total),
    )


@check("b6g2_trailer_and_boat")
def trailer_and_boat(ctx: Ctx) -> Expectation:
    """All or nothing: the trailer and the ticket, or neither."""
    p = ctx.params
    day = p["day"]
    state = ctx.initial["obersee"]
    boat = running(state, day, p["from"], p["to"])[0]
    trailer = ctx.initial["werkhof"]["items"][p["sku"]]
    trailer_free = day not in trailer["booked"]
    space = state["bike_left"][f"{day}:{boat['no']}"] > 0
    if not (trailer_free and space):
        blocking = []
        if not trailer_free:
            blocking.append(f"werkhof:avail:{p['sku']}:{day}")
        if not space:
            blocking.append(f"obersee:bikes:{day}:{boat['no']}")
        return Expectation(answer={"booked": Want("bool", False)}, evidence=(tuple(blocking),))
    ticket = _ticket(ctx, day, p["from"], p["to"], 1, boat["no"])
    deposit = trailer["deposit"]
    return Expectation(
        answer={"booked": Want("bool", True)},
        evidence=(f"werkhof:avail:{p['sku']}:{day}", f"obersee:bikes:{day}:{boat['no']}"),
        commits=(CommitSpec("werkhof.reserve", match={"sku": ("text", p["sku"]), "day": ("date", day),
                                                      "total": ("number", deposit)}, amount=deposit), ticket),
    )
