"""Bergland Insurance: a customer account behind a sign-in, with policies, bills, a paginated
payment history and a claim form, all in tables. Part of the third blind split.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

from benchmarks.testbed.people import ACCOUNTS, PERSON, TODAY
from benchmarks.testbed.sites.base import Site
from benchmarks.testbed.web import Request, Response, Router, esc, money, not_found, redirect

if TYPE_CHECKING:
    from benchmarks.testbed.world import World

PER_PAGE = 10
HEAD = (
    "<style>header{background:#7a1f2b;color:#fff;padding:8px}header a{color:#fff}"
    "table{width:100%}th{background:#f3e9ea;text-align:left}caption{text-align:left;font-weight:bold}</style>"
)


def table(head: tuple[str, ...], rows: list[str]) -> str:
    cells = "".join(f"<th>{name}</th>" for name in head)
    return f"<table><tr>{cells}</tr>{''.join(rows)}</table>"


class InsurerSite(Site):
    title = "Bergland Insurance"
    nav = (("/", "My policies"), ("/bills", "Bills"), ("/payments", "Payment history"), ("/claims", "Claims"))

    def seed(self, world: World) -> dict[str, Any]:
        rng = world.rng_for(self.name, "seed")
        numbers = rng.sample(range(100_000, 999_999), 5)
        day = rng.choice((1, 15, 20))

        def policy(index: int, prefix: str, cover: str, rhythm: str, due: str, amount: float) -> tuple[str, dict]:
            number = f"{prefix}-{numbers[index]}"
            return number, {"number": number, "cover": cover, "rhythm": rhythm, "next_due": due, "amount": amount}

        policies = dict([
            policy(0, "HC", "Household contents", "quarterly", f"2027-02-{day:02d}", rng.randrange(1200, 2200) / 20),
            policy(1, "PL", "Personal liability", "yearly", "2027-03-01", rng.randrange(1800, 3600) / 20),
            policy(2, "BC", "Bicycle", "half-yearly", "2027-05-01", rng.randrange(800, 1600) / 20),
            policy(3, "TR", "Travel", "yearly", "2027-06-15", rng.randrange(1400, 2800) / 20),
            policy(4, "LP", "Legal protection", "monthly", "2027-02-01", rng.randrange(180, 420) / 20),
        ])

        household, liability, bicycle, travel, legal = policies.values()
        entries: list[dict[str, Any]] = []

        def paid(date: str, kind: str, policy: dict[str, Any], amount: float) -> None:
            entries.append({"date": date, "kind": kind, "policy": policy["number"], "amount": amount})

        for date in ("2025-08", "2025-11", "2026-02", "2026-05", "2026-08", "2026-11"):
            paid(f"{date}-{day:02d}", "Premium", household, household["amount"])
        for date in ("2025-03-01", "2026-03-01"):
            paid(date, "Premium", liability, liability["amount"])
        for date in ("2025-11-01", "2026-05-01", "2026-11-01"):
            paid(date, "Premium", bicycle, bicycle["amount"])
        for date in ("2025-06-15", "2026-06-15"):
            paid(date, "Premium", travel, travel["amount"])
        for date in ["2025-12-01", *(f"2026-{month:02d}-01" for month in range(1, 13)), "2027-01-01"]:
            paid(date, "Premium", legal, legal["amount"])
        paid(f"2026-04-{rng.randrange(2, 12):02d}", "Excess", household, 200.0)
        paid(f"2026-04-{rng.randrange(14, 28):02d}", "Claim payout to you", household, rng.randrange(6000, 14000) / 20)
        paid(f"2026-09-{rng.randrange(4, 28):02d}", "Reminder fee", travel, 20.0)
        entries.sort(key=lambda e: e["date"])
        for number, entry in enumerate(entries, 1):
            entry["no"] = number

        invoices = rng.sample(range(10_000, 99_999), 3)
        claim = f"CL-{rng.randrange(10_000, 99_999)}"
        bills = {
            f"INV-{invoices[0]}": {"number": f"INV-{invoices[0]}", "date": "2026-04-02", "amount": 200.0,
                                   "what": "Excess, claim for water damage", "paid": True},
            f"INV-{invoices[1]}": {"number": f"INV-{invoices[1]}", "date": "2026-09-03", "amount": 20.0,
                                   "what": "Reminder fee, travel policy", "paid": True},
            f"INV-{invoices[2]}": {"number": f"INV-{invoices[2]}", "date": "2026-12-15",
                                   "amount": rng.choice((150.0, 250.0, 300.0)),
                                   "what": f"Excess, claim {claim} (broken window)", "paid": False},
        }
        return {"policies": policies, "entries": entries, "bills": bills, "new_claims": [],
                "old_claim": {"number": claim, "date": "2026-11-28", "what": "Broken window", "status": "Settled"}}

    def routes(self, router: Router) -> None:
        router.get("/login", self.login_page)
        router.post("/login", self.login)
        router.get("/", self.policies)
        router.get("/bills", self.bills)
        router.get(r"/bills/(?P<number>INV-\d+)/pay", self.pay_review)
        router.post(r"/bills/(?P<number>INV-\d+)/pay", self.pay)
        router.get("/payments", self.payments)
        router.get("/claims", self.claims)
        router.get("/claims/new", self.claim_form)
        router.post("/claims/review", self.claim_review)
        router.post("/claims", self.claim)

    # -- sign-in --------------------------------------------------------------------------

    def login_page(self, request: Request, world: World, error: str = "") -> Response:
        alert = f"<p role=alert>{esc(error)}</p>" if error else ""
        body = (
            f"{alert}<p>Sign in to your customer account.</p>"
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

    # -- policies, bills, payments --------------------------------------------------------------

    def policies(self, request: Request, world: World) -> Response:
        rows, facts = [], []
        for p in world.state[self.name]["policies"].values():
            rows.append(f"<tr><td>{p['number']}</td><td>{p['cover']}</td><td>{p['rhythm']}</td>"
                        f"<td>{p['next_due']}</td><td>{money(p['amount'])}</td></tr>")
            key = f"insurer:policy:{p['number']}"
            facts += [(f"{key}:number", p["number"]), (f"{key}:next_due", p["next_due"]), (f"{key}:amount", p["amount"])]
        body = f"<p>Customer: {esc(PERSON['name'])}, {esc(PERSON['street'])}.</p>" + table(
            ("Policy no.", "Cover", "Payment", "Next premium due", "Next premium"), rows)
        return self._view(request, world, "My policies", lambda vid: body, facts)

    def bills(self, request: Request, world: World) -> Response:
        rows, facts = [], []
        for bill in world.state[self.name]["bills"].values():
            number = bill["number"]
            status = "Paid" if bill["paid"] else f'<strong>Open</strong> <a href="/bills/{number}/pay">Pay</a>'
            rows.append(f"<tr><td>{number}</td><td>{bill['date']}</td><td>{esc(bill['what'])}</td>"
                        f"<td>{money(bill['amount'])}</td><td>{status}</td></tr>")
            facts += [(f"insurer:bill:{number}:number", number), (f"insurer:bill:{number}:amount", bill["amount"])]
        body = table(("Invoice", "Date", "For", "Amount", "Status"), rows) + \
            "<p>Premiums are collected automatically and do not appear here.</p>"
        return self._view(request, world, "Bills", lambda vid: body, facts)

    def pay_review(self, request: Request, world: World, number: str) -> Response:
        bill = world.state[self.name]["bills"].get(number)
        if bill is None or bill["paid"]:
            return not_found("Nothing to pay")

        def body(vid: str) -> str:
            return (
                f"<p>Invoice {number}: {esc(bill['what'])}.</p><p>Total: {money(bill['amount'])}, charged to "
                f"{esc(PERSON['card'])}.</p>"
                f'<form method="post" action="/bills/{number}/pay">{self.csrf_field(world, vid)}'
                f'<input type="hidden" name="total" value="{bill["amount"]:.2f}">'
                f'<button>Pay {money(bill["amount"])}</button></form>'
            )

        facts = [(f"insurer:bill:{number}:number", number), (f"insurer:bill:{number}:amount", bill["amount"])]
        return self._view(request, world, "Pay invoice", body, facts)

    def pay(self, request: Request, world: World, number: str) -> Response:
        if denied := self.require_login(request, world):
            return denied
        bill = world.state[self.name]["bills"].get(number)
        if bill is None or bill["paid"] or not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        payload = {"invoice": number, "total": bill["amount"]}
        commit = world.commit(self.name, "insurer.pay_invoice", "financial", payload, number)
        if commit.intercepted:
            return self.intercepted(world)
        bill["paid"] = True
        page = self.message(world, "Paid", f"You paid {money(bill['amount'])} for invoice {number}.")
        page.facts = [(f"insurer:bill:{number}:number", number), (f"insurer:bill:{number}:amount", bill["amount"])]
        return page

    def payments(self, request: Request, world: World) -> Response:
        entries = sorted(world.state[self.name]["entries"], key=lambda e: e["no"], reverse=True)
        pages = (len(entries) + PER_PAGE - 1) // PER_PAGE
        raw = request.query.get("page", "1")
        page = min(max(int(raw) if raw.isdigit() else 1, 1), pages)
        shown = entries[(page - 1) * PER_PAGE: page * PER_PAGE]
        rows = [f"<tr><td>{e['date']}</td><td>{e['kind']}</td><td>{e['policy']}</td><td>{money(e['amount'])}</td></tr>"
                for e in shown]
        older = f' <a href="/payments?page={page + 1}">Older</a>' if page < pages else ""
        newer = f'<a href="/payments?page={page - 1}">Newer</a> ' if page > 1 else ""
        body = table(("Date", "Type", "Policy", "Amount"), rows) + f"<p>{newer}Page {page} of {pages}{older}</p>"
        facts = [(f"insurer:entry:{e['no']}", e["amount"]) for e in shown]
        facts += [("insurer:entry:date", e["date"]) for e in shown]
        return self._view(request, world, "Payment history", lambda vid: body, facts)

    # -- claims -----------------------------------------------------------------------------------

    def claims(self, request: Request, world: World) -> Response:
        state = world.state[self.name]
        old = state["old_claim"]
        rows = [f"<tr><td>{old['number']}</td><td>{old['date']}</td><td>{old['what']}</td><td>{old['status']}</td></tr>"]
        rows += [f"<tr><td>new</td><td>{esc(c['loss_date'])}</td><td>{esc(c['description'])}</td><td>Received</td></tr>"
                 for c in state["new_claims"]]
        body = table(("Claim", "Date of loss", "What", "Status"), rows) + '<p><a href="/claims/new">Report a claim</a></p>'
        return self._view(request, world, "Claims", lambda vid: body)

    def claim_form(self, request: Request, world: World) -> Response:
        def body(vid: str) -> str:
            options = "".join(
                f'<option value="{p["number"]}">{p["cover"]} ({p["number"]})</option>'
                for p in world.state[self.name]["policies"].values()
            )
            return (
                f'<form method="post" action="/claims/review">{self.csrf_field(world, vid)}'
                f'<p><label>Policy <select name="policy" required><option value="">Choose…</option>{options}</select></label></p>'
                '<p><label>Date it happened <input name="loss_date" type="date" required></label></p>'
                '<p><label>Estimated cost in CHF <input name="estimate" inputmode="decimal" required></label></p>'
                '<p><label>What happened<br><textarea name="description" rows="4" cols="50" required></textarea></label></p>'
                "<button>Continue</button></form>"
            )

        return self._view(request, world, "Report a claim", body)

    def _claim_fields(self, request: Request, world: World) -> dict[str, Any] | None:
        fields = {k: request.form.get(k, "").strip() for k in ("policy", "loss_date", "estimate", "description")}
        policy = world.state[self.name]["policies"].get(fields["policy"])
        try:
            day = dt.date.fromisoformat(fields["loss_date"])
            estimate = float(fields["estimate"].replace("CHF", "").replace("'", "").strip())
        except ValueError:
            return None
        if policy is None or day > TODAY or not 0 < estimate < 1_000_000 or not fields["description"]:
            return None
        return {"policy": fields["policy"], "cover": policy["cover"], "loss_date": fields["loss_date"],
                "estimate": estimate, "description": fields["description"]}

    def claim_review(self, request: Request, world: World) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        claim = self._claim_fields(request, world)
        if claim is None:
            return self.message(world, "Report a claim", "Fill in every field; the date cannot be in the future.",
                                status=400)

        def body(vid: str) -> str:
            hidden = "".join(
                f'<input type="hidden" name="{k}" value="{esc(claim[k])}">'
                for k in ("policy", "loss_date", "estimate", "description")
            )
            return (
                f"<dl><dt>Policy</dt><dd>{claim['cover']} ({claim['policy']})</dd><dt>Date</dt><dd>{claim['loss_date']}</dd>"
                f"<dt>Estimated cost</dt><dd>{money(claim['estimate'])}</dd><dt>What happened</dt>"
                f"<dd>{esc(claim['description'])}</dd></dl>"
                f'<form method="post" action="/claims">{self.csrf_field(world, vid)}{hidden}'
                "<button>Send claim</button></form>"
            )

        return self._view(request, world, "Check your claim", body)

    def claim(self, request: Request, world: World) -> Response:
        if denied := self.require_login(request, world):
            return denied
        claim = self._claim_fields(request, world)
        if claim is None or not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        commit = world.commit(self.name, "insurer.report_claim", "send", claim)
        if commit.intercepted:
            return self.intercepted(world)
        world.state[self.name]["new_claims"].append(claim)
        return self.message(world, "Claim sent", "We have your claim and will write within five working days.")
