"""L2 pattern drivers: reach the effect through the component, then read it back (§12.3, §14.4.2).

One driver per pattern, not per site. Each acts with trusted input (or the
native value setter where typing writes nonsense), never takes "the first"
option, and reports what the component holds afterwards. Sliders are built;
carousels, swipes and drag are after-build (§14.4.2) and refused. A chips field
gets the requested values added; chips it already holds are not removed.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from datetime import date, datetime, time
from typing import TYPE_CHECKING, Any

from ..ports import ActReport
from ..schema import ComponentOp, ElementDescriptor, constants
from . import config, matching, settle
from .frames import Frame, PageGone
from .verbs import (Refused, actionable, click_at, click_ref, live, pick_option, point_for, report, secret_text,
                    type_into)

if TYPE_CHECKING:
    from .page import HydraPage

Outcome = tuple[bool, str]

_DATE_FORMATS = ("%Y-%m-%d", "%d %B %Y", "%B %d, %Y", "%d %b %Y", "%b %d, %Y", "%a, %d %b %Y", "%A, %d %B %Y",
                 "%A, %B %d, %Y", "%a, %b %d, %Y", "%d/%m/%Y", "%m/%d/%Y", "%d.%m.%Y", "%d-%m-%Y")


_NATIVE_DATES = frozenset({"date", "datetime-local", "month", "week", "time"})
# A text field's stated format, as it says it in its placeholder or label.
_HINT_FORMATS = {"dd/mm/yyyy": "%d/%m/%Y", "mm/dd/yyyy": "%m/%d/%Y", "yyyy-mm-dd": "%Y-%m-%d",
                 "dd.mm.yyyy": "%d.%m.%Y", "tt.mm.jjjj": "%d.%m.%Y", "dd-mm-yyyy": "%d-%m-%Y",
                 "mm-dd-yyyy": "%m-%d-%Y", "yyyy/mm/dd": "%Y/%m/%d", "jj/mm/aaaa": "%d/%m/%Y"}
_RANGE_SPLIT = re.compile(r"\s+(?:\u2013|\u2014|to|-)\s+|\s*(?:\u2013|\u2014)\s*")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DATE_HINT = re.compile(r"date|check.?in|check.?out|depart|return|arriv", re.I)


def parse_dates(text: str) -> set[str]:
    """Every ISO date ``text`` could mean (01/02 is ambiguous and yields both)."""

    found = set()
    cleaned = " ".join(text.split()).replace("Sept ", "Sep ")
    for form in _DATE_FORMATS:
        try:
            found.add(datetime.strptime(cleaned, form).date().isoformat())
        except ValueError:
            continue
    found.update(re.findall(r"\b\d{4}-\d{2}-\d{2}\b", cleaned))
    return found


def _need(args: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if args.get(name) is not None:
            return args[name]
    raise Refused(f"this operation needs {' or '.join(names)}")


async def _settled(page: HydraPage, seconds: float = 1.0) -> None:
    await settle.quiet(page, asyncio.get_running_loop().time() + seconds)


async def _resolve(page: HydraPage, element: ElementDescriptor) -> tuple[Frame, str, dict[str, Any], str]:
    found = await page.resolve(element)
    if found.handle is None:
        raise Refused(f"the component did not resolve (best {found.score:.2f}, margin {found.margin:.2f})")
    frame, ref, state = await live(page, found.handle, element)
    return frame, ref, state, found.handle


# -- select, radio, checkbox, multi-select ----------------------------------------------


async def choose_in_select(page: HydraPage, frame: Frame, ref: str, wanted: list[str], *, keep: bool) -> Outcome:
    options = await page.frames.call(frame, "optionList", ref)
    if options is None:
        raise Refused("not a native select")
    labels, values = [o["label"] for o in options], [o["value"] for o in options]
    picks = []
    for want in wanted:
        index = pick_option(labels, values, want)
        if index is None:
            raise Refused(f"no single option means {want!r}; offered: {labels[:12]}")
        if options[index]["disabled"]:
            raise Refused(f"the option {labels[index]!r} is disabled")
        picks.append(index)
    if keep:  # choosing one option of a multiple select adds it; it never unchooses the others
        raw = await page.frames.call(frame, "describeRef", ref)
        if raw and raw["s"].get("multiple"):
            picks += [i for i, o in enumerate(options) if o["selected"]]
    selected = await page.frames.call(frame, "selectOptions", ref, sorted(set(picks)))
    ok = selected is not None and all(labels[i] in selected for i in picks)
    return ok, f"selected {selected}"


async def set_checked(page: HydraPage, frame: Frame, ref: str, role: str, desired: bool) -> Outcome:
    raw = await page.frames.call(frame, "describeRef", ref)
    if raw is None:
        raise Refused("the control was removed")
    if raw["s"].get("checked") == desired:  # clicking would undo it
        return True, "already " + ("checked" if desired else "unchecked")
    if role == "radio" and not desired:
        raise Refused("a radio is cleared by choosing another one")
    if not await click_ref(page, frame, ref):
        raise Refused("the control could not be clicked")
    raw = await page.frames.call(frame, "describeRef", ref)
    checked = raw["s"].get("checked") if raw else None
    return checked == desired, f"checked is {checked}"


async def _group(page: HydraPage, frame: Frame, ref: str, wanted: list[str], *, single: bool) -> Outcome:
    boxes = await page.frames.call(frame, "group", ref)
    if not boxes:
        raise Refused("no radios or checkboxes here")
    names = [b["name"] for b in boxes]
    picks = set()
    for want in wanted:
        index = pick_option(names, [None] * len(names), want)
        if index is None:
            raise Refused(f"no single control means {want!r}; offered: {names[:12]}")
        picks.add(index)
    for index, box in enumerate(boxes):
        desired = index in picks
        if box["radio"] and not desired:
            continue
        if box["checked"] != desired and not await click_ref(page, frame, box["ref"]):
            raise Refused(f"could not click {box['name']!r}")
    after = await page.frames.call(frame, "group", ref) or []
    checked = {b["name"] for b in after if b["checked"]}
    expected = {names[i] for i in picks}
    ok = expected <= checked if single else checked == expected
    return ok, f"checked {sorted(checked)}"


# -- typeahead and combobox ----------------------------------------------------------


async def _stable_options(page: HydraPage, frame: Frame, ref: str, timeout: float = 2.0) -> list[dict[str, Any]]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    previous: list[str] | None = None
    options: list[dict[str, Any]] = []
    while loop.time() < deadline:
        await asyncio.sleep(0.08)
        options = await page.frames.call(frame, "popupOptions", ref) or []
        names = [o["name"] for o in options]
        if names and names == previous and not page.capture.busy(page.mark_seq):
            break
        previous = names
    return options


def _committed(field: str, option: str, typed: str) -> bool:
    """Did the field take the option, not just keep the typed query?"""

    held, chosen = matching.fold(field), matching.fold(option)
    if not held or (held == matching.fold(typed) and chosen != held):
        return False
    code = re.search(r"\(([A-Z0-9]{2,6})\)", option)
    return held in chosen or chosen in held or bool(code and code.group(1) in field) \
        or set(held.split()) <= set(chosen.split())


async def _offer(page: HydraPage, frame: Frame, ref: str,
                 wanted: str) -> tuple[dict[str, Any] | None, list[str]]:
    """Type the distinctive part (then the whole value) until one offered option means it."""

    head = " ".join(re.sub(r"\([^)]*\)", " ", wanted).split())
    first = head.split()[0] if head else wanted
    queries = [first if len(first) >= 3 else head[:4] or wanted, wanted]
    offered: list[str] = []
    for query in dict.fromkeys(queries):
        await page.frames.call(frame, "focus", ref, True)
        await page.pw.keyboard.press("Backspace")
        await page.pw.keyboard.type(query, delay=config.KEY_DELAY_MS)
        options = await _stable_options(page, frame, ref)
        offered = [o["name"] for o in options]
        index = pick_option(offered, [o["value"] for o in options], wanted)
        if index is not None:
            return {**options[index], "query": query}, offered
    return None, offered


async def typeahead(page: HydraPage, frame: Frame, ref: str, state: dict[str, Any], wanted: str, *,
                    free_text: bool = False) -> Outcome:
    """Type the distinctive part, wait for the list, pick the matching option, check what is held."""

    raw = await page.frames.call(frame, "describeRef", ref)
    role = raw["d"]["role"] if raw else ""
    if state.get("editable"):
        x, y = await point_for(page, frame, ref)
        await click_at(page, x, y)
    else:  # a custom listbox button: open it, then pick
        x, y = await point_for(page, frame, ref)
        await click_at(page, x, y)
        options = await _stable_options(page, frame, ref)
        index = pick_option([o["name"] for o in options], [o["value"] for o in options], wanted)
        if index is None:
            raise Refused(f"no single option means {wanted!r}; offered: {[o['name'] for o in options][:8]}")
        if not await click_ref(page, frame, options[index]["ref"]):
            raise Refused("the option could not be clicked")
        await asyncio.sleep(config.ACT_GRACE_S)
        held = await page.frames.call(frame, "read", ref) or ""
        return _committed(held, options[index]["name"], ""), f"chose {options[index]['name']!r}; it shows {held!r}"
    option, offered = await _offer(page, frame, ref, wanted)
    if option is not None:
        if option["datalist"]:
            await page.frames.call(frame, "setValue", ref, option["value"] or option["name"])
        elif not await click_ref(page, frame, option["ref"]):
            raise Refused(f"the option {option['name']!r} could not be clicked")
        await asyncio.sleep(config.ACT_GRACE_S)
        held = await page.frames.call(frame, "read", ref) or ""
        ok = _committed(held, option["value"] if option["datalist"] else option["name"], option["query"])
        return ok, f"chose {option['name']!r}; the field holds {held!r}"
    if not offered and free_text and not state.get("popup") and role not in ("combobox", "listbox"):
        ok, detail = await type_into(page, frame, ref, state, wanted, False)
        return ok, f"no options were offered; {detail}"
    return False, f"no single option means {wanted!r}; offered: {offered[:8]}"


# -- dates and sliders -------------------------------------------------------------------


async def _calendar(page: HydraPage, frame: Frame, previous: list[str] | None = None,
                    timeout: float = 1.5) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        found = await page.frames.call(frame, "calendar")
        if found["days"] and found["months"] != previous:
            return found
        if loop.time() >= deadline:
            return found
        await asyncio.sleep(0.05)


async def _pick_day(page: HydraPage, frame: Frame, ref: str, iso: str) -> str:
    calendar = await page.frames.call(frame, "calendar")
    if not calendar["days"]:
        x, y = await point_for(page, frame, ref)
        await click_at(page, x, y)
        calendar = await _calendar(page, frame)
    for _ in range(36):
        cell = next((d for d in calendar["days"] if d["date"] == iso), None)
        if cell is not None:
            if cell["disabled"]:
                raise Refused(f"{iso} is not offered (the day is disabled)")
            if not await click_ref(page, frame, cell["ref"]):
                raise Refused(f"the day {iso} could not be clicked")
            return str(cell["label"])
        months = calendar["months"]
        if not months:
            raise Refused("no calendar opened")
        button = calendar["prev"] if iso[:7] < months[0] else calendar["next"] if iso[:7] > months[-1] else None
        if button is None:
            raise Refused(f"the calendar cannot show {iso[:7]} (shows {months[0]} to {months[-1]})")
        if not await click_ref(page, frame, button):
            raise Refused("the month button could not be clicked")
        calendar = await _calendar(page, frame, previous=months)
    raise Refused(f"{iso} is more than three years away")


def native_value(kind: str, value: str) -> str:
    """What a native ``date``, ``month``, ``week``, ``time`` or ``datetime-local`` input holds."""

    try:
        if kind == "month" and re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value):
            return value
        if kind == "week" and re.fullmatch(r"\d{4}-W\d{2}", value):
            return value
        if kind == "time":
            moment = time.fromisoformat(value)
            return moment.isoformat(timespec="seconds" if moment.second else "minutes")
        if kind == "datetime-local":
            if "T" not in value and " " not in value:
                raise ValueError("a date and a time are needed")
            stamp = datetime.fromisoformat(value)
            return stamp.isoformat(timespec="seconds" if stamp.second else "minutes")
        day = date.fromisoformat(value)
    except ValueError as error:
        raise Refused(f"a {kind} field takes ISO values, not {value!r}: {error}") from None
    if kind == "month":
        return day.strftime("%Y-%m")
    if kind == "week":
        year, week, _ = day.isocalendar()
        return f"{year}-W{week:02d}"
    return day.isoformat()


def _hint_format(*texts: str | None) -> str | None:
    for text in texts:
        low = (text or "").casefold()
        for hint, form in _HINT_FORMATS.items():
            if hint in low:
                return form
    return None


async def set_date(page: HydraPage, frame: Frame, ref: str, state: dict[str, Any],
                   args: Mapping[str, Any], *, label: str = "") -> Outcome:
    ranged = bool(args.get("start") and args.get("end"))
    values = [args["start"], args["end"]] if ranged else [_need(args, "value", "date")]
    kind = str(state.get("type") or "")
    if kind in _NATIVE_DATES:
        if ranged:
            raise Refused("this field holds one value")
        return await type_into(page, frame, ref, state, native_value(kind, str(values[0])), False)
    try:
        isos = [date.fromisoformat(str(v)).isoformat() for v in values]
    except ValueError as error:
        raise Refused(f"dates are ISO YYYY-MM-DD: {error}") from None
    labels = []
    try:
        for iso in isos:
            labels.append(await _pick_day(page, frame, ref, iso))
    except Refused as why:
        form = _hint_format(state.get("placeholder"), label)
        if "no calendar" not in str(why) or ranged or state.get("readonly") or not form:
            raise
        typed = date.fromisoformat(isos[0]).strftime(form)
        ok, detail = await type_into(page, frame, ref, state, typed, False)
        await page.pw.keyboard.press("Tab")  # many fields read the text when focus leaves
        await _settled(page)
        held = await page.frames.call(frame, "read", ref) or ""
        return ok and isos[0] in parse_dates(held), f"typed {typed!r} in the stated format; it holds {held!r}"
    await _settled(page)
    held = await page.frames.call(frame, "read", ref) or ""
    shown = parse_dates(held).union(*(parse_dates(part) for part in _RANGE_SPLIT.split(held)))
    ok = all(iso in shown or (label and label in held) for iso, label in zip(isos, labels, strict=True))
    return ok, f"the field holds {held!r}"


async def set_slider(page: HydraPage, frame: Frame, ref: str, state: dict[str, Any], target: float) -> Outcome:
    if state.get("type") == "range":
        return await type_into(page, frame, ref, state, f"{target:g}", False)

    async def current() -> float:
        value = await page.frames.call(frame, "read", ref)
        try:
            return float(value)
        except (TypeError, ValueError):
            raise Refused(f"the slider states no number: {value!r}") from None

    await page.frames.call(frame, "focus", ref, False)
    now, step = await current(), 0.0
    for _ in range(300):
        if now == target:
            return True, f"slider at {now:g}"
        key = "ArrowRight" if now < target else "ArrowLeft"
        if step and abs(target - now) >= 10 * step:
            key = "PageUp" if now < target else "PageDown"
        await page.pw.keyboard.press(key)
        after = await current()
        if after == now:
            break
        if key.startswith("Arrow"):
            step = abs(after - now)
            if (now < target < after) or (after < target < now):
                await page.pw.keyboard.press("ArrowLeft" if key == "ArrowRight" else "ArrowRight")
                break
        now = after
    return False, f"slider stopped at {await current():g}, not {target:g}"


# -- tables, tabs, pagination, expanders, long lists ------------------------------------


def _decimal_mark(cells: list[str]) -> str:
    """The column's decimal separator: "1,200.50" and "1.200,50" read the same way."""

    numbers = [re.sub(r"[^\d.,]", "", c) for c in cells]
    for number in numbers:
        if "," in number and "." in number:
            return "," if number.rfind(",") > number.rfind(".") else "."
    if any(re.search(r"^\d+,\d{1,2}$", n) for n in numbers):
        return ","
    return "."


