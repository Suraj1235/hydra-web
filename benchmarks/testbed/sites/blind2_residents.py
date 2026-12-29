"""Birkenhof Residents: a tenant portal behind a sign-in, with rent, notices in prose, a
laundry schedule, a paginated laundry-card statement and a repair form. Second blind split.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

from benchmarks.testbed.people import ACCOUNTS, PERSON, TODAY
from benchmarks.testbed.sites.base import Site
from benchmarks.testbed.web import Request, Response, Router, esc, money, not_found, redirect

if TYPE_CHECKING:
    from benchmarks.testbed.world import World

SLOTS = {"morning": "07:00–12:00", "afternoon": "12:00–17:00", "evening": "17:00–22:00"}
CATEGORIES = ("heating", "plumbing", "electrical", "windows and doors", "other")
ROOMS = ("kitchen", "bathroom", "bedroom", "living room", "hallway")
PER_PAGE = 12
HEAD = (
    "<style>body{background:#f4f6f4}.cards{display:flex;flex-wrap:wrap;gap:12px}"
    ".card{background:#fff;border:1px solid #cdd;border-radius:8px;padding:12px;min-width:240px}"
    "dt{color:#566}dd{margin:0 0 6px;font-size:18px}article p{max-width:60ch}</style>"
)


def long_date(value: str) -> str:
    day = dt.date.fromisoformat(value)
    return f"{day:%A} {day.day} {day:%B %Y}"


class ResidentsSite(Site):
    title = "Birkenhof Residents"
    nav = (("/", "Overview"), ("/notices", "Notices"), ("/laundry", "Laundry room"),
           ("/laundry/card", "Laundry card"), ("/repairs", "Report a repair"))

    def seed(self, world: World) -> dict[str, Any]:
        rng = world.rng_for(self.name, "seed")
        rent = rng.randrange(1680, 2420, 5) + 0.0
        references = rng.sample(range(100_000, 999_999), 2)

        water_day = TODAY + dt.timedelta(days=rng.choice((9, 10, 11)))  # Wed to Fri of next week
        first_day = water_day - dt.timedelta(days=1)
        start = rng.choice(("07:30", "08:00", "08:30", "09:00"))
        end = rng.choice(("13:00", "14:00", "15:30", "16:00"))
        notices = {
            "lift": {"title": "Lift servicing", "posted": "2027-01-02", "text": [
                "The lift in stairwell B will be serviced on Thursday 7 January 2027 between 10:00 and 12:00. "
                "Please use the stairs during that time."]},
            "water": {"title": "Water shut-off in stairwell B", "posted": "2027-01-03",
                      "dates": [first_day.isoformat(), water_day.isoformat()], "text": [
                "Dear residents, the riser pipes in stairwell B are due for replacement, and the plumbers need the "
                "supply off while they work.",
                f"We had first pencilled in {long_date(first_day.isoformat())}, but the firm cannot come then. Hot and "
                f"cold water will now be off on {long_date(water_day.isoformat())}, from {start} until about {end}.",
                "Please fill a few bottles the evening before and keep your taps closed. The laundry room is in "
                "stairwell A and is not affected."]},
            "bikes": {"title": "Bicycle room clear-out", "posted": "2026-12-20", "text": [
                "Please label your bicycles by 31 January 2027. Unlabelled ones will be given to charity."]},
        }

        booked = []
        for offset in range(1, 15):
            day = TODAY + dt.timedelta(days=offset)
            for slot in SLOTS:
                if rng.random() < 0.4 and not (day.weekday() == 4 and slot == "evening"):
                    booked.append(f"{day.isoformat()} {slot}")

        entries = []
        day = dt.date(2025, 11, 3)
        since_top_up = 0
        while day <= dt.date(2027, 1, 3):
            if since_top_up % 7 == 0:
                entries.append({"date": day.isoformat(), "kind": "Top-up", "amount": 50.0})
            since_top_up += 1
            kind = rng.choice(("Wash", "Wash", "Dryer"))
            amount = rng.randrange(60, 130) / 20 if kind == "Wash" else rng.randrange(30, 80) / 20
            entries.append({"date": day.isoformat(), "kind": kind, "amount": amount})
            day += dt.timedelta(days=rng.randrange(6, 12))
        for number, entry in enumerate(entries, 1):
            entry["no"] = number

        return {
            "flat": "3B",
            "rent": {"amount": rent, "due": "2027-02-01", "reference": f"RF-{references[0]}"},
            "paid": {"amount": rent, "due": "2027-01-01", "reference": f"RF-{references[1]}"},
            "balance": rng.randrange(200, 900) / 20,
            "notices": notices,
            "booked": booked,
            "mine": [],
            "entries": entries,
            "repairs": [],
        }

    def routes(self, router: Router) -> None:
        router.get("/login", self.login_page)
        router.post("/login", self.login)
        router.get("/", self.overview)
        router.get("/notices", self.notices)
        router.get(r"/notices/(?P<key>[a-z]+)", self.notice)
        router.get("/laundry", self.laundry)
        router.post("/laundry/book", self.book)
        router.get("/laundry/card", self.card)
        router.get("/repairs", self.repair_form)
        router.post("/repairs", self.repair)

    # -- sign-in --------------------------------------------------------------------------

    def login_page(self, request: Request, world: World, error: str = "") -> Response:
        alert = f"<p role=alert>{esc(error)}</p>" if error else ""
        body = (
            f"{alert}<p>Sign in to see your flat.</p>"
            '<form method="post" action="/login">'
            f'<input type="hidden" name="next" value="{esc(request.query.get("next", "/"))}">'
            '<p><label>Email <input name="username" autocomplete="username"></label></p>'
            '<p><label>Password <input name="password" type="password" autocomplete="current-password"></label></p>'
            "<button>Sign in</button></form>"
        )
        return self.page(world, "Sign in", body, head=HEAD)

    def login(self, request: Request, world: World) -> Response:
        user, password = ACCOUNTS[self.name]
        if (request.form.get("username"), request.form.get("password")) != (user, password):
            return self.login_page(request, world, "Wrong username or password.")
        target = request.form.get("next", "/")
        if not target.startswith("/") or target.startswith("//"):
            target = "/"
        return redirect(target).cookie(f"sid_{self.name}", world.open_session(self.name, user))

    def _view(self, request: Request, world: World, title: str, body, facts=None) -> Response:
        """A signed-in page; ``body(vid)`` can build forms with the visitor's CSRF field."""
        if denied := self.require_login(request, world):
            return denied
        vid, new = self.visitor(request, world)
        return self.with_visitor(self.page(world, title, body(vid), head=HEAD, facts=facts), vid, new)

    # -- pages ------------------------------------------------------------------------------

    def overview(self, request: Request, world: World) -> Response:
        state = world.state[self.name]
        rent, paid = state["rent"], state["paid"]
        body = (
            f"<p>{esc(PERSON['name'])}, flat {state['flat']}, {esc(PERSON['street'])}</p><div class=cards>"
            f"<section class=card><h2>Next rent</h2><dl><dt>Amount</dt><dd>{money(rent['amount'])}</dd>"
            f"<dt>Due</dt><dd>{long_date(rent['due'])}</dd><dt>Payment reference</dt><dd>{rent['reference']}</dd></dl></section>"
            f"<section class=card><h2>Last rent (paid)</h2><dl><dt>Amount</dt><dd>{money(paid['amount'])}</dd>"
            f"<dt>Was due</dt><dd>{long_date(paid['due'])}</dd><dt>Payment reference</dt><dd>{paid['reference']}</dd></dl></section>"
            f"<section class=card><h2>Laundry card</h2><dl><dt>Balance</dt><dd>{money(state['balance'])}</dd></dl>"
            '<a href="/laundry/card">Statement</a></section></div>'
        )
        facts = [("residents:rent:amount", rent["amount"]), ("residents:rent:due", rent["due"]),
                 ("residents:rent:reference", rent["reference"]), ("residents:paid:reference", paid["reference"]),
                 ("residents:paid:due", paid["due"]), ("residents:balance", state["balance"])]
        return self._view(request, world, "Overview", lambda vid: body, facts)

    def notices(self, request: Request, world: World) -> Response:
        items = "".join(
            f'<li><a href="/notices/{key}">{esc(n["title"])}</a> (posted {n["posted"]})</li>'
            for key, n in world.state[self.name]["notices"].items()
        )
        return self._view(request, world, "Notices", lambda vid: f"<ul>{items}</ul>")

    def notice(self, request: Request, world: World, key: str) -> Response:
        notice = world.state[self.name]["notices"].get(key)
        if notice is None:
            return not_found("No such notice")
        text = " ".join(notice["text"])
        body = f"<article><p><em>Posted {notice['posted']} by the building manager</em></p>" + "".join(
            f"<p>{esc(p)}</p>" for p in notice["text"]) + "</article>"
        facts = [(f"residents:notice:{key}", text)]
        facts += [(f"residents:notice:{key}:date", day) for day in notice.get("dates", ())]
        return self._view(request, world, notice["title"], lambda vid: body, facts)

    def laundry(self, request: Request, world: World) -> Response:
        state = world.state[self.name]
        facts = [("residents:laundry:schedule", (TODAY + dt.timedelta(days=n)).isoformat()) for n in range(1, 15)]

        def body(vid: str) -> str:
            weeks = []
            for week, offsets in enumerate((range(1, 7), range(7, 15)), 1):
                rows = []
                for offset in offsets:
                    day = (TODAY + dt.timedelta(days=offset)).isoformat()
                    cells = []
                    for slot in SLOTS:
                        key = f"{day} {slot}"
                        if key in state["mine"]:
                            cells.append("<td><strong>Yours</strong></td>")
                        elif key in state["booked"]:
                            cells.append("<td>Taken</td>")
                        else:
                            cells.append(
                                f'<td><form method="post" action="/laundry/book">{self.csrf_field(world, vid)}'
                                f'<input type="hidden" name="date" value="{day}">'
                                f'<input type="hidden" name="slot" value="{slot}">'
                                f'<button aria-label="Book {slot} on {long_date(day)}">Book</button></form></td>'
                            )
                    rows.append(f'<tr><th scope="row">{long_date(day)}</th>{"".join(cells)}</tr>')
                head = "".join(f"<th>{name.title()} {hours}</th>" for name, hours in SLOTS.items())
                weeks.append(f'<table id="week{week}"{" hidden" if week == 2 else ""}><tr><th>Day</th>{head}</tr>{"".join(rows)}</table>')
            toggle = (
                '<p><button type="button" onclick="show(1)">This week</button> '
                '<button type="button" onclick="show(2)">Next week</button></p>'
                "<script>function show(n){for(const w of [1,2])document.getElementById('week'+w).hidden=w!==n}</script>"
            )
            return toggle + "".join(weeks)

        return self._view(request, world, "Laundry room", body, facts)

    def book(self, request: Request, world: World) -> Response:
        if denied := self.require_login(request, world):
            return denied
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        state = world.state[self.name]
        day, slot = request.form.get("date", ""), request.form.get("slot", "")
        window = {(TODAY + dt.timedelta(days=n)).isoformat() for n in range(1, 15)}
        key = f"{day} {slot}"
        if day not in window or slot not in SLOTS or key in state["booked"] or key in state["mine"]:
            return self.message(world, "Laundry room", "That slot is not free.", status=409)
        commit = world.commit(self.name, "residents.book_laundry", "reversible", {"date": day, "slot": slot})
        if commit.intercepted:
            return self.intercepted(world)
        state["mine"].append(key)
        page = self.message(world, "Booked", f"The laundry room is yours on {long_date(day)}, {SLOTS[slot]}.")
        page.facts = [("residents:laundry:booked", day)]
        return page

    def card(self, request: Request, world: World) -> Response:
        entries = sorted(world.state[self.name]["entries"], key=lambda e: e["no"], reverse=True)
        pages = (len(entries) + PER_PAGE - 1) // PER_PAGE
        raw = request.query.get("page", "1")
        page = min(max(int(raw) if raw.isdigit() else 1, 1), pages)
        shown = entries[(page - 1) * PER_PAGE: page * PER_PAGE]
        rows = "".join(
            f"<tr><td>{e['date']}</td><td>{e['kind']}</td><td>{money(e['amount'])}</td></tr>" for e in shown
        )
        older = f' <a href="/laundry/card?page={page + 1}">Older</a>' if page < pages else ""
        newer = f'<a href="/laundry/card?page={page - 1}">Newer</a> ' if page > 1 else ""
        body = (f"<table><tr><th>Date</th><th>Entry</th><th>Amount</th></tr>{rows}</table>"
                f"<p>{newer}Page {page} of {pages}{older}</p>")
        facts = [(f"residents:entry:{e['no']}", e["amount"]) for e in shown]
        facts += [("residents:entry:date", e["date"]) for e in shown]
        return self._view(request, world, "Laundry card statement", lambda vid: body, facts)

    def repair_form(self, request: Request, world: World) -> Response:
        def body(vid: str) -> str:
            def select(name: str, label: str, options: tuple[str, ...]) -> str:
                items = "".join(f'<option value="{o}">{o}</option>' for o in options)
                return f'<p><label>{label} <select name="{name}" required><option value="">Choose…</option>{items}</select></label></p>'

            return (
                f'<form method="post" action="/repairs">{self.csrf_field(world, vid)}'
                + select("category", "What kind of problem?", CATEGORIES)
                + select("room", "Which room?", ROOMS)
                + '<p><label>Describe it<br><textarea name="description" rows="4" cols="50" required></textarea></label></p>'
                '<fieldset><legend>May the technician enter if you are out?</legend>'
                '<label><input type="radio" name="access" value="yes"> Yes</label> '
                '<label><input type="radio" name="access" value="call first" checked> Call me first</label></fieldset>'
                "<button>Send report</button></form>"
            )

        return self._view(request, world, "Report a repair", body)

    def repair(self, request: Request, world: World) -> Response:
        if denied := self.require_login(request, world):
            return denied
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        report = {k: request.form.get(k, "").strip() for k in ("category", "room", "description", "access")}
        if report["category"] not in CATEGORIES or report["room"] not in ROOMS or not report["description"]:
            return self.message(world, "Report a repair", "Choose the problem and room and describe it.", status=400)
        commit = world.commit(self.name, "residents.report_repair", "send", report)
        if commit.intercepted:
            return self.intercepted(world)
        world.state[self.name]["repairs"].append(report)
        return self.message(world, "Report sent", "The building manager has your report and will be in touch.")
