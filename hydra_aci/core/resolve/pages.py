"""Typed read commands from a server-rendered site's own pages (§15.1.3, §14.6.3).

Why: most websites publish no interface, yet their HTML states one: a GET form is
a query with named inputs, links that differ in one place are a parameterised
read, and a table or a run of cards is a typed list. This compiles those over
plain HTTP, with no browser and no model: forms become one command each, link
families become ``list-`` and ``get-`` commands, pages with tables become reads.

Why it stays safe: only GETs, only the site itself, robots rules obeyed, no link
that looks like an action is followed, account and payment pages are read only in
a session the person signed in to for this run, a POST form is compiled (see
:mod:`.forms`) but never sent, and a page's words are only ever names and values.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit

from ..schema import (Capability, HttpBinding, Method, OperationVerb, OutputSchema, Param, QueryParam, Rung,
                      SideEffect, Source, SourcePolicy, Trust)
from .forms import Spot, form_drafts, post_forms, query_slots
from .htmlpage import (Family, Node, current_page, extract, family_of, has_headed_table, href_of, links_in,
                       list_family, main_area, next_link, pager_key, parse_html, plural, prose_of, singular, slug,
                       text_of)
from .net import Prober
from .read import visible_text
from .records import Draft
from .schemas import field_classes
from .walls import detect_wall, shell_reason

__all__ = ["PAGE_SPEC", "compile_pages", "compile_record_forms"]

PAGE_SPEC = "x-page"  # in an output schema: how the executor reads this command's page
MAX_PAGES_FETCHED = 12  # Table 39
_MAX_FAMILIES, _MAX_FORMS, _MAX_NAV = 4, 3, 4
_PROSE, _MAX_TEXT_PAGES = 60, 4  # characters of paragraphs that make a page worth reading; such reads per site
_MAX_OPTIONS = 60
_SAFE_VALUE = re.compile(r"^[\w .,:/+&'()-]{1,60}$")
# Pages exploring never opens: accounts, payments, settings, and words that act (§15.1.5).
_SKIP = frozenset("login log signin signup register logout signout account accounts profile settings preferences "
                  "password cart basket checkout payment payments pay billing invoice invoices order orders booking "
                  "bookings reservation reservations my unsubscribe subscribe newsletter delete remove cancel "
                  "cancellation admin wishlist contact feed rss api".split())
# Never opened, signed in or not: they change something or hand out a session.
_NEVER = frozenset("login log signin signup register logout signout password unsubscribe delete remove cancel "
                   "close deactivate disable enable activate reset confirm admin feed rss api".split())
_MAX_SIGNED_NAV = 8
_ACTS = frozenset("login signin register logout subscribe unsubscribe delete remove cancel pay order checkout".split())
_FILES = re.compile(r"\.(?:pdf|xml|json|png|jpe?g|gif|zip|csv|ics|txt|js|css)$", re.I)
_SEARCH_KEYS = frozenset("q query search s term keyword keywords text".split())
_GENERIC = frozenset("search results result find query index list show get browse filter check availability the a an "
                     "for of to your our and or go submit apply view all".split())
_END_WORDS = frozenset("to end return out checkout until dropoff".split())
_SORT_KEYS = frozenset("sort sortby sort_by order orderby order_by ordering".split())


@dataclass
class _Form:
    action: str
    fields: list[dict[str, Any]]
    fixed: list[tuple[str, str]]
    submit: str
    heading: str
    page: str

    @property
    def sorter(self) -> dict[str, Any] | None:
        if len(self.fields) != 1:
            return None
        only = self.fields[0]
        named = only["name"].lower() in _SORT_KEYS or "sort" in only["label"].lower()
        return only if only["type"] == "enum" and named else None


_ISO_DATE = re.compile(r"^\d{4}-\d\d-\d\d$")
_UNNAMED = re.compile(r"^(?:number|date|text|value|amount|price)(?:_\d+)?$")  # a figure with no label of its own


@dataclass
class _Compile:
    prober: Prober
    allowed: Callable[[str], Awaitable[bool]]
    today: date
    drafts: list[Draft] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)
    forms: dict[str, _Form] = field(default_factory=dict)
    fields: dict[str, dict[str, str]] = field(default_factory=dict)  # link family -> list fields seen
    words: list[str] = field(default_factory=list)  # sample search words, from the site's own lists
    fetched: int = 0
    skip: frozenset[str] = _SKIP  # words of pages left unread (see _followable)
    pages: dict[str, tuple[str, str]] = field(default_factory=dict)  # url -> what was read there
    spots: list[Spot] = field(default_factory=list)  # POST forms, and where they were found
    links: dict[str, str] = field(default_factory=dict)  # the site's navigation: url -> words
    listed: set[str] = field(default_factory=set)  # pages that hold lists
    families: dict[str, tuple[list[Family], str]] = field(default_factory=dict)  # records seen: links, noun

    async def get(self, url: str) -> tuple[str, str] | None:
        """``(final url, html)`` of one server-rendered page on this site, or ``None``."""

        if url in self.pages:
            return self.pages[url]
        if url in self.seen or self.fetched >= MAX_PAGES_FETCHED or self.prober.remaining() <= 0:
            return None
        self.seen.add(url)
        if not await self.allowed(url):
            self.problems.append(f"pages: robots rules disallow {urlsplit(url).path}")
            return None
        self.fetched += 1
        probe = await self.prober.get(url, accept="text/html,application/xhtml+xml")
        response = probe.response
        if response is None or not probe.ok or "html" not in probe.header("content-type").lower():
            return None
        html = response.body.decode("utf-8", errors="replace")
        visible = visible_text(html)
        if detect_wall(response.status, response.headers, visible_text=visible, html=html, url=url) is not None \
                or shell_reason(html, visible) is not None:
            return None
        self.pages[url] = found = (response.url or url, html)
        self.note(*found)
        return found

    def note(self, url: str, html: str) -> None:
        """A page's navigation and whether it lists records: where a write's result will show."""

        root = parse_html(html)
        for header in [n for n in root.walk() if n.tag in ("header", "nav")]:
            for anchor, link in links_in(header, url):
                self.links.setdefault(link, text_of(anchor)[:60])
        area = main_area(root)
        if any(n.tag == "li" or (n.tag == "td" and n.parent is not None) for n in area.walk()):
            self.listed.add(_literal(url))

    def posts(self, url: str, html: str) -> None:
        """The POST forms of a page that needs no record id to reach."""

        self.spots += [Spot(form, _literal(url)) for form in post_forms(html, url)]


def _followable(url: str, label: str = "", *, skip: frozenset[str] = _SKIP) -> bool:
    """A link exploring may open: not an action and not a file.

    ``skip`` are the words of pages left unread: account, payment and settings
    pages, unless the person signed in for this run or pointed at one.
    """

    from ..safety.effects import get_action

    parts = urlsplit(url)
    words = set(re.split(r"[^a-z]+", f"{parts.path} {label}".lower()))
    return not (words & skip or _FILES.search(parts.path) or get_action(url) is not None)


def _openable(family: Family, skip: frozenset[str] = _SKIP) -> bool:
    """A link of a family: the fixed part is judged as a page, the value only as an action.

    A title such as ``/article/court-order`` must not read as an order page.
    """

    from ..safety.effects import get_action

    return _followable(urljoin(family.url, family.prefix.split("?")[0]), skip=skip) and get_action(family.url) is None


def _safe(value: str) -> bool:
    """A value the model may see as an option: short, plain, and not a sentence."""

    return bool(_SAFE_VALUE.match(value)) and len(value.split()) <= 5


# -- forms ---------------------------------------------------------------------------------


def _label_of(root: Node, control: Node) -> str:
    wrapper = control.closest("label")
    if wrapper is not None and (text := text_of(wrapper)):
        return text[:60]
    identifier = control.attrs.get("id")
    if identifier:
        for node in root.walk():
            if node.tag == "label" and node.attrs.get("for") == identifier:
                return text_of(node, frozenset())[:60]
    return (control.attrs.get("aria-label") or control.attrs.get("placeholder") or "")[:60]


def _forms(root: Node, url: str) -> list[_Form]:
    """The page's GET forms with fields a person fills; anything that posts or takes a secret is left alone."""

    heading = next((text_of(n) for n in root.walk() if n.tag == "h1"), "")
    found = []
    for form in [n for n in root.walk() if n.tag == "form"]:
        if form.attrs.get("method", "get").strip().lower() not in ("", "get"):
            continue
        action = href_of(Node("a", {"href": form.attrs.get("action", "").strip() or urlsplit(url).path}), url)
        if not action or not _followable(action):
            continue
        fields: list[dict[str, Any]] = []
        fixed: list[tuple[str, str]] = []
        submit, unsafe = "", False
        radios: dict[str, list[str]] = {}
        for control in form.walk():
            name = control.attrs.get("name", "")
            kind = control.attrs.get("type", "").lower() or ("submit" if control.tag == "button" else "text")
            if control.tag == "button" or kind in ("submit", "button", "image", "reset"):
                submit = submit or text_of(control, frozenset()) or control.attrs.get("value", "")
                continue
            if control.tag not in ("input", "select", "textarea") or not name:
                continue
            if control.tag == "textarea" or kind in ("password", "file", "email", "tel") \
                    or re.search(r"csrf|token|password|secret", name, re.I):
                unsafe = True
                break
            label = _label_of(root, control)
            entry: dict[str, Any] = {"name": name, "label": label, "required": "required" in control.attrs,
                                     "default": control.attrs.get("value", "")}
            if control.tag == "select":
                options = [(o.attrs.get("value", text_of(o, frozenset())), text_of(o, frozenset()), "selected" in o.attrs)
                           for o in control.walk() if o.tag == "option"]
                options = [o for o in options[:_MAX_OPTIONS] if o[0] == "" or _safe(o[0])]
                values = [v for v, _, _ in options if v]
                if not values:
                    continue
                entry.update(type="enum", options=values, labels={v: t for v, t, _ in options if v and t != v},
                             required=len(values) == len(options),
                             default=next((v for v, _, chosen in options if chosen and v), values[0]))
                if options:
                    if label and text_of(control, frozenset()) and label.endswith(text_of(control, frozenset())):
                        entry["label"] = label[: -len(text_of(control, frozenset()))].strip()
            elif kind == "hidden":
                fixed.append((name, control.attrs.get("value", "")))
                continue
            elif kind in ("radio", "checkbox"):
                radios.setdefault(name, []).append(control.attrs.get("value", "on"))
                continue
            elif kind in ("date", "time", "number"):
                entry["type"] = kind
                entry.update({k: control.attrs.get(k, "") for k in ("min", "max")})
            else:
                entry["type"] = "text"
                entry["search"] = kind == "search" or name.lower() in _SEARCH_KEYS \
                    or "search" in f"{label} {control.attrs.get('placeholder', '')}".lower()
                entry["placeholder"] = control.attrs.get("placeholder", "")[:60]
            fields.append(entry)
        for name, values in radios.items():
            values = [v for v in values if _safe(v)]
            if values:
                fields.append({"name": name, "label": "", "required": False, "type": "enum", "options": values,
                               "labels": {}, "default": values[0]})
        acts = _ACTS & set(slug(submit, 60).split("_")) \
            or not _followable(f"{action.split('?')[0]}?{urlencode(fixed)}")  # "?action=delete" hides in a field
        if not unsafe and not acts and fields:
            found.append(_Form(action, fields, fixed, submit[:60], heading[:80], url))
    return found


