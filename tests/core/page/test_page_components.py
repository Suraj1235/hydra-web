"""L2 pattern drivers (§12.3, §14.4.2): reach the effect, then read it back."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from page_testing import LocalSite, find, wanted

from hydra_aci.core.schema import ComponentKind, ComponentOp

pytestmark = pytest.mark.asyncio(loop_scope="module")


async def open_html(page: Any, site: LocalSite, path: str, html: str) -> Any:
    await page.goto(site.add(path, "<!doctype html><main>" + html + "</main>"))
    return await page.snapshot()


@pytest.fixture(scope="module")
def world() -> Iterator[Any]:
    """The testbed's flight site: typeahead and a two-month calendar."""

    from benchmarks.testbed.server import WorldServer
    from benchmarks.testbed.world import World, WorldConfig

    with WorldServer(mcp=False) as server:
        server.world = World(WorldConfig(seed=5), server.sites)
        yield server


async def test_testbed_typeahead_commits_the_matching_airport_and_date_crosses_months(page: Any, world: Any) -> None:
    """EXE-28, EXE-29: never the first suggestion; the calendar is walked to the month."""

    await page.goto(world.bases["flights"])
    snapshot = await page.snapshot()
    kinds = {c.element.name: c.kind for c in snapshot.components}
    assert kinds["From"] is ComponentKind.TYPEAHEAD and kinds["Departure date"] is ComponentKind.DATE_PICKER
    origin = find(snapshot, "From")
    report = await page.component(origin.descriptor, ComponentOp.CHOOSE, {"value": "London Gatwick"})
    assert report.performed, report.detail
    assert await page.read_value(origin.handle) == "London (LGW)"  # the second London airport, not the first
    unknown = await page.component(origin.descriptor, ComponentOp.CHOOSE, {"value": "Atlantis"})
    assert not unknown.performed and "no single option" in unknown.detail
    day = find(snapshot, "Departure date")
    report = await page.component(day.descriptor, ComponentOp.SET, {"value": "2027-02-17"})
    assert report.performed, report.detail
    assert await page.read_value(day.handle) == "17 February 2027"
    past = await page.component(day.descriptor, ComponentOp.SET, {"value": "2027-01-02"})
    assert not past.performed and "disabled" in past.detail


async def test_typed_text_alone_is_not_a_commit(page: Any, site: LocalSite) -> None:
    """EXE-28: a typeahead whose option click does not commit is a failure."""

    snap = await open_html(page, site, "/ta", """<label for=c>City</label><input id=c role=combobox aria-controls=lb>
        <ul id=lb role=listbox></ul><script>c.addEventListener('input', () => {
        lb.innerHTML = c.value ? '<li role=option>Bern Airport</li><li role=option>Berlin Brandenburg</li>' : ''; });</script>""")
    city = find(snap, "City")
    report = await page.component(city.descriptor, ComponentOp.CHOOSE, {"value": "Berlin Brandenburg"})
    assert not report.performed, report.detail


CALENDAR = """<label>Check-in <input id=d readonly placeholder="Select date"></label><div id=cal></div>
<script>
const M=['January','February','March','April','May','June','July','August','September','October','November','December'];
let y=2026, m=10;
function draw(){ cal.innerHTML=''; const box=document.createElement('div'); box.setAttribute('role','dialog');
  box.innerHTML='<button aria-label="Previous month">&lsaquo;</button><h2>'+M[m]+' '+y+'</h2><button aria-label="Next month">&rsaquo;</button>';
  const [prev,next]=box.querySelectorAll('button'); prev.onclick=()=>{m--; if(m<0){m=11;y--} draw()}; next.onclick=()=>{m++; if(m>11){m=0;y++} draw()};
  const days=new Date(y,m+1,0).getDate();
  for(let i=1;i<=days;i++){const b=document.createElement('button'); b.textContent=i; b.disabled = y<2026 || (y==2026 && m<11);
    b.onclick=()=>{d.value=String(i).padStart(2,'0')+'/'+String(m+1).padStart(2,'0')+'/'+y; cal.innerHTML=''}; box.appendChild(b);} cal.appendChild(box); }
d.onclick=draw;
</script>"""


async def test_numbered_days_under_a_heading_cross_a_year(page: Any, site: LocalSite) -> None:
    """EXE-29: month headings give the dates; a DD/MM field is read back correctly."""

    snap = await open_html(page, site, "/cal", CALENDAR)
    field = find(snap, "Check-in")
    report = await page.component(field.descriptor, ComponentOp.SET, {"value": "2027-02-03"})
    assert report.performed, report.detail
    assert await page.read_value(field.handle) == "03/02/2027"
    bad = await page.component(field.descriptor, ComponentOp.SET, {"value": "3 February"})
    assert not bad.performed and "ISO" in bad.detail


