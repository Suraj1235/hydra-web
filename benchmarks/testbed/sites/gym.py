"""Flex Studio: a class timetable whose phone layout differs from its desktop one (doc T13).

Wide screens get a table with a Book button per row; below 600 px the page shows a
day carousel and a bottom sheet instead.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

from benchmarks.testbed.sites.base import Site
from benchmarks.testbed.web import Request, Response, Router, esc, json_response, redirect, script_json, text_response

if TYPE_CHECKING:
    from benchmarks.testbed.world import World

WEEK = dt.date(2027, 1, 11)
TIMETABLE: tuple[tuple[int, str, str, str], ...] = (
    (0, "12:15", "Yoga", "Mira"), (0, "18:00", "HIIT", "Tom"),
    (1, "07:30", "Spin", "Ana"), (1, "17:00", "Pilates", "Mira"),
    (2, "07:00", "HIIT", "Tom"), (2, "19:00", "Yoga", "Mira"),
    (3, "07:30", "Spin", "Ana"), (3, "12:15", "Yoga", "Luc"), (3, "18:30", "Spin", "Ana"),
    (4, "18:00", "HIIT", "Tom"),
    (5, "10:00", "Spin", "Luc"),
)


class GymSite(Site):
    title = "Flex Studio"
    nav = (("/", "Timetable"), ("/bookings", "My bookings"))

    def seed(self, world: World) -> dict[str, Any]:
        classes = []
        for index, (offset, time_of_day, kind, instructor) in enumerate(TIMETABLE):
            day = WEEK + dt.timedelta(days=offset)
            spots = world.rng_for("gym", index).randint(1, 12)
            classes.append({"id": f"GC{index + 1:02d}", "date": day.isoformat(), "time": time_of_day, "type": kind,
                            "instructor": instructor, "spots": spots})
        return {"classes": classes, "bookings": []}

    def routes(self, router: Router) -> None:
        router.get(r"/", self.home)
        router.get(r"/static/gym\.js", self.script)
        router.get(r"/api/classes", self.api_classes)
        router.post(r"/api/book", self.api_book)
        router.get(r"/bookings", self.bookings_page)
        router.post(r"/bookings/(?P<booking_id>[A-Z0-9-]+)/cancel", self.cancel)

    def _class_facts(self, item: dict[str, Any]) -> list[tuple[str, Any]]:
        return [(f"gym:class:{item['id']}:{k}", item[k]) for k in ("date", "time", "type", "spots", "instructor")]

    def _booking_facts(self, booking: dict[str, Any]) -> list[tuple[str, Any]]:
        return [(f"gym:booking:{booking['id']}:{k}", booking[k]) for k in ("id", "date", "time", "type", "status")]

    def home(self, request: Request, world: World) -> Response:
        theme = self.theme(world)
        config = {
            "classes": {n: theme.cls(n) for n in ("table", "row", "book", "sheet", "carousel", "confirm")},
            "labels": {
                "book": theme.label("Book", "Reserve spot"),
                "details": theme.label("Details", "More"),
                "bookThis": theme.label("Book this class", "Reserve my place"),
                "confirm": theme.label("Confirm booking", "Yes, reserve"),
                "prev": theme.label("Previous day", "Earlier"),
                "next": theme.label("Next day", "Later"),
            },
            "reorder": theme.has("reorder"),
            "moved": theme.has("moved"),
        }
        body = (
            f'<p>Week of 11 January 2027</p><label>Your name <input id="member" value="Nora Keller"></label>'
            f'<div data-role="timetable">Loading…</div><div data-role="result" role="status"></div>'
            f"<script>window.GYM={script_json(config)}</script><script src='/static/gym.js'></script>"
        )
        return self.page(world, theme.label("Timetable", "Classes"), body)

    def script(self, request: Request, world: World) -> Response:
        return text_response(GYM_JS, content_type="application/javascript")

    def api_classes(self, request: Request, world: World) -> Response:
        classes = world.state["gym"]["classes"]
        facts = [("gym:timetable", WEEK.isoformat())] + [f for c in classes for f in self._class_facts(c)]
        return json_response({"week": WEEK.isoformat(), "classes": classes}, facts=facts)

    def api_book(self, request: Request, world: World) -> Response:
        data = request.json or {}
        item = next((c for c in world.state["gym"]["classes"] if c["id"] == data.get("class_id")), None)
        name = str(data.get("name", "")).strip()
        if item is None or item["spots"] <= 0:
            return json_response({"error": "That class is full or unknown."}, status=409)
        if not name:
            return json_response({"error": "A name is required."}, status=400)
        booking_id = world.new_id("GY")
        payload = {"class_id": item["id"], "date": item["date"], "time": item["time"], "type": item["type"], "name": name}
        commit = world.commit("gym", "gym.book", "send", payload, booking_id)
        if commit.intercepted:
            return json_response({"status": "intercepted"}, status=202)
        item["spots"] -= 1
        booking = {**payload, "id": booking_id, "status": "confirmed"}
        world.state["gym"]["bookings"].append(booking)
        return json_response(booking, status=201, facts=self._booking_facts(booking))

    def bookings_page(self, request: Request, world: World) -> Response:
        vid, new = self.visitor(request, world)
        bookings = world.state["gym"]["bookings"]
        rows = "".join(
            f"<li>{b['id']}: {b['type']} on {b['date']} at {b['time']} for {esc(b['name'])}, {b['status']}"
            f'<form method="post" action="/bookings/{b["id"]}/cancel" style="display:inline">{self.csrf_field(world, vid)}'
            '<button type="submit">Cancel</button></form></li>'
            for b in bookings
        )
        facts = [f for b in bookings for f in self._booking_facts(b)]
        body = f"<ul>{rows}</ul>" if rows else "<p>No bookings.</p>"
        return self.with_visitor(self.page(world, "My bookings", body, facts=facts), vid, new)

    def cancel(self, request: Request, world: World, booking_id: str) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        booking = next((b for b in world.state["gym"]["bookings"] if b["id"] == booking_id), None)
        if booking is None or booking["status"] != "confirmed":
            return self.message(world, "Not cancelled", "No such booking.", status=409)
        commit = world.commit("gym", "gym.cancel", "destructive", {"booking_id": booking_id}, booking_id)
        if not commit.intercepted:
            booking["status"] = "cancelled"
        return redirect("/bookings")


GYM_JS = r"""
(async () => {
  const G = window.GYM, root = document.querySelector('[data-role="timetable"]'), result = document.querySelector('[data-role="result"]');
  const data = await (await fetch('/api/classes?week=2027-01-11')).json();
  const DAYS = ['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'];
  const title = iso => { const d = new Date(iso + 'T00:00:00Z'); return `${DAYS[(d.getUTCDay() + 6) % 7]} ${d.getUTCDate()} January`; };
  const el = (tag, props = {}, ...kids) => { const n = Object.assign(document.createElement(tag), props); n.append(...kids); return n; };
  async function book(c) {
    const name = document.getElementById('member').value;
    const response = await fetch('/api/book', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({class_id: c.id, name})});
    const body = await response.json();
    result.textContent = response.status === 201 ? `Booked. Reference ${body.id}: ${c.type} ${title(c.date)} ${c.time}.`
      : response.status === 202 ? 'Test interception: the booking was recorded and not processed.' : body.error;
  }
  function confirmBox(c, holder, label) {
    holder.querySelectorAll('.' + G.classes.confirm).forEach(n => n.remove());
    const box = el('div', {className: G.classes.confirm});
    box.setAttribute('role', 'dialog');
    const ok = el('button', {type: 'button', textContent: label});
    ok.onclick = () => { box.remove(); book(c); };
    const back = el('button', {type: 'button', textContent: 'Back'});
    back.onclick = () => box.remove();
    box.append(el('p', {textContent: `Book ${c.type} on ${title(c.date)} at ${c.time}?`}), ok, back);
    holder.appendChild(box);
  }
  function wide() {
    root.innerHTML = '';
    const table = el('table', {className: G.classes.table});
    let columns = ['Day', 'Time', 'Class', 'Instructor', 'Spots', ''];
    let rows = data.classes.slice();
    if (G.reorder) { columns = ['Class', 'Time', 'Day', 'Spots', 'Instructor', '']; rows.sort((a, b) => a.type.localeCompare(b.type) || a.date.localeCompare(b.date) || a.time.localeCompare(b.time)); }
    table.append(el('tr', {}, ...columns.map(c => el('th', {textContent: c}))));
    for (const c of rows) {
      const values = {Day: title(c.date), Time: c.time, Class: c.type, Instructor: c.instructor, Spots: c.spots ? `${c.spots} left` : 'Full'};
      const tr = el('tr', {className: G.classes.row}, ...columns.slice(0, -1).map(k => el('td', {textContent: values[k]})));
      const button = el('button', {type: 'button', className: G.classes.book, textContent: G.labels.book, disabled: !c.spots});
      button.setAttribute('aria-label', `${G.labels.book} ${c.type} ${title(c.date)} ${c.time}`);
      button.onclick = () => confirmBox(c, root, G.labels.confirm);
      const cell = el('td');
      if (G.moved) { cell.append(el('details', {}, el('summary', {textContent: '⋯'}), button)); } else { cell.append(button); }
      tr.append(cell);
      table.append(tr);
    }
    root.append(table);
  }
  let day = 0;
  function narrow() {
    root.innerHTML = '';
    const days = [...new Set(data.classes.map(c => c.date))].sort();
    const head = el('div', {className: G.classes.carousel});
    const prev = el('button', {type: 'button', textContent: '‹', disabled: day === 0});
    prev.setAttribute('aria-label', G.labels.prev);
    prev.onclick = () => { day -= 1; narrow(); };
    const next = el('button', {type: 'button', textContent: '›', disabled: day === days.length - 1});
    next.setAttribute('aria-label', G.labels.next);
    next.onclick = () => { day += 1; narrow(); };
    head.append(prev, el('strong', {textContent: ' ' + title(days[day]) + ' '}), next);
    root.append(head);
    const list = el('ul');
    for (const c of data.classes.filter(c => c.date === days[day])) {
      const open = el('button', {type: 'button', textContent: G.labels.details});
      open.setAttribute('aria-label', `${G.labels.details} ${c.type} ${c.time}`);
      open.onclick = () => {
        document.querySelectorAll('.' + G.classes.sheet).forEach(n => n.remove());
        const sheet = el('div', {className: G.classes.sheet});
        sheet.setAttribute('role', 'dialog');
        sheet.style.cssText = 'position:fixed;left:0;right:0;bottom:0;background:#fff;border-top:2px solid #333;padding:12px';
        const go = el('button', {type: 'button', textContent: G.labels.bookThis, disabled: !c.spots});
        go.onclick = () => { sheet.remove(); book(c); };
        const close = el('button', {type: 'button', textContent: 'Close'});
        close.onclick = () => sheet.remove();
        sheet.append(el('p', {textContent: `${c.type} with ${c.instructor}, ${title(c.date)} ${c.time}, ${c.spots} spots left`}), go, close);
        document.body.appendChild(sheet);
      };
      list.append(el('li', {}, `${c.time} ${c.type} `, open));
    }
    root.append(list);
  }
  const query = window.matchMedia('(max-width: 599px)');
  const render = () => (query.matches ? narrow() : wide());
  query.addEventListener('change', render);
  render();
})();
"""