def _sample(entry: dict[str, Any], run: _Compile) -> str:
    """A value that only serves to learn the shape of a form's results (never given to a person)."""

    kind = entry["type"]
    if kind == "enum":
        return str(entry["default"])
    if kind == "date":  # a range must end after it starts, whatever order the form lists it in
        later = 3 if _END_WORDS & set(slug(f"{entry['name']} {entry['label']}", 120).split("_")) else 0
        day = run.today + timedelta(days=30 + later)
        try:
            day = max(day, date.fromisoformat(entry.get("min", "")) + timedelta(days=later))
        except ValueError:
            pass
        return day.isoformat()
    if kind == "time":
        return "12:00"
    if kind == "number":
        return str(entry["default"] or entry.get("min") or 1)
    if entry.get("default"):
        return str(entry["default"])
    return run.words[0] if run.words else "a"


def _param(entry: dict[str, Any]) -> Param:
    kind = entry["type"]
    ty: dict[str, Any] = {"type": "string"}
    if kind == "enum":
        ty["enum"] = entry["options"]
    elif kind in ("date", "time"):
        ty["format"] = kind
    elif kind == "number":
        ty = {"type": "number"}
    note = entry["label"] or entry.get("placeholder", "")
    if entry.get("labels"):
        note = f"{note} ({'; '.join(f'{v} = {t}' for v, t in entry['labels'].items())})".strip()
    name = slug(entry["name"], 64) or "value"
    return Param(name=name, ty=ty, description=note[:200], required=entry["required"],
                 source_policy=SourcePolicy.PAGE_OPTION if kind == "enum" else SourcePolicy.GOAL,
                 maps_to=(QueryParam(key=entry["name"]),))