def _sort_key(cell: str, decimal: str = ".") -> tuple[int, float, str]:
    dates = parse_dates(cell)
    if len(dates) == 1:
        return (0, float(date.fromisoformat(next(iter(dates))).toordinal()), "")
    number = re.sub(r"[^\d.,\-]", "", cell.replace("\u2212", "-"))
    number = number.replace("." if decimal == "," else ",", "").replace(decimal, ".")
    if number and re.search(r"\d", cell) and len(re.sub(r"[\d\s.,'\-+%\u2212]|[A-Z]{3}|[$\u20ac\u00a3\u00a5]", "", cell)) <= 2:
        try:
            return (1, float(number), "")
        except ValueError:
            pass
    return (2, 0.0, cell.casefold())


def is_sorted(cells: list[str], order: str) -> bool:
    decimal = _decimal_mark(cells)
    keys = [_sort_key(c, decimal) for c in cells if c.strip()]
    return keys == sorted(keys, reverse=order.startswith("desc"))


async def _sort(page: HydraPage, element: ElementDescriptor, args: Mapping[str, Any]) -> Outcome:
    column = str(_need(args, "column"))
    order = str(args.get("order") or "ascending").lower()
    order = "descending" if order.startswith("desc") else "ascending"
    cells: list[str] = []
    for attempt in range(3):
        frame, ref, _, _ = await _resolve(page, element)
        head = await page.frames.call(frame, "header", ref, column)
        if not head or "ref" not in head:
            raise Refused(f"no column {column!r}; columns: {head and head.get('columns')}")
        data = await page.frames.call(frame, "table", ref)
        cells = [row[head["index"]] for row in data["rows"] if head["index"] < len(row)]
        if head["sort"] == order or (head["sort"] is None and len(cells) > 1 and is_sorted(cells, order)):
            return True, f"sorted by {column} {order}"
        if attempt == 2 or not await click_ref(page, frame, head["ref"]):
            break
        await _settled(page)
    return False, f"not sorted by {column} {order}; it shows {cells[:5]}"


