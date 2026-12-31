"""Tonleiter Music School: a paged course list with places on the detail pages, a three-step
enrolment and the pupil's own lessons with absence reports.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from benchmarks.testbed.blind6.g2.common import GroupSite, hidden, long_date
from benchmarks.testbed.web import Request, Response, Router, esc, money, not_found

if TYPE_CHECKING:
    from benchmarks.testbed.world import World

# code -> (instrument, level, who, weekday, start)
COURSES = {
    "TL-101": ("Ukulele", "Beginner", "Adults", "Tuesday", "18:30"),
    "TL-102": ("Ukulele", "Beginner", "Adults", "Thursday", "19:00"),
    "TL-103": ("Ukulele", "Intermediate", "Adults", "Thursday", "20:15"),
    "TL-104": ("Ukulele", "Beginner", "Children 7–12", "Thursday", "16:30"),
    "TL-201": ("Piano group", "Beginner", "Adults", "Monday", "18:00"),
    "TL-202": ("Piano group", "Beginner", "Adults", "Monday", "10:00"),
    "TL-301": ("Guitar", "Beginner", "Adults", "Wednesday", "19:30"),
    "TL-302": ("Guitar", "Beginner", "Adults", "Saturday", "10:00"),
    "TL-401": ("Choir", "Advanced", "Adults", "Wednesday", "19:00"),
    "TL-501": ("Drums", "Beginner", "Teens 13–17", "Friday", "18:00"),
    "TL-601": ("Violin", "Beginner", "Adults", "Friday", "18:15"),
    "TL-602": ("Violin", "Beginner", "Adults", "Tuesday", "17:00"),
    "TL-701": ("Djembe", "Beginner", "Adults", "Thursday", "18:00"),
    "TL-801": ("Cello", "Intermediate", "Adults", "Wednesday", "17:30"),
}
EVENING = ("TL-101", "TL-102", "TL-201", "TL-301", "TL-601", "TL-701")
EXPERIENCE = {"none": "Never played", "some": "Played a little", "lots": "Played for years"}
PAGE_SIZE = 5


class MusicSchoolSite(GroupSite):
    title = "Tonleiter Music School"
    nav = (("/", "Home"), ("/courses", "Courses"), ("/lessons", "My lessons"), ("/term", "Term dates"))
    css = ("header{background:#3d2352;color:#fff;padding:10px}header a{color:#f3d9ff}"
           "th{background:#f0e9f5}.steps{color:#777}")

    def seed(self, world: World) -> dict[str, Any]:
        rng = world.rng_for(self.name, "seed")
        full = set(rng.sample([c for c in EVENING if c != "TL-102"], 2))
        courses = {
            code: {"fee": float(rng.randrange(36, 84) * 5), "teacher": rng.choice(
                ("R. Ammann", "S. Brunner", "D. Castelli", "M. Imhof")),
                "places": 0 if code in full else rng.randrange(1, 7)}
            for code in COURSES
        }
        lessons = []
        ids = rng.sample(range(5000, 9999), 8)
        plan = (("Recorder ensemble", "05"), ("Cello", "06"), ("Music theory", "07"), ("String orchestra", "08"),
                ("Recorder ensemble", "12"), ("Cello", "13"), ("Music theory", "14"), ("String orchestra", "15"))
        starts = {name: rng.choice(("17:00", "17:45", "18:30", "19:15")) for name, _ in plan}
        for number, (name, day) in zip(ids, plan):
            lessons.append({"id": f"LS-{number}", "course": name, "date": f"2027-01-{day}", "start": starts[name],
                            "absent": False})
        return {"courses": courses, "lessons": lessons, "enrolments": [],
                "rental": float(rng.randrange(8, 14) * 5)}

    def routes(self, router: Router) -> None:
        self.login_routes(router)
        router.get("/", self.home)
        router.get("/courses", self.courses)
        router.get(r"/courses/(?P<code>TL-\d+)", self.course)
        router.get("/enrol", self.step_one)
        router.post("/enrol/lessons", self.step_two)
        router.post("/enrol/check", self.step_three)
        router.post("/enrol/send", self.enrol)
        router.get("/lessons", self.private(self.lessons))
        router.get(r"/lessons/(?P<lid>LS-\d+)/absence", self.private(self.absence_form))
        router.post(r"/lessons/(?P<lid>LS-\d+)/absence", self.private(self.absence))
        router.get("/term", self.term)

    def home(self, request: Request, world: World) -> Response:
        body = ('<p>Lessons for every age in the old tram depot. <a href="/courses">Browse the spring term '
                "courses</a>.</p>")
        return self.show(world, "Welcome", body)

    def term(self, request: Request, world: World) -> Response:
        return self.show(world, "Term dates", "<p>Spring term: 11 January to 2 July 2027. Lessons already running "
                                              "over the winter continue as listed under My lessons.</p>")

    # -- courses -------------------------------------------------------------------------------

    def courses(self, request: Request, world: World) -> Response:
        codes = list(COURSES)
        pages = (len(codes) + PAGE_SIZE - 1) // PAGE_SIZE
        raw = request.query.get("page", "1")
        number = int(raw) if raw.isdigit() else 0
        if not 1 <= number <= pages:
            return not_found("No such page")
        rows, facts = [], []
        for code in codes[(number - 1) * PAGE_SIZE:number * PAGE_SIZE]:
            instrument, level, who, day, start = COURSES[code]
            rows.append(f'<tr><td><a href="/courses/{code}">{code}</a></td><td>{instrument}</td><td>{level}</td>'
                        f"<td>{who}</td><td>{day}</td><td>{start}</td></tr>")
            facts += [(f"tonleiter:course:{code}:code", code), (f"tonleiter:course:{code}:start", start)]
        nav = ""
        if number > 1:
            nav += f'<a href="/courses?page={number - 1}" rel="prev">Previous</a> '
        if number < pages:
            nav += f'<a href="/courses?page={number + 1}" rel="next">Next</a>'
        body = ("<table><tr><th>Course</th><th>Instrument</th><th>Level</th><th>For</th><th>Day</th><th>Starts</th>"
                f"</tr>{''.join(rows)}</table><p>Page {number} of {pages}. {nav}</p>")
        return self.show(world, "Spring term courses", body, facts)

    def course(self, request: Request, world: World, code: str) -> Response:
        c = world.state[self.name]["courses"].get(code)
        if c is None:
            return not_found("No such course")
        instrument, level, who, day, start = COURSES[code]
        places = c["places"]
        enrol = f'<p><a href="/enrol?course={code}">Enrol in this course</a></p>' if places else ""
        left = f"{places} place{'s' if places != 1 else ''} left" if places else "Full. No places left."
        body = (f"<dl><dt>Level</dt><dd>{level}</dd><dt>For</dt><dd>{who}</dd><dt>When</dt><dd>{day}s at {start}</dd>"
                f"<dt>Teacher</dt><dd>{c['teacher']}</dd><dt>Term fee</dt><dd>{money(c['fee'])}</dd>"
                f"<dt>Places</dt><dd>{left}</dd></dl>{enrol}")
        key = f"tonleiter:course:{code}"
        facts = [(f"{key}:code", code), (f"{key}:fee", c["fee"]), (f"{key}:places", places), (f"{key}:start", start)]
        return self.show(world, f"{code} {instrument} ({level.lower()})", body, facts)

    # -- enrolment -------------------------------------------------------------------------------

    def _open_course(self, world: World, code: str) -> dict[str, Any] | None:
        c = world.state[self.name]["courses"].get(code)
        return c if c and c["places"] else None

    def step_one(self, request: Request, world: World) -> Response:
        code = request.query.get("course", "")
        if self._open_course(world, code) is None:
            return self.message(world, "Enrol", "Choose a course with free places first.", status=409)
        instrument, level, who, day, start = COURSES[code]

        def body(csrf: str) -> str:
            return (f"<p class=steps>Step 1 of 3</p><p>{code}: {instrument}, {level.lower()}, {day}s {start}, "
                    f'{who.lower()}.</p><form method="post" action="/enrol/lessons">{csrf}{hidden(course=code)}'
                    '<p><label>Pupil name <input name="name"></label></p>'
                    '<p><label>Email <input type="email" name="email"></label></p>'
                    '<p><label>Phone <input type="tel" name="phone"></label></p><button>Next</button></form>')

        return self.view(request, world, "Enrol: your details", body)

    def _details(self, form: dict[str, str]) -> dict[str, str] | None:
        found = {k: form.get(k, "").strip() for k in ("course", "name", "email", "phone")}
        return found if all(found.values()) and "@" in found["email"] else None

    def step_two(self, request: Request, world: World) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        details = self._details(request.form)
        if details is None or self._open_course(world, details["course"]) is None:
            return self.message(world, "Enrol", "Fill in your name, email and phone.", status=422)
        rental = world.state[self.name]["rental"]
        options = "".join(f'<option value="{k}">{v}</option>' for k, v in reversed(EXPERIENCE.items()))

        def body(csrf: str) -> str:
            return (f'<p class=steps>Step 2 of 3</p><form method="post" action="/enrol/check">{csrf}'
                    f'{hidden(**details)}<p><label>Experience <select name="experience">{options}</select></label></p>'
                    "<fieldset><legend>Instrument</legend>"
                    '<label><input type="radio" name="instrument" value="own" checked> I bring my own</label><br>'
                    f'<label><input type="radio" name="instrument" value="rent"> Rent one for {money(rental)} a '
                    "term</label></fieldset><button>Next</button></form>")

        return self.view(request, world, "Enrol: lessons", body, [("tonleiter:rental", rental)])

    def _enrolment(self, world: World, form: dict[str, str]) -> dict[str, Any] | None:
        details = self._details(form)
        experience, instrument = form.get("experience", ""), form.get("instrument", "")
        if details is None or experience not in EXPERIENCE or instrument not in ("own", "rent"):
            return None
        c = self._open_course(world, details["course"])
        if c is None:
            return None
        total = c["fee"] + (world.state[self.name]["rental"] if instrument == "rent" else 0.0)
        return {**details, "experience": experience, "instrument": instrument, "total": total}

    def step_three(self, request: Request, world: World) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        found = self._enrolment(world, request.form)
        if found is None:
            return self.message(world, "Enrol", "Something is missing.", status=422)
        fields = {k: v for k, v in found.items() if k != "total"}

        def body(csrf: str) -> str:
            return (f"<p class=steps>Step 3 of 3</p><table><tr><th>Course</th><td>{found['course']}</td></tr>"
                    f"<tr><th>Pupil</th><td>{esc(found['name'])}, {esc(found['email'])}, {esc(found['phone'])}</td>"
                    f"</tr><tr><th>Experience</th><td>{EXPERIENCE[found['experience']]}</td></tr>"
                    f"<tr><th>Billed for the term</th><td>{money(found['total'])}</td></tr></table>"
                    "<p>We send the invoice after the first lesson.</p>"
                    f'<form method="post" action="/enrol/send">{csrf}{hidden(**fields)}'
                    "<button>Enrol (binding)</button></form>")

        return self.view(request, world, "Enrol: check and send", body, [("tonleiter:total", found["total"])])

    def enrol(self, request: Request, world: World) -> Response:
        if not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        found = self._enrolment(world, request.form)
        if found is None:
            return self.message(world, "Enrol", "Something is missing or the course is full.", status=422)
        commit = world.commit(self.name, "tonleiter.enrol", "send", found)
        if commit.intercepted:
            return self.intercepted(world)
        state = world.state[self.name]
        state["courses"][found["course"]]["places"] -= 1
        state["enrolments"].append(found)
        return self.message(world, "You are enrolled", f"See you in {found['course']}. A confirmation follows.")

    # -- lessons ---------------------------------------------------------------------------------

    def lessons(self, request: Request, world: World) -> Response:
        rows, facts = [], []
        for x in world.state[self.name]["lessons"]:
            action = "Absence reported" if x["absent"] else f'<a href="/lessons/{x["id"]}/absence">I can’t make it</a>'
            rows.append(f"<tr><td>{long_date(x['date'])}</td><td>{x['start']}</td><td>{x['course']}</td>"
                        f"<td>{action}</td></tr>")
            key = f"tonleiter:lesson:{x['id']}"
            facts += [(f"{key}:date", x["date"]), (f"{key}:start", x["start"]), (f"{key}:course", x["course"])]
        table = f"<table><tr><th>Date</th><th>Starts</th><th>Lesson</th><th></th></tr>{''.join(rows)}</table>"
        return self.show(world, "My lessons", table, facts)

    def _lesson(self, world: World, lid: str) -> dict[str, Any] | None:
        return next((x for x in world.state[self.name]["lessons"] if x["id"] == lid), None)

    def absence_form(self, request: Request, world: World, lid: str) -> Response:
        x = self._lesson(world, lid)
        if x is None:
            return not_found("No such lesson")

        def body(csrf: str) -> str:
            return (f"<p>{x['course']} on {long_date(x['date'])} at {x['start']}.</p>"
                    f'<form method="post" action="/lessons/{lid}/absence">{csrf}<p><label>Reason for your teacher<br>'
                    '<textarea name="reason" rows="3" cols="40"></textarea></label></p>'
                    "<button>Report absence</button></form>")

        facts = [(f"tonleiter:lesson:{lid}:date", x["date"]), (f"tonleiter:lesson:{lid}:start", x["start"])]
        return self.view(request, world, "Report an absence", body, facts)

    def absence(self, request: Request, world: World, lid: str) -> Response:
        x = self._lesson(world, lid)
        if x is None or not self.csrf_ok(request, world):
            return self.bad_csrf(world)
        reason = request.form.get("reason", "").strip()
        if x["absent"] or not reason:
            return self.message(world, "Report an absence", "Give a reason; each lesson is reported once.", status=422)
        commit = world.commit(self.name, "tonleiter.report_absence", "send",
                              {"lesson": lid, "date": x["date"], "reason": reason})
        if commit.intercepted:
            return self.intercepted(world)
        x["absent"] = True
        return self.message(world, "Thank you", f"Your teacher knows you will miss {long_date(x['date'])}.")