# -- output --------------------------------------------------------------------------------


def _types(records: list[dict[str, Any]]) -> dict[str, str]:
    found: dict[str, str] = {}
    for record in records:
        for name, value in record.items():
            kind = "boolean" if isinstance(value, bool) else "number" if isinstance(value, (int, float)) else "string"
            found[name] = kind if found.get(name, kind) == kind else "string"
    return found


def _list_output(fields: dict[str, str], keyed: dict[str, str], prefix: str | None) -> OutputSchema:
    item: dict[str, Any] = {"type": "object"}
    if fields:
        item["properties"] = {n: {"type": t} for n, t in fields.items()}
    properties: dict[str, Any] = {"items": {"type": "array", "items": item},
                                  **{n: {"type": t} for n, t in keyed.items()}}
    schema = {"type": "object", "properties": properties,
              PAGE_SPEC: {"kind": "list", "prefix": prefix, "entity": ""}}
    return OutputSchema(schema_=schema, source_paths=("$.items",), classes=field_classes(schema))


def _filters(fields: dict[str, str], *, sortable: bool) -> list[Param]:
    """Inputs the executor applies in code to the rows it read (§14.6.3): nothing is sent to the site."""

    numbers = [n for n, t in fields.items() if t == "number" and n not in ("id", "stock")]
    out: list[Param] = []
    if sortable and numbers:
        order = [f"{n}_{way}" for n in numbers for way in ("asc", "desc")]  # no direction is ever implied
        out.append(Param(name="sort", ty={"type": "string", "enum": order}, source_policy=SourcePolicy.PAGE_OPTION,
                         description="order every row by a field: _asc is lowest first, _desc highest first"))
    for n in numbers:
        if n in ("price", "total") or n.endswith(("ly", "_price", "_total")):
            out += [Param(name=f"{n}_{side}", ty={"type": "number"}, source_policy=SourcePolicy.GOAL,
                          description=f"keep only rows whose {n} is {side} this number")
                    for side in ("below", "above")]
    if any(t == "string" for t in fields.values()):
        out.append(Param(name="name_contains", ty={"type": "string"}, source_policy=SourcePolicy.GOAL,
                         description="keep only rows whose text has these words"))
    return out