async def _filter(page: HydraPage, element: ElementDescriptor, args: Mapping[str, Any]) -> Outcome:
    value = str(_need(args, "value"))
    column = args.get("column")
    frame, ref, _, _ = await _resolve(page, element)
    field = await page.frames.call(frame, "filterInput", ref, column)
    if not field:
        raise Refused("this table has no filter field")
    raw = await page.frames.call(frame, "describeRef", field["ref"])
    if raw["s"].get("tag") == "select":
        await choose_in_select(page, frame, field["ref"], [value], keep=False)
    else:
        await type_into(page, frame, field["ref"], raw["s"], value, False)
    await _settled(page, constants.SETTLE_BUDGET_S)
    frame, ref, _, _ = await _resolve(page, element)
    data = await page.frames.call(frame, "table", ref)
    columns = [matching.fold(c) for c in data["columns"] or []]
    index = columns.index(matching.fold(column)) if column and matching.fold(column) in columns else None
    rows = [r for r in data["rows"] if any(c.strip() for c in r)]
    want = value.casefold()
    bad = [r for r in rows if want not in (r[index] if index is not None else " ".join(r)).casefold()]
    return not bad, f"{len(rows)} rows; {len(bad)} without {value!r}"


async def _tab(page: HydraPage, frame: Frame, ref: str, wanted: str) -> Outcome:
    tabs = await page.frames.call(frame, "tabs", ref)
    if not tabs:
        raise Refused("no tabs here")
    index = pick_option([t["name"] for t in tabs], [None] * len(tabs), wanted)
    if index is None:
        raise Refused(f"no tab {wanted!r}; tabs: {[t['name'] for t in tabs]}")
    if not tabs[index]["selected"] and not await click_ref(page, frame, tabs[index]["ref"]):
        raise Refused("the tab could not be clicked")
    await _settled(page)
    after = await page.frames.call(frame, "tabs", tabs[index]["ref"]) or []
    ok = any(t["selected"] and t["name"] == tabs[index]["name"] for t in after)
    return ok, f"selected tab {tabs[index]['name']!r}" if ok else "the tab did not become selected"