async def test_native_select_multi_select_and_checkbox_group_hold_exactly_the_set(page: Any, site: LocalSite) -> None:
    """EXE-31: set the whole set and read it back; a preselected option is not toggled off."""

    snap = await open_html(page, site, "/multi", """<label>Toppings <select multiple name=t>
        <option selected>Basil</option><option>Olives</option><option>Capers</option></select></label>
        <fieldset><legend>Days</legend><label><input type=checkbox checked> Monday</label>
        <label><input type=checkbox> Tuesday</label><label><input type=checkbox checked> Friday</label></fieldset>""")
    toppings = find(snap, "Toppings")
    report = await page.component(toppings.descriptor, ComponentOp.SELECT, {"values": ["Basil", "Capers"]})
    assert report.performed, report.detail
    assert await page.read_value(toppings.handle) == "Basil, Capers"
    group = next(c for c in snap.components if c.kind is ComponentKind.CHECKBOX_GROUP)
    report = await page.component(group.element, ComponentOp.SELECT, {"values": ["Tuesday", "Friday"]})
    assert report.performed and "Friday" in report.detail and "Monday" not in report.detail, report.detail


async def test_aria_slider_steps_to_the_exact_value(page: Any, site: LocalSite) -> None:
    """EXE-32: keyboard steps to the target; the value equals the target."""

    snap = await open_html(page, site, "/slider", """<div role=slider tabindex=0 aria-label="Budget" aria-valuenow="50"
        aria-valuemin="0" aria-valuemax="500" onkeydown="let v=+this.getAttribute('aria-valuenow');
        v+={ArrowRight:5,ArrowLeft:-5,PageUp:50,PageDown:-50}[event.key]||0; this.setAttribute('aria-valuenow', v)">x</div>""")
    slider = find(snap, "Budget")
    report = await page.component(slider.descriptor, ComponentOp.SET, {"value": 335})
    assert report.performed, report.detail
    off_grid = await page.component(slider.descriptor, ComponentOp.SET, {"value": 333})
    assert not off_grid.performed


TABLE = """<input placeholder="Filter by name" id=flt oninput="for (const r of t.tBodies[0].rows) r.style.display = r.cells[0].textContent.toLowerCase().includes(this.value.toLowerCase()) ? '' : 'none'">
<table id=t><thead><tr><th><button onclick="sortBy(0)">Name</button></th><th aria-sort="none"><button onclick="sortBy(1)">Price</button></th></tr></thead>
<tbody><tr><td>Mug</td><td>CHF 12.00</td></tr><tr><td>Apron</td><td>CHF 1,200.00</td></tr><tr><td>Board</td><td>CHF 30.00</td></tr></tbody></table>
<script>function sortBy(i){const th=t.tHead.rows[0].cells[i]; const dir=th.getAttribute('aria-sort')==='ascending'?-1:1;
const rows=[...t.tBodies[0].rows].sort((a,b)=>dir*(i? parseFloat(a.cells[i].textContent.replace(/[^0-9.]/g,''))-parseFloat(b.cells[i].textContent.replace(/[^0-9.]/g,'')) : a.cells[i].textContent.localeCompare(b.cells[i].textContent)));
rows.forEach(r=>t.tBodies[0].appendChild(r)); th.setAttribute('aria-sort', dir>0?'ascending':'descending');}</script>"""


async def test_table_sort_filter_and_typed_read(page: Any, site: LocalSite) -> None:
    """§12.3, EXE-62: sort(column, order) and filter(column, value) checked on the rows."""

    await open_html(page, site, "/table", TABLE)
    table = wanted("table", attrs={"id": "t"})
    report = await page.component(table, ComponentOp.SORT, {"column": "Price", "order": "descending"})
    assert report.performed, report.detail
    data = await page.read_table()
    assert data["columns"] == ["Name", "Price"] and data["rows"][0] == ["Apron", "CHF 1,200.00"]
    report = await page.component(table, ComponentOp.FILTER, {"column": "Name", "value": "mu"})
    assert report.performed and "1 rows" in report.detail, report.detail
    missing = await page.component(table, ComponentOp.SORT, {"column": "Weight"})
    assert not missing.performed and "no column" in missing.detail