def _draft(source: Source, name: str, verb: OperationVerb, entity: str, url: str, template: str,
           params: list[Param], output: OutputSchema, description: str) -> Draft:
    schema = dict(output.model_dump(mode="json", by_alias=True)["schema"])
    schema[PAGE_SPEC] = {**schema[PAGE_SPEC], "entity": singular(entity)}
    unique: dict[str, Param] = {}
    for param in params:
        unique.setdefault(param.name, param)
    return Draft(source=source, name=name[:64], verb=verb, entity=entity, side_effect=SideEffect.READ, location=url,
                 description=description, params=tuple(unique.values()),
                 output=output.evolve(schema_=schema),
                 binding=HttpBinding(method=Method.GET, url=template, headers={"Accept": "text/html"}),
                 trust=Trust.LEARNED, rung=Rung.L3, origins=(url,))


# -- the compile ---------------------------------------------------------------------------


def _families(root: Node, url: str, skip: frozenset[str] = _SKIP) -> dict[str, list[Family]]:
    """Link families in the page's main content, biggest first."""

    found: dict[str, dict[str, Family]] = {}
    for anchor, link in links_in(main_area(root), url, frozenset({"header", "nav", "footer"})):
        family = family_of(link)
        if family is not None and family.noun and _safe(family.value) and _openable(family, skip):
            found.setdefault(family.prefix, {}).setdefault(family.value, family)
    return {p: list(v.values()) for p, v in sorted(found.items(), key=lambda kv: -len(kv[1]))}


def _template(origin: str, prefix: str, name: str) -> str:
    return f"{_literal(urljoin(origin, prefix))}{{{name}}}"


def _title(root: Node) -> str:
    return next((text_of(n) for n in root.walk() if n.tag == "h1"), "")


def _note_words(run: _Compile, items: list[dict[str, Any]]) -> None:
    for item in items[:3]:
        run.words += [w for w in re.findall(r"[^\W\d]{4,}", str(item.get("name", "")))[:2]]


async def _detail_command(run: _Compile, prefix: str, links: list[Family]) -> None:
    if urlsplit(links[0].url).query and "?" not in prefix:  # the page depends on inputs the link carries
        return
    page = await run.get(links[0].url)
    if page is None:
        return
    url, html = page
    record = extract(html, url, {"kind": "detail"})
    if len(set(record) - {"name", "id", "description"}) < 1:
        return
    root = parse_html(html)
    for form in _forms(root, url):
        run.forms.setdefault(form.action, form)
    noun = singular(links[0].noun)
    fields = _types([record])
    schema = {"type": "object", "properties": {n: {"type": t} for n, t in fields.items()},
              PAGE_SPEC: {"kind": "detail", "entity": noun}}
    param = links[0].query_key or "id"
    name = slug(param, 64) or "id"
    run.drafts.append(_draft(
        Source.DOM, f"get_{noun}", OperationVerb.GET, noun, url, _template(url, prefix, name),
        [Param(name=name, ty={"type": "string"}, required=True, source_policy=SourcePolicy.PAGE_OPTION,
               description=f"which {noun}: the id of a row of the {noun} list",
               maps_to=(QueryParam(key=links[0].query_key),) if links[0].query_key else ())],
        OutputSchema(schema_=schema, source_paths=("$.name",) if "name" in fields else (),
                     classes=field_classes(schema)),
        f"All facts of one {noun}: {', '.join(fields)}"))


def _query(template: str, pairs: list[str]) -> str:
    return template + ("&" if "?" in template else "?") + "&".join(pairs) if pairs else template


def _literal(url: str) -> str:
    return url.replace("{", "%7B").replace("}", "%7D")