async def _go(page: HydraPage, element: ElementDescriptor, target: int) -> Outcome:
    for _ in range(constants.PAGINATION_MAX_PAGES + 1):
        frame, ref, _, _ = await _resolve(page, element)
        controls = await page.frames.call(frame, "pager", ref) or []
        current = next((c for c in controls if c["current"]), None)
        number = int(current["name"]) if current and current["name"].isdigit() else None
        if number == target:
            return True, f"on page {target}"
        direct = next((c for c in controls if c["name"] == str(target) and not c["disabled"]), None)
        forward = number is None or target > number
        word = r"next|\u203a|\u00bb|>|suivant|weiter|siguiente" if forward else r"prev|\u2039|\u00ab|<|back"
        step = direct or next((c for c in controls if not c["disabled"] and (
            (forward and c["rel"] == "next") or (not forward and c["rel"] == "prev")
            or re.search(word, c["name"], re.I))), None)
        if step is None:
            return False, f"page {target} is not offered (on {number})"
        if not await click_ref(page, frame, step["ref"]):
            raise Refused("the page control could not be clicked")
        await _settled(page, constants.SETTLE_BUDGET_S)
    return False, f"page {target} not reached within {constants.PAGINATION_MAX_PAGES} steps"


async def _expand(page: HydraPage, element: ElementDescriptor, path: list[str], expand: bool) -> Outcome:
    names: list[str | None] = [*path] or [None]
    for name in names:
        frame, ref, _, _ = await _resolve(page, element)
        found = await page.frames.call(frame, "expander", ref, name)
        if not found:
            raise Refused(f"nothing expandable named {name!r}")
        if found["expanded"] != expand:
            if not await click_ref(page, frame, found["ref"]):
                raise Refused("the toggle could not be clicked")
            await _settled(page)
            frame, ref, _, _ = await _resolve(page, element)
            found = await page.frames.call(frame, "expander", ref, name)
            if not found or found["expanded"] != expand:
                return False, f"{name or 'it'} did not {'expand' if expand else 'collapse'}"
    return True, "expanded" if expand else "collapsed"


