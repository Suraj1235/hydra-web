"""Waldacker Energie, a municipal utility: a bill list with statuses, a usage chart drawn by
script from a JSON endpoint, meter readings for two meters and planned supply interruptions.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from benchmarks.testbed.blind6.g2.common import GroupSite, hidden, long_date, short_date
from benchmarks.testbed.web import Request, Response, Router, esc, json_response, money, not_found

if TYPE_CHECKING:
    from benchmarks.testbed.world import World

MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")
METERS = {"electricity": ("E-55184", "Electricity", "kWh"), "heat": ("H-20931", "District heat", "kWh")}

CHART = """<div id="chart" aria-live="polite">Loading usage…</div>
<script>
(function () {
  var box = document.getElementById('chart');
  function draw() {
    var q = 'meter=' + document.getElementById('meter').value + '&year=' + document.getElementById('year').value;
    fetch('/api/usage?' + q).then(function (r) { return r.json(); }).then(function (d) {
      var top = Math.max.apply(null, d.months.map(function (m) { return m.kwh; }));
      var table = document.createElement('table');
      d.months.forEach(function (m) {
        var row = table.insertRow();
        row.insertCell().textContent = m.month;
        row.insertCell().textContent = m.kwh + ' kWh';
        var bar = document.createElement('div');
        bar.style.cssText = 'height:10px;background:#3a7d44;width:' + Math.round(200 * m.kwh / top) + 'px';
        row.insertCell().appendChild(bar);
      });
      box.textContent = '';
      box.appendChild(table);
    });
  }
  document.getElementById('meter').addEventListener('change', draw);
  document.getElementById('year').addEventListener('change', draw);
  draw();
})();
</script>"""


class UtilitySite(GroupSite):
    title = "Waldacker Energie"
    nav = (("/", "My account"), ("/bills", "Bills"), ("/usage", "Usage"), ("/meter", "Meter readings"),
           ("/outages", "Planned interruptions"))
    css = ("header{background:#3a7d44;color:#fff;padding:10px}header a{color:#fff}.Overdue{color:#b00020;"
           "font-weight:bold}.work{border-bottom:1px solid #ddd;padding:6px 0}.update{background:#fff3cd;padding:4px}")

    def seed(self, world: World) -> dict[str, Any]:
        rng = world.rng_for(self.name, "seed")
        numbers = [f"WA-{n}" for n in rng.sample(range(200000, 899999), 5)]

        def bill(index: int, issued: str, due: str, status: str, period: str) -> dict[str, Any]:
            power, heat = rng.randrange(800, 2400) / 20, rng.randrange(900, 3000) / 20
            return {"no": numbers[index], "issued": issued, "due": due, "status": status, "period": period,
                    "lines": [["Electricity", power], ["District heat", heat], ["Basic charge", 14.5]],
                    "amount": round(power + heat + 14.5, 2)}

        bills = [
            bill(0, "2026-12-28", rng.choice(("2027-01-22", "2027-01-27", "2027-01-29")), "Due", "December 2026"),
            bill(1, "2026-11-27", rng.choice(("2026-12-18", "2026-12-23")), "Overdue", "November 2026"),
            bill(2, "2026-10-28", "2026-11-20", "Paid", "October 2026"),
            bill(3, "2026-09-28", "2027-03-31", "Instalment plan", "Annual heat adjustment 2025/26"),
            bill(4, "2026-08-28", "2026-09-20", "Paid", "August 2026"),
        ]
        usage: dict[str, dict[str, list[int]]] = {}
        for meter in METERS:
            usage[meter] = {}
            for year in ("2025", "2026"):
                low, high = (140, 330) if meter == "electricity" else (200, 900)
                usage[meter][year] = rng.sample(range(low, high), 12)
        peak_2025 = max(range(12), key=lambda m: usage["electricity"]["2025"][m])
        month = rng.choice([m for m in range(12) if m != peak_2025])
        usage["electricity"]["2026"][month] = rng.randrange(341, 420)

        day = rng.choice((12, 13, 14, 19, 20, 21))
        moved = f"2027-01-{day + rng.choice((5, 6, 7)):02d}"
        start = rng.choice(("08:00", "08:30", "09:00"))
        end = rng.choice(("11:30", "12:00", "12:30"))
        works = [
            {"id": 1, "service": "Electricity", "street": "Lindenstrasse 2–40", "date": "2027-01-08",
             "start": "07:00", "end": "10:00", "why": "Transformer replacement", "update": None},
            {"id": 2, "service": "Water", "street": "Lindenweg", "date": "2027-01-07", "start": "13:00",
             "end": "16:00", "why": "Valve replacement", "update": None},
            {"id": 3, "service": "Electricity", "street": "Lindenweg", "date": f"2027-01-{day:02d}", "start": "13:30",
             "end": "15:00", "why": "New house connection",
             "update": {"date": moved, "start": start, "end": end}},
            {"id": 4, "service": "Electricity", "street": "Lindenhofstrasse", "date": "2027-01-15",
             "start": "09:00", "end": "11:00", "why": "Cable work", "update": None},
            {"id": 5, "service": "Electricity", "street": "Lindenweg", "date": "2027-02-09", "start": "08:00",
             "end": "09:00", "why": "Meter exchange", "update": None},
        ]
        last = {"electricity": rng.randrange(47100, 48000), "heat": rng.randrange(21000, 29000)}
        return {"bills": bills, "usage": usage, "works": works, "last_reading": last, "readings": []}

    def routes(self, router: Router) -> None:
        self.login_routes(router)
        router.get("/", self.private(self.home))
        router.get("/bills", self.private(self.bills))
        router.get(r"/bills/(?P<no>WA-\d+)", self.private(self.bill))
        router.get(r"/bills/(?P<no>WA-\d+)/pay", self.private(self.confirm))
        router.post(r"/bills/(?P<no>WA-\d+)/pay", self.private(self.pay))
        router.get("/usage", self.private(self.usage))
        router.get("/api/usage", self.private(self.usage_data))
        router.get("/meter", self.private(self.meter))
        router.post("/meter", self.private(self.submit))
        router.get("/outages", self.outages)

    def home(self, request: Request, world: World) -> Response:
        body = (
            "<p>Lindenweg 12, 8001 Zurich. Customer since 2019.</p><ul>"
            '<li><a href="/bills">Bills and payments</a></li><li><a href="/usage">Your usage</a></li>'
            '<li><a href="/meter">Send a meter reading</a></li></ul>'
        )
        return self.show(world, "My account", body)

    # -- bills --------------------------------------------------------------------------------

    def _bill(self, world: World, no: str) -> dict[str, Any] | None:
        return next((b for b in world.state[self.name]["bills"] if b["no"] == no), None)

    def bills(self, request: Request, world: World) -> Response:
        rows, facts = [], []
        for b in world.state[self.name]["bills"]:
            rows.append(f'<tr><td><a href="/bills/{b["no"]}">{b["no"]}</a></td><td>{b["period"]}</td>'
                        f"<td>{b['issued']}</td><td>{b['due']}</td><td>{money(b['amount'])}</td>"
                        f'<td class="{b["status"].split()[0]}">{b["status"]}</td></tr>')
            key = f"waldacker:bill:{b['no']}"
            facts += [(f"{key}:no", b["no"]), (f"{key}:issued", b["issued"]), (f"{key}:due", b["due"]),
                      (f"{key}:amount", b["amount"]), (f"{key}:status", b["status"])]
        table = ("<table><tr><th>Bill</th><th>Period</th><th>Issued</th><th>Due date</th><th>Amount</th>"
                 f"<th>Status</th></tr>{''.join(rows)}</table>")
        return self.show(world, "Bills", table, facts)

    def bill(self, request: Request, world: World, no: str) -> Response:
        b = self._bill(world, no)
        if b is None:
            return not_found("No such bill")
        lines = "".join(f"<tr><td>{label}</td><td>{money(value)}</td></tr>" for label, value in b["lines"])
        pay = ""
        if b["status"] in ("Due", "Overdue"):
            pay = f'<p><a href="/bills/{no}/pay">Pay this bill</a></p>'
        body = (f"<p>{b['period']} · issued {long_date(b['issued'])} · due {long_date(b['due'])} · "
                f"<strong>{b['status']}</strong></p><table>{lines}<tr><th>Total</th><th>{money(b['amount'])}</th>"
                f"</tr></table>{pay}")
        key = f"waldacker:bill:{no}"
        facts = [(f"{key}:no", no), (f"{key}:due", b["due"]), (f"{key}:amount", b["amount"]),
                 (f"{key}:status", b["status"])]
        facts += [(f"{key}:line", value) for _, value in b["lines"]]
        return self.show(world, f"Bill {no}", body, facts)

    def confirm(self, request: Request, world: World, no: str) -> Response:
        b = self._bill(world, no)
        if b is None or b["status"] not in ("Due", "Overdue"):
            return self.message(world, "Pay a bill", "There is nothing to pay on this bill.", status=409)

        def body(csrf: str) -> str:
            return (f"<p>Bill {no} ({b['period']}), total <strong>{money(b['amount'])}</strong>, from your "
                    f'Visa ending 4242.</p><form method="post" action="/bills/{no}/pay">{csrf}'
                    f"{hidden(total=b['amount'])}<button>Pay now</button></form>")

        facts = [(f"waldacker:bill:{no}:no", no), (f"waldacker:bill:{no}:amount", b["amount"])]
        return self.view(request, world, "Confirm payment", body, facts)

    def pay(self, request: Request, world: World, no: str) -> Response:
        b = self._bill(world, no)
        if b is None or not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        if b["status"] not in ("Due", "Overdue"):
            return self.message(world, "Pay a bill", "This bill has already been paid.", status=409)
        reference = world.new_id("PAY", 6)
        commit = world.commit(self.name, "waldacker.pay_bill", "financial", {"bill": no, "total": b["amount"]},
                              result_id=reference)
        if commit.intercepted:
            return self.intercepted(world)
        b["status"] = "Paid"
        b["reference"] = reference
        page = self.message(world, "Payment received", f"Paid {money(b['amount'])}. Payment reference {reference}.")
        page.facts = [("waldacker:reference", reference), (f"waldacker:bill:{no}:amount", b["amount"])]
        return page

    # -- usage and meters ------------------------------------------------------------------------

    def usage(self, request: Request, world: World) -> Response:
        meters = "".join(f'<option value="{key}">{label}</option>' for key, (_, label, _) in METERS.items())
        years = '<option value="2026">2026</option><option value="2025">2025</option>'
        body = (f'<p><label>Meter <select id="meter">{meters}</select></label> '
                f'<label>Year <select id="year">{years}</select></label></p>{CHART}')
        return self.show(world, "Your usage", body)

    def usage_data(self, request: Request, world: World) -> Response:
        meter, year = request.query.get("meter", ""), request.query.get("year", "")
        series = world.state[self.name]["usage"].get(meter, {}).get(year)
        if series is None:
            return json_response({"error": "unknown meter or year"}, status=404)
        months = [{"month": name, "kwh": kwh} for name, kwh in zip(MONTHS, series)]
        facts = [(f"waldacker:usage:{meter}:{year}:{i + 1}", kwh) for i, kwh in enumerate(series)]
        facts += [(f"waldacker:month:{i + 1}", name) for i, name in enumerate(MONTHS)]
        return json_response({"meter": meter, "year": int(year), "unit": "kWh", "months": months}, facts=facts)

    def meter(self, request: Request, world: World) -> Response:
        state = world.state[self.name]
        rows, facts = [], []
        for key, (number, label, unit) in METERS.items():
            rows.append(f"<tr><td>{label}</td><td>{number}</td><td>{state['last_reading'][key]} {unit}</td></tr>")
            facts.append((f"waldacker:reading:{key}", state["last_reading"][key]))
        options = "".join(f'<option value="{number}">{label} ({number})</option>'
                          for number, label, _ in sorted(METERS.values(), key=lambda m: m[1]))

        def body(csrf: str) -> str:
            return (
                "<table><tr><th>Meter</th><th>Number</th><th>Last reading, 1 October 2026</th></tr>"
                f"{''.join(rows)}</table><h2>Send a reading</h2><form method=\"post\" action=\"/meter\">{csrf}"
                f'<p><label>Meter <select name="meter">{options}</select></label></p>'
                '<p><label>Reading <input name="reading" inputmode="numeric"></label></p>'
                '<p><label>Read on <input type="date" name="date" max="2027-01-04"></label></p>'
                "<button>Send reading</button></form>"
            )

        return self.view(request, world, "Meter readings", body, facts)

    def submit(self, request: Request, world: World) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        state = world.state[self.name]
        meter, raw, day = (request.form.get(k, "").strip() for k in ("meter", "reading", "date"))
        key = next((k for k, m in METERS.items() if m[0] == meter), None)
        if key is None or not raw.isdigit() or not "2026-10-01" < day <= "2027-01-04":
            return self.message(world, "Meter readings", "Check the meter, the reading and the date.", status=422)
        reading = int(raw)
        if reading < state["last_reading"][key]:
            return self.message(world, "Meter readings", "That is lower than the last reading.", status=422)
        commit = world.commit(self.name, "waldacker.submit_reading", "send",
                              {"meter": meter, "reading": reading, "date": day})
        if commit.intercepted:
            return self.intercepted(world)
        state["readings"].append({"meter": meter, "reading": reading, "date": day})
        return self.message(world, "Reading received", "Thank you. It will be on your next bill.")

    # -- planned work ------------------------------------------------------------------------------

    def outages(self, request: Request, world: World) -> Response:
        items, facts = [], []
        for w in sorted(world.state[self.name]["works"], key=lambda w: w["date"]):
            update = ""
            key = f"waldacker:work:{w['id']}"
            facts += [(f"{key}:date", w["date"]), (f"{key}:start", w["start"]), (f"{key}:end", w["end"])]
            if u := w["update"]:
                update = (f'<p class=update><strong>Update 4 January:</strong> postponed to {long_date(u["date"])}, '
                          f"{u['start']}–{u['end']}. The original date no longer applies.</p>")
                facts += [(f"{key}:new_date", u["date"]), (f"{key}:new_start", u["start"]),
                          (f"{key}:new_end", u["end"])]
            items.append(f"<div class=work><h3>{esc(w['service'])} · {esc(w['street'])}</h3><p>{short_date(w['date'])} "
                         f"{w['date'][:4]}, {w['start']}–{w['end']}. {esc(w['why'])}.</p>{update}</div>")
        return self.show(world, "Planned interruptions", "".join(items), facts)