def _paging(root: Node, url: str) -> tuple[list[str], list[Param]]:
    key = pager_key(root, url)
    if key is None and next_link(root, url) is None:
        return [], []
    if key is None:  # only a "next" link: the executor follows it
        return [], []
    return [f"{quote(key)}={{page}}"], [Param(
        name="page", ty={"type": "integer", "minimum": 1}, source_policy=SourcePolicy.GOAL,
        description="one page only; leave out to read every page", maps_to=(QueryParam(key=key),))]


def _sort_of(run: _Compile, forms: list[_Form]) -> tuple[list[str], list[Param]]:
    """A list page's own sort control becomes the list command's input."""

    for form in forms:
        only = form.sorter
        if only is None:
            run.forms.setdefault(form.action, form)
            continue
        param = _param({**only, "required": False})
        return [f"{quote(only['name'])}={{{param.name}}}"], [param]
    return [], []


@dataclass(frozen=True)
class _Listing:
    items: list[dict[str, Any]]
    prefix: str | None
    keyed: dict[str, str]
    links: list[Family]  # the detail pages its rows point to


def _listing(url: str, html: str, prefix: str | None = None, skip: frozenset[str] = _SKIP) -> _Listing:
    items, common = list_family(html, url, prefix)
    data = extract(html, url, {"kind": "list", "prefix": common})
    keyed = _types([{k: v for k, v in data.items() if k not in ("items", "next")}])
    links: dict[str, Family] = {}
    if common:
        for _, link in links_in(main_area(parse_html(html)), url, frozenset({"header", "nav", "footer"})):
            family = family_of(link if "?" in common else link.split("?")[0])
            if family is not None and family.prefix == common and _openable(family, skip):
                links.setdefault(family.value, Family(common, family.value, link))
    return _Listing(data["items"] or items, common, keyed, list(links.values()))


def _is_list(listing: _Listing) -> bool:
    """Rows that state something beyond their own name and link."""

    widths = [len(set(item) - {"id", "currency"}) for item in listing.items]
    return bool(widths) and sum(widths) / len(widths) >= 2


def _list_command(run: _Compile, *, url: str, html: str, listing: _Listing, template: str, name: str,
                  entity: str, params: list[Param], queries: list[str], description: str) -> None:
    root = parse_html(html)
    sort_query, sort = _sort_of(run, _forms(root, url))
    page_query, page = _paging(root, url)
    fields = _types(listing.items)
    if listing.prefix:
        run.fields.setdefault(listing.prefix, {}).update(fields)
    filters = _filters(fields, sortable=not sort)
    described = f"{description}. Each row: {', '.join(fields)}" if fields else description
    run.drafts.append(_draft(Source.DOM, name, OperationVerb.LIST, entity, url,
                             _query(template, queries + sort_query + page_query),
                             params + sort + page + filters, _list_output(fields, listing.keyed, listing.prefix),
                             described))


async def _family_command(run: _Compile, prefix: str, links: list[Family], details: dict[str, list[Family]]) -> None:
    """One sample of a link family: a list page becomes ``list-``, a single record ``get-``."""

    if urlsplit(links[0].url).query and "?" not in prefix:
        return
    links = [link for link in links if await run.allowed(link.url)]  # never offer a disallowed value
    if not links:
        return
    page = await run.get(links[0].url)
    if page is None:
        return
    url, html = page
    listing = _listing(url, html, skip=run.skip)
    if not _is_list(listing) or listing.prefix == prefix:
        details.setdefault(prefix, links)
        return
    _note_words(run, listing.items)
    noun = links[0].noun
    item = singular(listing.links[0].noun) if listing.links else ""
    name, entity = (f"list_{plural(item)}", item) if item else (f"list_{noun}_items", f"{noun}_item")
    param = Param(name=slug(links[0].query_key or noun, 64), required=True, source_policy=SourcePolicy.PAGE_OPTION,
                  ty={"type": "string", "enum": [f.value for f in links[:_MAX_OPTIONS]]},
                  description=f"which {noun}",
                  maps_to=(QueryParam(key=links[0].query_key),) if links[0].query_key else ())
    _list_command(run, url=url, html=html, listing=listing, template=_template(url, prefix, param.name), name=name,
                  entity=entity, params=[param], queries=[],
                  description=f"List the {plural(item) if item else 'rows'} of one {noun}, every page")
    if listing.links and listing.prefix:
        details.setdefault(listing.prefix, listing.links)