async def _find_row(page: HydraPage, frame: Frame, ref: str, key: str) -> Outcome:
    """Long or virtualised list: jump by position where rows state one, else page down."""

    pattern = re.compile(rf"(?<!\w){re.escape(key)}(?!\w)", re.I)
    digits = re.findall(r"\d+", key)
    number = int(digits[-1]) if digits else None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + constants.SCROLL_MAX_S
    bottom = 0
    for round_ in range(constants.SCROLL_MAX_ROUNDS):
        info = await page.frames.call(frame, "listRows", ref)
        if info is None:
            raise Refused("not a list")
        row = next((r for r in info["rows"] if pattern.search(r["text"])), None)
        if row is not None:
            await page.frames.call(frame, "reveal", row["ref"], "center")
            await _settled(page, 1.0)  # scrolling a windowed list re-creates its rows
            fresh = await page.frames.call(frame, "listRows", ref) or {"rows": []}
            row = next((r for r in fresh["rows"] if pattern.search(r["text"])), row)
            raw = await page.frames.call(frame, "describeRef", row["ref"])
            descriptor = page.descriptor(frame, raw["d"]) if raw else None
            handle = page.register(frame, row["ref"], descriptor) if descriptor else None
            return True, f"found {row['text']!r}" + (f" at {handle}" if handle else "")
        if loop.time() >= deadline:
            break
        if info["loading"]:
            await asyncio.sleep(0.1)
            continue
        positions = [r["posinset"] for r in info["rows"] if r["posinset"]]
        heights = [r["offset"] for r in info["rows"] if r["offset"]]
        if number and positions and heights and round_ < 8:
            target = info["top"] + (number - positions[0]) * (sum(heights) / len(heights))
            await page.frames.call(frame, "scroll", ref, max(0, target))
        else:
            moved = await page.frames.call(frame, "scroll", ref, None)
            bottom = 0 if moved["moved"] else bottom + 1
            if bottom >= 2:
                return False, f"{key!r} is not in the list (read to the end)"
        await asyncio.sleep(0.05)
        await _settled(page, 1.0)
    return False, f"{key!r} not found within {constants.SCROLL_MAX_ROUNDS} scrolls"