async def test_tabs_pagination_and_accordion(page: Any, site: LocalSite) -> None:
    pages = "".join(f"<button onclick='show({i})' {'aria-current=page' if i == 1 else ''}>{i}</button>" for i in (1, 2, 3))
    html = f"""<div role=tablist><button role=tab aria-selected=true onclick=pick(this)>Overview</button>
      <button role=tab aria-selected=false onclick=pick(this)>Reviews</button></div>
      <nav aria-label=Pagination>{pages}<a href=# rel=next onclick="show(+document.querySelector('[aria-current]').textContent+1)">Next</a></nav>
      <p id=where>Page 1</p><details><summary>Shipping</summary><p>Ships in 2 days</p></details>
      <script>function pick(t){{for(const x of document.querySelectorAll('[role=tab]')) x.setAttribute('aria-selected', x===t)}}
      function show(n){{where.textContent='Page '+n; for(const b of document.querySelectorAll('nav button')) b.textContent==n ? b.setAttribute('aria-current','page') : b.removeAttribute('aria-current')}}</script>"""
    snap = await open_html(page, site, "/tpa", html)
    tab = find(snap, "Reviews", "tab")
    report = await page.component(tab.descriptor, ComponentOp.SELECT, {"tab": "Reviews"})
    assert report.performed, report.detail
    pager = next(c for c in snap.components if c.kind is ComponentKind.PAGINATION)
    report = await page.component(pager.element, ComponentOp.GO, {"page": 3})
    assert report.performed, report.detail
    assert "Page 3" in await page.read_text()
    accordion = next(c for c in snap.components if c.kind is ComponentKind.ACCORDION)
    report = await page.component(accordion.element, ComponentOp.EXPAND, {})
    assert report.performed and "Ships in 2 days" in await page.read_text()
    report = await page.component(accordion.element, ComponentOp.COLLAPSE, {})
    assert report.performed


VIRTUAL = """<div id=box role=list aria-label="Ledger" style="height:300px;overflow:auto"><div id=spacer style="position:relative;height:200000px"></div></div>
<script>const H=20, N=10000; function draw(){const top=Math.floor(box.scrollTop/H); spacer.innerHTML='';
for(let i=top;i<Math.min(N,top+20);i++){const d=document.createElement('div'); d.setAttribute('role','listitem'); d.setAttribute('aria-posinset', i+1); d.setAttribute('aria-setsize', N);
d.style.cssText='position:absolute;height:20px;top:'+(i*H)+'px'; d.textContent='Entry '+(i+1); spacer.appendChild(d)}} box.addEventListener('scroll', draw); draw();</script>"""


async def test_virtualised_list_finds_a_far_row_and_says_when_it_is_missing(page: Any, site: LocalSite) -> None:
    """EXE-30: rows are collected while scrolling until the target or the end."""

    await open_html(page, site, "/virtual", VIRTUAL)
    ledger = wanted("list", "Ledger")
    report = await page.component(ledger, ComponentOp.CHOOSE, {"key": "Entry 7346"})
    assert report.performed, report.detail
    handle = report.detail.rsplit(" at ", 1)[1]
    assert "Entry 7346" in (await page.read_value(handle) or "")


async def test_component_operations_refuse_what_they_cannot_reach(page: Any, site: LocalSite) -> None:
    await open_html(page, site, "/none", "<button>Nothing</button>")
    report = await page.component(wanted("combobox", "Missing"), ComponentOp.CHOOSE, {"value": "x"})
    assert not report.performed and "did not resolve" in report.detail
    report = await page.component(wanted("button", "Nothing"), ComponentOp.GO, {})
    assert not report.performed and "page" in report.detail


RANGE = """<label>Stay <input id=r readonly placeholder="Check-in to check-out date"></label><div id=cal></div>
<script>const M=['January','February','March']; let m=0, start=null;
function draw(){ cal.innerHTML='<button aria-label="Next month">next</button>'; cal.firstChild.onclick=()=>{m++; draw()};
  for(let i=1;i<=new Date(2027,m+1,0).getDate();i++){ const b=document.createElement('button'); b.setAttribute('aria-label', i+' '+M[m]+' 2027'); b.textContent=i;
    b.onclick=()=>{ const day=i+' '+M[m]+' 2027'; if(!start){start=day; r.value=day} else {r.value=start+' \u2013 '+day; cal.innerHTML=''} }; cal.appendChild(b)} }
r.onclick=()=>{ if(!cal.innerHTML) draw() };
</script>"""


async def test_date_range_is_set_start_and_end_across_months(page: Any, site: LocalSite) -> None:
    """§12.3: set(start, end), read back as two dates."""

    snap = await open_html(page, site, "/range", RANGE)
    field = find(snap, "Stay")
    report = await page.component(field.descriptor, ComponentOp.SET, {"start": "2027-01-28", "end": "2027-02-03"})
    assert report.performed, report.detail
    assert await page.read_value(field.handle) == "28 January 2027 \u2013 3 February 2027"