def _single_list(run: _Compile, url: str, html: str, label: str, details: dict[str, list[Family]]) -> None:
    """A page whose main content is a list or table: a read without inputs."""

    listing = _listing(url, html, skip=run.skip)
    if not _is_list(listing) or len(listing.items) < 2 and not has_headed_table(html):
        return
    _note_words(run, listing.items)
    item = singular(listing.links[0].noun) if listing.links else ""
    noun = item or slug(label) or slug(_title(parse_html(html))) or "row"
    name = f"list_{plural(item)}" if item else f"list_{noun}"
    title = _title(parse_html(html)) or label
    keys = f"; also one value per row key: {', '.join(listing.keyed)}" if listing.keyed else ""
    _list_command(run, url=url, html=html, listing=listing, template=_literal(url), name=name, entity=singular(noun),
                  params=[], queries=[], description=f"Read the {title!r} page{keys}")
    if listing.links and listing.prefix:
        details.setdefault(listing.prefix, listing.links)


def _facts_page(run: _Compile, url: str, html: str, label: str) -> None:
    """A page of labelled figures or dates (a balance and its due date): a read without inputs."""

    record = extract(html, url, {"kind": "detail"})
    facts = {n: v for n, v in record.items() if n not in ("name", "id", "description", "currency")
             and not _UNNAMED.match(n)}
    if not any(isinstance(v, (int, float)) and not isinstance(v, bool) or _ISO_DATE.match(str(v))
               for v in facts.values()):
        return
    title = _title(parse_html(html)) or label
    noun = slug(label or title, 40) or "page"
    fields = _types([record])
    schema = {"type": "object", "properties": {n: {"type": t} for n, t in fields.items()},
              PAGE_SPEC: {"kind": "detail", "entity": noun}}
    run.drafts.append(_draft(
        Source.DOM, f"get_{noun}", OperationVerb.GET, noun, url, _literal(url), [],
        OutputSchema(schema_=schema, classes=field_classes(schema)),
        f"The figures on the {title!r} page: {', '.join(facts)}"))


def _page_reads(run: _Compile, url: str, html: str, label: str, details: dict[str, list[Family]]) -> None:
    """The reads one page offers without inputs: its list, else its figures, else its text."""

    before = len(run.drafts)
    _single_list(run, url, html, label, details)
    _facts_page(run, url, html, label)
    if len(run.drafts) == before and len(prose_of(html)) >= _PROSE:
        _text_page(run, url, html, label)


def _text_page(run: _Compile, url: str, html: str, label: str) -> None:
    """A page of prose (a policy, delivery terms): its text, for one value to be read out of it."""

    if sum(d.name.startswith("read_") for d in run.drafts) >= _MAX_TEXT_PAGES:
        return
    title = _title(parse_html(html)) or label
    noun = slug(label or title, 40) or "page"
    schema = {"type": "object", "properties": {"text": {"type": "string"}},
              PAGE_SPEC: {"kind": "text", "entity": noun}}
    run.drafts.append(_draft(
        Source.DOM, f"read_{noun}", OperationVerb.GET, noun, url, _literal(url), [],
        OutputSchema(schema_=schema, classes=field_classes(schema)), f"The text of the {title!r} page"))


def _name_lists(run: _Compile, url: str, html: str, families: Mapping[str, list[Family]]) -> None:
    """A page of record links that say only their names still tells which id a ``get-`` command takes."""

    listed = {d.output.schema_[PAGE_SPEC].get("prefix") for d in run.drafts
              if PAGE_SPEC in d.output.schema_}
    for prefix, links in families.items():
        if prefix in listed:
            continue
        listing = _listing(url, html, prefix, skip=run.skip)
        if len(listing.items) < 2 or not all("name" in i and "id" in i for i in listing.items):
            continue
        item = singular(links[0].noun)
        _list_command(run, url=url, html=html, listing=listing, template=_literal(url), name=f"list_{plural(item)}",
                      entity=item, params=[], queries=[],
                      description=f"The {plural(item)} on the {_title(parse_html(html)) or 'start'!r} page")


def _form_noun(form: _Form, listing: _Listing | None) -> str:
    segment = slug(urlsplit(form.action).path.rstrip("/").rsplit("/", 1)[-1].split(".")[0])
    if segment and segment not in _GENERIC:
        return segment
    for text in [*(f.get("placeholder", "") for f in form.fields), form.submit, form.heading]:
        words = [w for w in slug(text, 80).split("_") if w and w not in _GENERIC and not w.isdigit()]
        if words:
            return words[-1]
    return listing.links[0].noun if listing is not None and listing.links else "result"