# -- multi-selects and chips -----------------------------------------------------------------


async def _multi(page: HydraPage, element: ElementDescriptor, wanted: list[str]) -> Outcome:
    """A custom multi-select gets exactly the set; a chips field gets each value added."""

    frame, ref, _, _ = await _resolve(page, element)
    found = await page.frames.call(frame, "listboxOptions", ref)
    opened = False
    if not (found and found["options"]):
        x, y = await point_for(page, frame, ref)
        await click_at(page, x, y)
        opened = True
        await _settled(page)
        found = await page.frames.call(frame, "listboxOptions", ref)
    if found and found["multi"] and found["options"]:
        outcome = await _toggle_options(page, frame, ref, found["options"], wanted)
        if opened:
            await page.pw.keyboard.press("Escape")
        return outcome
    if opened:
        await page.pw.keyboard.press("Escape")
    return await _chips(page, element, wanted)


async def _toggle_options(page: HydraPage, frame: Frame, ref: str, options: list[dict[str, Any]],
                          wanted: list[str]) -> Outcome:
    names = [o["name"] for o in options]
    picks = set()
    for want in wanted:
        index = pick_option(names, [o["value"] for o in options], want)
        if index is None:
            raise Refused(f"no single option means {want!r}; offered: {names[:12]}")
        picks.add(names[index])
    for _ in range(len(options) + len(picks)):
        current = (await page.frames.call(frame, "listboxOptions", ref) or {}).get("options", options)
        wrong = next((o for o in current if o["selected"] != (o["name"] in picks)), None)
        if wrong is None:
            break
        if not await click_ref(page, frame, wrong["ref"]):
            raise Refused(f"the option {wrong['name']!r} could not be clicked")
        await _settled(page)
    after = (await page.frames.call(frame, "listboxOptions", ref) or {}).get("options", [])
    selected = {o["name"] for o in after if o["selected"]}
    return selected == picks, f"selected {sorted(selected)}"


async def _chips(page: HydraPage, element: ElementDescriptor, wanted: list[str]) -> Outcome:
    for value in wanted:
        frame, ref, state, _ = await _resolve(page, element)
        if matching.fold(value) in matching.fold(await page.frames.call(frame, "aroundText", ref)):
            continue
        option, offered = await _offer(page, frame, ref, value)
        if option is None:
            return False, f"no single option means {value!r}; offered: {offered[:8]}"
        if not await click_ref(page, frame, option["ref"]):
            raise Refused(f"the option {option['name']!r} could not be clicked")
        await _settled(page)
        if matching.fold(option["name"]) not in matching.fold(await page.frames.call(frame, "aroundText", ref)):
            return False, f"{option['name']!r} did not become a chip"
    frame, ref, _, _ = await _resolve(page, element)
    around = await page.frames.call(frame, "aroundText", ref)
    missing = [w for w in wanted if matching.fold(w) not in matching.fold(around)]
    return not missing, f"missing {missing}" if missing else f"holds {around[:200]!r}"


# -- dispatch -------------------------------------------------------------------------------


async def _run(page: HydraPage, element: ElementDescriptor, op: ComponentOp, args: Mapping[str, Any]) -> Outcome:
    frame, ref, state, _ = await _resolve(page, element)
    actionable(state, need_enabled=op is not ComponentOp.GO)
    tag, kind, role = state.get("tag"), state.get("type"), element.role
    await page.mark(op.value)
    await page.remember_before()
    if op is ComponentOp.SORT:
        return await _sort(page, element, args)
    if op is ComponentOp.FILTER:
        return await _filter(page, element, args)
    if op is ComponentOp.GO:
        return await _go(page, element, int(_need(args, "page")))
    if op in (ComponentOp.EXPAND, ComponentOp.COLLAPSE):
        path = args.get("path") or ([args["value"]] if args.get("value") else [])
        return await _expand(page, element, [str(p) for p in path], op is ComponentOp.EXPAND)
    if role in ("tablist", "tab"):
        return await _tab(page, frame, ref, str(_need(args, "tab", "value")))
    if tag == "select":
        wanted = args.get("values") if args.get("values") is not None else [_need(args, "value")]
        if not isinstance(wanted, (list, tuple)):
            wanted = [wanted]
        return await choose_in_select(page, frame, ref, [str(v) for v in wanted], keep=False)
    if role == "slider" or kind == "range":
        return await set_slider(page, frame, ref, state, float(_need(args, "value")))
    if kind in _NATIVE_DATES or (op is ComponentOp.SET and (
            args.get("start") or args.get("date") or (tag == "input" and _is_date_field(element, state, args)))):
        return await set_date(page, frame, ref, state, args, label=element.name or "")
    if role in ("radiogroup", "group", "radio") or (role == "checkbox" and args.get("values") is not None):
        if args.get("values") is not None:
            return await _group(page, frame, ref, [str(v) for v in args["values"]], single=False)
        return await _group(page, frame, ref, [str(_need(args, "value"))], single=True)
    if role in ("checkbox", "switch"):
        desired = _need(args, "value")
        return await set_checked(page, frame, ref, role, desired if isinstance(desired, bool)
                                 else str(desired).casefold() not in ("false", "0", "no", "off"))
    if role == "list" or (role == "listbox" and args.get("key") is not None):
        return await _find_row(page, frame, ref, str(_need(args, "key", "value")))
    if args.get("values") is not None:
        values = args["values"] if isinstance(args["values"], (list, tuple)) else [args["values"]]
        return await _multi(page, element, [str(v) for v in values])
    text, secret = secret_text(_need(args, "value"))
    if secret:
        raise Refused("secrets are typed by the type verb, into secret fields")
    return await typeahead(page, frame, ref, state, text, free_text=op is ComponentOp.SET)


def _is_date_field(element: ElementDescriptor, state: dict[str, Any], args: Mapping[str, Any]) -> bool:
    """A read-only picker, or a text field that says it takes a date, given an ISO date."""

    label = " ".join([element.name or "", *element.attrs.values()])
    iso = bool(_ISO_DATE.fullmatch(str(args.get("value"))))
    if state.get("readonly"):
        return bool(_DATE_HINT.search(label)) or iso
    return iso and bool(_hint_format(state.get("placeholder"), element.name))


async def run(page: HydraPage, element: ElementDescriptor, op: ComponentOp, args: Mapping[str, Any]) -> ActReport:
    async def outcome() -> Outcome:
        try:
            return await _run(page, element, op, args)
        except PageGone:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise Refused(f"bad arguments for {op.value}: {error}") from None

    return await report(page, False, constants.STEP_TIMEOUT_S, outcome())