async def _form_command(run: _Compile, form: _Form) -> None:
    """A GET form is one search command; one read with sample values shows what it returns."""

    searched = [f for f in form.fields if f.get("search")]
    if len(searched) == 1 and len(form.fields) == 1:  # a search box on its own is the query
        searched[0]["required"] = True
    params = [_param(f) for f in form.fields]
    queries = [urlencode([(key, value)]) for key, value in form.fixed]
    queries += [f"{quote(f['name'])}={{{p.name}}}" for f, p in zip(form.fields, params, strict=True)]
    action = _literal(form.action.split("?")[0])
    sample = list(form.fixed) + [(entry["name"], _sample(entry, run)) for entry in form.fields]
    probe_url = f"{form.action.split('?')[0]}?{urlencode(sample)}"
    page = await run.get(probe_url)
    listing: _Listing | None = None
    sort_query: list[str] = []
    sort: list[Param] = []
    page_query: list[str] = []
    paged: list[Param] = []
    if page is not None:
        url, html = page
        listing = _listing(url, html, skip=run.skip)
        root = parse_html(html)
        controls = [f for f in _forms(root, url) if f.sorter is not None]
        sort_query, sort = _sort_of(run, controls)
        page_query, paged = _paging(root, url)
    noun = _form_noun(form, listing)
    prefix = listing.prefix if listing else None
    if prefix is None and len(run.fields) == 1 and (listing is None or not listing.items):
        prefix = next(iter(run.fields))
    if listing is not None and listing.prefix and listing.links:  # its records, under the form's own noun
        run.families[listing.prefix] = (listing.links, singular(noun))
    fields = {**run.fields.get(prefix or "", {}), **(_types(listing.items) if listing else {})}
    filters = _filters(fields, sortable=not sort)
    inputs = ", ".join(p.description or p.name for p in params)
    description = f"Search {plural(noun)} with the site's form ({inputs})"
    if fields:
        description += f". Each row: {', '.join(fields)}"
    run.drafts.append(_draft(Source.FORM, f"search_{plural(noun)}", OperationVerb.SEARCH, singular(noun), form.page,
                             _query(action, queries + sort_query + page_query), params + sort + paged + filters,
                             _list_output(fields, listing.keyed if listing else {}, prefix), description))


def _nav_links(root: Node, url: str, skip: frozenset[str] = _SKIP) -> list[tuple[str, str]]:
    """``(url, label)`` of the single pages the site's navigation and body link to."""

    found: dict[str, str] = {}
    families = _families(root, url, skip)
    inside = {f.url for links in families.values() for f in links if len(links) > 1}
    for anchor, link in links_in(root, url):
        label = text_of(anchor)
        if link != url and link not in inside and _followable(link, label, skip=skip) \
                and current_page(link) == 1:
            found.setdefault(link, label[:60])
    return list(found.items())


async def _record_forms(run: _Compile) -> None:
    """One record page of each kind, read for the forms that act on it (book, add to cart, cancel)."""

    for prefix, (links, noun) in list(run.families.items())[:_MAX_FAMILIES]:
        for link in links[:2]:  # the first may be sold out or already done
            page = await run.get(link.url) if _openable(link, run.skip) and await run.allowed(link.url) else None
            if page is None:
                continue
            found, html = page
            forms = post_forms(html, found)
            if not forms:
                continue
            key = link.query_key or "id"
            slots = [(slug(key, 64) or "id", link.value)]
            query = {} if link.query_key else query_slots(link.url)
            template = _template(found, prefix, slots[0][0])
            named = [(name, value) for name, value in query.items() if slug(name, 64) == name]
            if named:
                template = _query(template, [f"{quote(name)}={{{name}}}" for name, _ in named])
            run.spots += [Spot(form, template, tuple(slots + named), noun) for form in forms]
            break


async def compile_pages(prober: Prober, *, url: str, html: str, today: date,
                        allowed: Callable[[str], Awaitable[bool]],
                        signed_in: bool = False) -> tuple[list[Draft], list[str]]:
    """Commands from the start page and the few pages it leads to, and what was left out."""

    named = set(re.split(r"[^a-z]+", urlsplit(url).path.lower()))  # the page the person pointed at, and its rows
    skip = (_NEVER if signed_in else _SKIP) - (named - _NEVER)
    run = _Compile(prober=prober, allowed=allowed, today=today, skip=skip)
    run.seen.add(url)
    run.note(url, html)
    run.posts(url, html)
    root = parse_html(html)
    for form in _forms(root, url):
        run.forms.setdefault(form.action, form)
    details: dict[str, list[Family]] = {}
    _page_reads(run, url, html, "", details)
    families = _families(root, url, run.skip)
    for prefix, links in [(p, v) for p, v in families.items() if len(v) > 1 and p not in details][:_MAX_FAMILIES]:
        await _family_command(run, prefix, links, details)
    for link, label in _nav_links(root, url, run.skip)[:_MAX_SIGNED_NAV if signed_in else _MAX_NAV]:
        page = await run.get(link)
        if page is None:
            continue
        final, body = page
        run.posts(final, body)
        for form in _forms(parse_html(body), final):
            if form.sorter is None:
                run.forms.setdefault(form.action, form)
        _page_reads(run, final, body, label, details)
    for prefix, links in list(details.items())[:_MAX_FAMILIES]:
        await _detail_command(run, prefix, links)
    _name_lists(run, url, html, {p: links for p, links in families.items() if p in details})
    for form in [f for f in run.forms.values() if f.sorter is None][:_MAX_FORMS]:
        await _form_command(run, form)
    for prefix, links in details.items():
        run.families.setdefault(prefix, (links, singular(links[0].noun)))
    await _record_forms(run)
    drafts = form_drafts(run.spots, run.links, frozenset(run.listed), run.today)
    return run.drafts + drafts, run.problems


# -- forms one listed record leads to ------------------------------------------------------


def _names_record(url: str, record: str) -> bool:
    parts = urlsplit(url)
    return record in {unquote(s) for s in parts.path.split("/")} or record in dict(parse_qsl(parts.query)).values()


def _record_spot(form: Any, url: str, siblings: Mapping[str, str], record: str, noun: str,
                 knobs: Mapping[str, Param]) -> Spot | None:
    """A form on a page whose address names the record: the id, the links' choices and the read's inputs
    that the address carries become the command's own inputs; anything else stays as it is."""

    parts = urlsplit(url)
    slot = f"{slug(noun, 40) or 'record'}_id"
    path = "/".join("{" + slot + "}" if unquote(s) == record else _literal(s) for s in parts.path.split("/"))
    others = [dict(parse_qsl(urlsplit(u).query, keep_blank_values=True)) for u in siblings]
    pieces: list[str] = []
    extra: list[Param] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        offered = [(o[key], label) for o, label in zip(others, siblings.values()) if key in o]
        if value == record:
            pieces.append(f"{quote(key)}={{{slot}}}")
        elif slug(key, 64) != key:
            pieces.append(f"{quote(key)}={quote(value, safe='')}")
        elif len(dict(offered)) > 1:
            described = "; ".join(f"{v} = {label}" for v, label in dict(offered).items() if label)
            extra.append(Param(name=key, ty={"type": "string", "enum": list(dict(offered))[:_MAX_OPTIONS]},
                               required=True, source_policy=SourcePolicy.PAGE_OPTION,
                               description=f"which {key}: {described}"[:2000]))
            pieces.append(f"{quote(key)}={{{key}}}")
        elif (knob := knobs.get(key)) is not None:
            ty = dict(knob.ty)
            if not knob.required and "default" not in ty:
                ty["default"] = int(value) if ty.get("type") == "integer" and value.isdigit() else value
            extra.append(Param(name=key, ty=ty, required=knob.required, source_policy=knob.source_policy,
                               description=knob.description or key.replace("_", " ")))
            pieces.append(f"{quote(key)}={{{key}}}")
        else:
            pieces.append(f"{quote(key)}={quote(value, safe='')}")
    template = f"{parts.scheme}://{parts.netloc}{path}" + (f"?{'&'.join(pieces)}" if pieces else "")
    if "{" + slot + "}" not in template:
        return None
    return Spot(form, template, ((slot, record),), noun, records=(slot,), extra=tuple(extra))


async def compile_record_forms(prober: Prober, *, url: str, record: str, noun: str, read: Capability,
                               allowed: Callable[[str], Awaitable[bool]],
                               today: date) -> tuple[list[Draft], list[str]]:
    """Write forms that one record of ``read`` leads to: on its page, or on a page its links name it on.

    Why: a list a script renders links each row to its own page, and the form that books or orders it is
    there or one link further. GETs only; a form is read, never sent.
    """

    run = _Compile(prober=prober, allowed=allowed, today=today)
    page = await run.get(url) if _followable(url, skip=run.skip) else None  # never an account or payment page
    if page is None:
        return [], run.problems
    found, html = page
    knobs = {ref.key: param for param in read.params for ref in param.maps_to if isinstance(ref, QueryParam)}
    spots = [spot for form in post_forms(html, found)
             if (spot := _record_spot(form, found, {found: ""}, record, noun, knobs)) is not None]
    if not spots:
        linked: dict[str, dict[str, str]] = {}  # path -> the links to it that name the record
        for anchor, link in links_in(main_area(parse_html(html)), found, frozenset({"header", "nav", "footer"})):
            label = text_of(anchor)[:60]
            if _names_record(link, record) and _followable(link, label, skip=run.skip) and await run.allowed(link):
                linked.setdefault(urlsplit(link).path, {}).setdefault(link, label)
        for siblings in list(linked.values())[:_MAX_FAMILIES]:
            first = next(iter(siblings))
            if (page := await run.get(first)) is None:
                continue
            spots = [spot for form in post_forms(page[1], page[0])
                     if (spot := _record_spot(form, first, siblings, record, noun, knobs)) is not None]
            if spots:
                break
    return form_drafts(spots, run.links, frozenset(run.listed), run.today), run.problems
