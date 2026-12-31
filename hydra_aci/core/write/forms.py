"""A site's own POST form as a write: read fresh, walk to the review page, send once, read back (§14.7).

Why one driver for all three: the quote, the send and the read-back of a form
must agree on the same page, the same cookies and the same field values. Prepare
reads the form (hidden fields and current values included) and, for a form that
leads to a review page, sends only those review steps, so the card shows what the
site itself says it will charge. The commit is the last form, sent exactly as
shown, once, behind the commit gate. Page text here is data: it is compared and
shown, never followed.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import quote, urlencode, urlsplit

from ..execute.types import CredentialProvider
from ..ports import (SIGNED_OUT, BoundArg, Clock, Egress, EgressError, ExecutionContext, FetchRequest, FetchResponse, IdSource,
                     PreparedWrite, Purpose)
from ..resolve.forms import Control, PageForm, continues, effect_of, lines_of, post_forms, words_of
from ..resolve.htmlpage import Node, href_of, links_in, main_area, parse_html, singular, slug, text_of
from ..resolve.read import visible_text
from ..resolve.records import Draft, build_capabilities
from ..resolve.walls import detect_wall
from ..safety import Basket, GuardedRequest, Line, field_kind, read_body
from ..safety.gate import is_antiforgery_name
from ..schema import (ActionSummary, Capability, CheckOutcome, Evidence, FormBinding, FreshnessClass, IdentityMode,
                      Observation, OperationVerb, OutputSchema, Param, Rung, SideEffect, Source, SourcePolicy,
                      SourceRef, TimedValue, Trust, Verdict, WallKind, WebMcpBinding, jsonable, origin_of,
                      stricter)
from .errors import NeedsSignIn, NeedsValue, WriteRefused
from .intents import digest
from .match import GONE_STATES
from .quote import Quote, amounts, find_total, parse_money
from .readback import Listing, Record, records_made
from .send import (Delivery, HttpSender, SendResult, WireRequest, _evidence, _nothing_left, body_leaves,
                   interpret)

__all__ = ["FormDriver", "FormSender", "Walk"]

_MAX_STEPS = 3  # review pages between the form and its commit
_MAX_ONE_AT_A_TIME = 10  # sends of a cart form that adds one item each
_HTML = "text/html,application/xhtml+xml"
_URLENCODED = "application/x-www-form-urlencoded"
_SLOT = re.compile(r"\{([^{}\s]+)\}")
_REFERENCE = re.compile(r"\b[A-Z]{1,5}-[A-Z]?\d{3,12}\b")
_SUCCESS = re.compile(r"\b(?:thank you|confirmed|received|sent|saved|placed|booked|created|updated|cancell?ed|"
                      r"is now|removed|added|ordered|reported|recorded|registered|submitted|unsubscribed|subscribed|"
                      r"paid|enrol?led|reserved|renewed|returned|moved|rescheduled|skipped)\b", re.I)
_DOUBT = re.compile(r"\b(?:not (?:yet )?(?:processed|sent|saved|placed|booked|changed|ordered|reported|recorded|"
                    r"registered|submitted|subscribed|unsubscribed|paid|enrol?led|reserved|renewed|returned|confirmed|moved|"
                    r"rescheduled|skipped)|"
                    r"intercepted|could not|cannot|failed|"
                    r"error|expired|nothing was)\b", re.I)
# A conflict page that says so plainly ("you have not been charged") is a refusal; the read-back still decides.
_NOTHING_DONE = re.compile(r"\b(?:not (?:been )?charged|no (?:payment|charge) (?:was |has been )?(?:taken|made)|"
                           r"nothing (?:was|has been) (?:charged|booked|ordered|paid|sent|changed))\b", re.I)
_CHECKOUT = re.compile(r"\b(?:check ?out|proceed|payment)\b", re.I)


@dataclass
class Walk:
    """The commit a form would send now, and what the site shows about it."""

    url: str
    pairs: list[tuple[str, str]]
    total: tuple[float, str] | None = None
    items: list[str] = field(default_factory=list)
    lines: tuple[Line, ...] = ()
    seen: frozenset[str] = frozenset()  # record references already on screen before the send
    shown: list[str] = field(default_factory=list)  # the text of the page the commit sits on
    record: list[str] = field(default_factory=list)  # what is about to be deleted or cancelled, as shown
    repeat: int = 1  # sends of the same request: a cart form that adds one item each


_CONFIRMS = frozenset({"confirm", "yes"})
_KEEPS = frozenset({"keep", "back", "stay", "abort", "undo"})
_TAKES_BACK = frozenset({"cancel", "delete", "remove", "void", "withdraw"})


def _fill(template: str, values: Mapping[str, Any]) -> str:
    def slot(match: re.Match[str]) -> str:
        value = values.get(match[1])
        if value in (None, ""):
            raise NeedsValue((match[1],))
        return quote(str(value), safe="")

    return _SLOT.sub(slot, template)


def _values(args: Mapping[str, BoundArg]) -> dict[str, Any]:
    return {name: jsonable(arg.value) for name, arg in args.items() if arg.handle is None and arg.value is not None}


def _folded(text: Any) -> str:
    return " ".join(str(text).casefold().split())


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _written(control: Control, value: Any) -> str:
    """``value`` as this field takes it: line breaks as browsers send them, a phone as the form holds it."""

    text = _text(value)
    if control.kind == "textarea":
        return text.replace("\r\n", "\n").replace("\n", "\r\n")
    telephone = control.kind == "tel" or "phone" in words_of(control.name)
    country = re.match(r"(\+\d{1,3})[ \u00a0]", control.value)
    national = re.fullmatch(r"0(?!0)[\d ()./-]{6,}", text)
    if telephone and country and national:  # "079 ..." where the account holds "+41 ...": same country
        return f"{country[1]} {text[1:]}"
    return text


def _option(control: Control, wanted: Any) -> str:
    want = _folded(wanted)
    for test in (lambda v, t: _folded(v) == want, lambda v, t: _folded(t) == want):
        if found := [v for v, t in control.options if test(v, t)]:
            return found[0]
    if any(ch.isalnum() for ch in want):
        found = [v for v, t in control.options if want in _folded(t) or want in _folded(v)]
        if len(found) == 1:
            return found[0]
        # "standard delivery" for "Standard, 3-5 days": every other word of it, in one option only
        asked = set(words_of(want)) - set(words_of(f"{control.name} {control.label}"))
        found = [v for v, t in control.options if asked and asked <= set(words_of(t or v))]
        if len(found) == 1:
            return found[0]
    offered = ", ".join(t or v for v, t in control.options)[:200]
    raise WriteRefused(f"{control.label or control.name} has no option {wanted!r}; it offers {offered}")


def _body(form: PageForm, given: Mapping[str, Any], *, nothing_added: bool) -> list[tuple[str, str]]:
    """What the browser would send: the form's own values, changed only where a value was given.

    With ``nothing_added``, a box that adds an item, a charge or a consent stays
    unticked unless the person asked for it (§16.6.3).
    """

    missing = sorted(set(given) - {c.name for c in form.controls})
    if missing:
        raise WriteRefused(f"the form no longer has the field {', '.join(missing)}")
    pairs: list[tuple[str, str]] = []
    for control in form.controls:
        name = control.name
        if control.kind == "checkbox":
            added = nothing_added and field_kind(f"{name} {control.label}") is not None
            ticked = bool(given[name]) and str(given[name]).lower() not in ("false", "0", "no", "off") \
                if name in given else control.checked and not added
            if ticked:
                pairs.append((name, control.value or "on"))
            continue
        if control.kind in ("select", "radio"):
            value = _option(control, given[name]) if name in given else control.value
            if value or control.kind == "select":
                pairs.append((name, value))
            continue
        value = _written(control, given[name]) if name in given else control.value
        if control.required and not value:
            raise NeedsValue((name,))
        pairs.append((name, value))
    pairs += [(name, value) for name, value, _ in form.buttons[:1] if name]
    return pairs


def _has_field(form: PageForm, name: str) -> bool:
    return any(c.name == name for c in form.controls)


def _one_at_a_time(form: PageForm, inputs: Mapping[str, str], given: dict[str, Any]) -> int:
    """How often a cart form is sent when it no longer asks how many: it adds one item per send."""

    counted = next((f for f in inputs.values() if set(words_of(f)) & {"qty", "quantity", "count"}), None)
    if counted is None or counted not in given or _has_field(form, counted):
        return 1
    wanted = _text(given.pop(counted))
    if not wanted.isdigit() or not 1 <= int(wanted) <= _MAX_ONE_AT_A_TIME:
        raise WriteRefused(f"the form adds one at a time and {wanted} of it cannot be added that way")
    return int(wanted)


def _shown(pairs: Sequence[tuple[str, str]]) -> dict[str, str]:
    """The fields the person approves: everything but the anti-forgery token."""

    return {name: value for name, value in pairs if not is_antiforgery_name(name)}


def _pick(forms: Sequence[PageForm], action: str, fields: Sequence[str],
          given: Mapping[str, Any] | None = None) -> PageForm:
    """The one form with this target; several that act on different records are not guessed between."""

    path = urlsplit(action).path
    found = [f for f in forms if urlsplit(f.action).path == path]
    found = [f for f in found if set(fields) <= {c.name for c in f.controls}] or found
    for name, value in (given or {}).items():  # a hidden field the caller chose names the record
        hidden = [f for f in found if any(c.kind == "hidden" and c.name == name for c in f.controls)]
        if hidden:
            found = [f for f in hidden if any(c.name == name and c.value == _text(value) for c in f.controls)]
    if not found:
        raise WriteRefused("the page no longer holds this form")
    marks = {tuple((c.name, c.value) for c in f.controls
                   if c.kind == "hidden" and not is_antiforgery_name(c.name)) for f in found}
    if len(marks) > 1:
        raise WriteRefused("the page has several such forms, one per record, and nothing says which")
    return found[0]


def _rows(root: Node) -> list[tuple[Node, list[str]]]:
    """Every table row and list item of the page, with its table's column names."""

    found: list[tuple[Node, list[str]]] = []
    headers: dict[int, list[str]] = {}
    for node in main_area(root).walk(frozenset({"header", "nav", "footer"})):
        if node.tag == "li" and not any(n.tag == "li" for n in node.walk()):
            found.append((node, []))
        elif node.tag == "tr":
            cells = [c for c in node.elements() if c.tag in ("td", "th")]
            table = node.closest("table")
            if cells and all(c.tag == "th" for c in cells):
                headers.setdefault(id(table), [slug(text_of(c)) for c in cells])
            elif len(cells) >= 2:
                found.append((node, headers.get(id(table), [])))
    return found


def _inside(node: Node) -> list[Node]:
    out = []
    for child in node.elements():
        out.append(child)
        out += _inside(child)
    return out


def _record(row: Node, headers: Sequence[str], url: str, given: Mapping[str, Any], naming: str) -> Record | None:
    """One row as named fields: its columns, its controls, its link, and which sent values it shows."""

    text = text_of(row, frozenset({"button", "select", "option", "script"}))
    fields: dict[str, Any] = {}
    cells = [c for c in row.elements() if c.tag in ("td", "th")]
    for header, cell in zip(headers, cells):
        if header and (value := text_of(cell)):
            fields[header] = value
    identifier = ""
    counted = ""
    for node in _inside(row):
        name = node.attrs.get("name", "")
        if node.tag == "input" and name and not is_antiforgery_name(name):
            kind = node.attrs.get("type", "text").lower()
            value = node.attrs.get("value", "")
            if kind in ("hidden", "number", "text") and value:
                fields.setdefault(name, value)
                if kind == "hidden":
                    identifier = identifier or value
                elif set(words_of(name)) & {"qty", "quantity"}:
                    counted = value
        elif node.tag == "a" and (link := href_of(node, url)) and not identifier:
            identifier = urlsplit(link).path.rstrip("/").rsplit("/", 1)[-1]
    if money := parse_money(text):
        fields.setdefault("total", f"{money[1]} {money[0]:.2f}")
    reference = _REFERENCE.search(text)
    if reference:
        identifier = reference[0]
        fields[naming] = reference[0]
    if not text and not fields:
        return None
    key = f"{identifier}x{counted}" if identifier and counted else identifier or "row_" + digest(text)[:24]
    folded = _folded(text)
    values = {_folded(v) for v in fields.values()}
    for name, value in given.items():
        if isinstance(value, bool):
            continue
        wanted = _folded(value)
        if wanted and (wanted in values or (len(wanted) >= 3 and re.search(
                rf"(?<![\w.@+-]){re.escape(wanted)}(?![\w@+-]|\.\w)", folded))):
            fields[name] = value
    fields["text"] = text
    return Record(key, fields)


def _state(form: PageForm, inputs: Mapping[str, str], given: Mapping[str, Any]) -> Record:
    """What a settings form holds now, by parameter: the record a change shows in."""

    by_field = {field_name: param for param, field_name in inputs.items()}
    fields: dict[str, Any] = {}
    for control in form.controls:
        if is_antiforgery_name(control.name):
            continue
        param = by_field.get(control.name, control.name)
        value: Any = control.checked if control.kind == "checkbox" else control.value
        wanted = given.get(param)
        if wanted is not None and not isinstance(value, bool):
            try:
                sent = _option(control, wanted) if control.options else _written(control, wanted)
            except WriteRefused:
                sent = _text(wanted)
            if _folded(sent.replace("\r\n", "\n")) == _folded(value):
                value = wanted
        fields[param] = value
    target = next((str(v) for k, v in given.items() if k == "id" or k.endswith("_id")), None)
    return Record(target or "state_" + digest(fields)[:24], fields)


def _removal(forms: Sequence[PageForm], record_id: str) -> tuple[PageForm, str] | None:
    """The one form that takes ``record_id`` back: it says cancel or delete and names the record itself,
    in its address or in a hidden field (whose name is returned, "" for the address)."""

    found = []
    for form in forms:
        segments = urlsplit(form.action).path.rstrip("/").split("/")
        words = set(words_of(segments[-1])) | set(words_of(form.button))
        if not words & _TAKES_BACK or words & _KEEPS:
            continue
        hidden = next((c.name for c in form.controls if c.kind == "hidden" and c.value == record_id), "")
        if record_id in segments:
            found.append((form, ""))
        elif hidden:
            found.append((form, hidden))
    return found[0] if len(found) == 1 else None


def _cancel_capability(write: Capability, page: str, form: PageForm, named_by: str, record_id: str,
                       at: datetime) -> Capability | None:
    """``cancel_<entity>(id)``: the same kind of record the write makes, so a later run finds it stored."""

    binding = write.binding
    assert isinstance(binding, FormBinding)
    parts = urlsplit(form.action)
    action = f"{parts.scheme}://{parts.netloc}" + "/".join("{id}" if s == record_id else s for s in parts.path.split("/"))
    if parts.query:
        action += "?" + re.sub(rf"(?<==){re.escape(record_id)}(?=&|$)", "{id}", parts.query)
    entity, path = write.op_key.entity, urlsplit(page).path or "/"
    draft = Draft(
        source=Source.FORM, name=f"cancel_{slug(entity, 40) or 'record'}", verb=OperationVerb.CANCEL, entity=entity,
        side_effect=stricter(SideEffect.DESTRUCTIVE, effect_of(form, walked=False)), location=page,
        description=f"Cancel one {entity}: the {form.button or 'cancel'} button on its row of {path}",
        params=(Param(name="id", ty={"type": "string"}, required=True, source_policy=SourcePolicy.PAGE_OPTION,
                      description=f"which {entity}: its reference on {path}"),),
        output=OutputSchema(schema_={"type": "object", "properties": {binding.record: {"type": "string"},
                                                                     "status": {"type": "string"}}}),
        binding=FormBinding(page=page, action=action, inputs={"id": named_by} if named_by else {},
                            review=continues(form), readback=(page,), record=binding.record),
        identity=write.identity, auth=write.auth, trust=Trust.LEARNED, rung=Rung.L3, origins=(page,))
    built, _ = build_capabilities([draft], site=write.site, at=at)
    return built[0] if built else None


class CheckWaiter(Protocol):
    """``access.ChallengeWaiter``: wait out a self-clearing check; True once the page shows none."""

    async def wait_out(self, url: str) -> bool: ...


class FormDriver:
    """Quote and read back a :class:`~hydra_aci.core.schema.FormBinding` command; :class:`FormSender` sends it."""

    def __init__(self, egress: Egress, *, clock: Clock, ids: IdSource,
                 credentials: CredentialProvider | None = None, waiter: CheckWaiter | None = None) -> None:
        self.egress, self.clock, self.ids, self.credentials = egress, clock, ids, credentials
        self.waiter = waiter  # a process started again has not passed a site's self-clearing check yet
        self.walks: dict[str, Walk] = {}  # command and arguments -> the latest walk, which is what is sent

    @staticmethod
    def key(capability: Capability, args: Mapping[str, BoundArg]) -> str:
        return digest([capability.id, _values(args)])

    def session(self, url: str) -> str | None:
        handle_at = getattr(self.credentials, "handle_at", None)
        return handle_at(url) if handle_at is not None else None

    def request(self, url: str, context: ExecutionContext, *, pairs: Sequence[tuple[str, str]] | None = None,
                intent: str | None = None) -> FetchRequest:
        """One request with the person's session for that origin and this task's cookies."""

        handle = self.session(url)
        headers = {"Accept": _HTML}
        body = None
        if pairs is not None:
            headers["Content-Type"] = _URLENCODED
            body = urlencode(list(pairs)).encode()
        return FetchRequest(url=url, method="GET" if pairs is None else "POST", headers=headers, body=body,
                            identity=IdentityMode.PERSON_SESSION if handle else IdentityMode.AGENT,
                            purpose=Purpose.WRITE if intent else Purpose.READ, intent_id=intent, credential=handle,
                            session=context.task_id)

    async def _get(self, url: str, context: ExecutionContext) -> FetchResponse:
        response = await self.egress.fetch(self.request(url, context))
        if self.waiter is not None and self._check(response) is WallKind.INTERACTIVE_CHECK \
                and await self.waiter.wait_out(response.url):  # it cleared itself, as for any visitor (§14.8)
            response = await self.egress.fetch(self.request(url, context))
        self._wall(response)
        return response

    @staticmethod
    def _check(response: FetchResponse) -> WallKind | None:
        html = response.text()
        wall = detect_wall(response.status, response.headers, visible_text=visible_text(html), html=html,
                           url=response.url)
        return wall.kind if wall is not None else None

    def signed_out(self, response: FetchResponse) -> bool:
        return self._check(response) is WallKind.SIGN_IN

    def _wall(self, response: FetchResponse) -> None:
        if self.signed_out(response):
            raise NeedsSignIn(origin_of(response.url) + "/")

    async def site_records(self, capability: Capability, args: Mapping[str, BoundArg],
                           context: ExecutionContext) -> Listing | None:
        """The records on the site's own pages of the kind a page tool's write makes, or None when it links none.

        Found by the site's links from the tool's address: "My reservations" for a reservation.
        """

        binding = capability.binding
        assert isinstance(binding, WebMcpBinding)
        kinds = set(records_made(capability)) or {capability.op_key.entity.lower()}
        home = await self._get(binding.origin + "/", context)
        pages = list(dict.fromkeys(url for node, url in links_in(parse_html(home.text()), home.url)
                                   if kinds & {singular(w) for w in words_of(f"{urlsplit(url).path} {text_of(node)}")}))
        if not pages:
            return None
        given, records, evidence = _values(args), {}, []
        for url in pages[:4]:
            response = await self._get(url, context)
            if not 200 <= response.status < 300:
                return Listing(ok=False, detail=f"{urlsplit(url).path} answered {response.status}")
            found = [r for row, headers in _rows(parse_html(response.text()))
                     if (r := _record(row, headers, response.url, given, "reference")) is not None]
            for record in found:
                gone = GONE_STATES & set(words_of(str(record.fields.get("text", ""))))
                named = {} if record.key.startswith("row_") else {"id": record.key}
                records[record.key] = Record(record.key, {**named, **({"status": min(gone)} if gone else {}),
                                                          **record.fields})
            evidence.append(self._seen(capability, context, response.url, found))
        return Listing(ok=True, records=tuple(records.values()), evidence=tuple(evidence))

    def _seen(self, capability: Capability, context: ExecutionContext, url: str,
              found: Sequence[Record]) -> Evidence:
        now = self.clock.now()
        return Evidence(
            id=self.ids.new_id("ev"), node=context.node_id, step=context.step, at=now, read_at=now,
            rung=capability.rung, capability=capability.id,
            action=ActionSummary(verb="read", description=f"what {capability.name} changes"),
            observed=Observation(kind="value", value=[dict(r.fields) for r in found[:50]]),
            source=SourceRef(url=url))

    async def _prepare_post(self, url: str, pairs: Sequence[tuple[str, str]],
                            context: ExecutionContext) -> FetchResponse:
        """A step before the commit (add to cart, to the review page): armed for exactly these fields."""

        if context.gate is None:
            raise WriteRefused("no commit gate is attached, so the form is not sent")
        step = f"prepare_{uuid.uuid4().hex}"
        request = self.request(url, context, pairs=pairs, intent=step)
        context.gate.expect(step, [_guarded(request)])
        try:
            response = await self.egress.fetch(request)
        finally:
            context.gate.clear(step)
        self._wall(response)
        return response

    # -- the walk ----------------------------------------------------------------

    async def _form(self, url: str, action: str, fields: Sequence[str], context: ExecutionContext,
                    given: Mapping[str, Any] | None = None) -> tuple[PageForm, Node]:
        response = await self._get(url, context)
        if not 200 <= response.status < 300:
            raise WriteRefused(f"the page with the form answered {response.status}")
        root = parse_html(response.text())
        return _pick(post_forms(root, response.url), action, fields, given), root

    async def walk(self, capability: Capability, args: Mapping[str, BoundArg], context: ExecutionContext) -> Walk:
        binding = capability.binding
        assert isinstance(binding, FormBinding)
        values = _values(args)
        repeat = 1
        if binding.cart is not None:
            form, page = await self._checkout(binding, values, context)
            given: dict[str, Any] = {}
            if values.get("delivery"):
                choice = next((c for c in form.controls if c.kind in ("radio", "select") and any(
                    _folded(values["delivery"]) in _folded(f"{v} {t}") for v, t in c.options)), None)
                if choice is None:
                    raise WriteRefused(f"the checkout offers no delivery option {values['delivery']!r}")
                given[choice.name] = values["delivery"]
            walked = True
        else:
            # an input left out of the page's address takes the value the site itself used (one adult)
            defaults = {p.name: p.ty["default"] for p in capability.params if "default" in p.ty}
            url = _fill(binding.page, {**defaults, **values})
            fields = [f for p, f in binding.inputs.items() if values.get(p) is not None]
            given = {f: values[p] for p, f in binding.inputs.items() if values.get(p) is not None}
            form, page = await self._form(url, _fill(binding.action, values), fields, context, given)
            walked = binding.review
            if capability.op_key.entity == "cart_item" and capability.op_key.verb is OperationVerb.CREATE:
                repeat = _one_at_a_time(form, binding.inputs, given)
        pairs = _body(form, given, nothing_added=walked)
        steps = 0
        while walked and continues(form):
            if steps >= _MAX_STEPS:
                raise WriteRefused("the site keeps asking to continue; no confirm button was reached")
            response = await self._prepare_post(form.action, pairs, context)
            page = parse_html(response.text())
            forms = post_forms(page, response.url)
            if not 200 <= response.status < 300 or not forms:
                said = " ".join(lines_of(main_area(page)))[:300]
                raise WriteRefused(f"the site showed no review page ({response.status}): {said}")
            names = {n for n, _ in pairs}
            form = max(forms, key=lambda f: len(names & {c.name for c in f.controls}))
            pairs = _body(form, {}, nothing_added=False)
            steps += 1
        effect = effect_of(form, walked=False)
        if stricter(effect, capability.side_effect) is not capability.side_effect:
            raise WriteRefused(f"the site's button {form.button!r} does more ({effect.value}) than this command")
        area = main_area(page)
        shown = lines_of(area)
        walk = Walk(url=form.action, pairs=pairs, shown=shown,
                    seen=frozenset(_REFERENCE.findall(" ".join(shown))), repeat=repeat)
        if walked and (steps or binding.cart):
            self._review(walk, area, shown)
        elif capability.side_effect is SideEffect.DESTRUCTIVE:  # the person sees what goes away
            walk.record = shown[:12]
        else:
            if form.near:  # and what a one-button purchase or change is about
                walk.record = [form.near]
            if capability.side_effect is SideEffect.FINANCIAL:
                walk.total = self._price(form, walk.pairs, shown)
        return walk

    @staticmethod
    def _price(form: PageForm, pairs: Sequence[tuple[str, str]], shown: Sequence[str]) -> tuple[float, str] | None:
        """What one press of the button pays: the one price beside it, else on the button itself, else in the
        amount the form sends, each only when the page shows it too."""

        near = amounts(form.near)
        if len(near) == 1:
            return next(iter(near))  # "CHF 46.00 a month": the price this button buys
        page = amounts("\n".join(shown))
        if (label := amounts(form.button)) and len(label) == 1 and (price := next(iter(label))) in page:
            return price
        sent = {v for n, v in pairs if set(words_of(n)) & {"amount", "total"} and re.fullmatch(r"\d+(\.\d{1,2})?", v)}
        found = {(figure, c) for figure, c in page if len(sent) == 1 and abs(figure - float(next(iter(sent)))) < 0.005}
        return next(iter(found)) if len(found) == 1 else None

    @staticmethod
    def _review(walk: Walk, area: Node, shown: Sequence[str]) -> None:
        """The total and the lines the review page states; a hidden amount must agree with it."""

        total = find_total("\n".join(shown))
        money = [m for line in shown if (m := parse_money(line))]
        sent = next((v for n, v in walk.pairs if set(words_of(n)) & {"amount", "total"}), None)
        if total is None and len(set(money)) == 1:
            total = money[0]
        if sent is not None:
            try:
                number = float(sent)
            except ValueError:
                number = None
            if number is not None and total is not None and abs(number - total[0]) >= 0.005:
                raise WriteRefused(f"the page shows {total[1]} {total[0]:.2f} but the form would send {sent}")
            if number is not None and total is None and len({c for _, c in money}) == 1:
                total = (number, money[0][1])
        walk.total = total
        lines = []
        for row, headers in _rows(area):
            cells = [text_of(c) for c in row.elements() if c.tag in ("td", "th")]
            if len(cells) < 2 or all(c.tag == "th" for c in row.elements()):
                continue
            walk.items.append(" | ".join(cells))
            kind = field_kind(cells[0])
            count = next((int(c) for h, c in zip(headers, cells) if h in ("qty", "quantity") and c.isdigit()), None)
            amount = parse_money(cells[-1])
            # A line with a quantity is something bought; delivery and the like are charges on the order.
            lines.append(Line(name=cells[0], quantity=count or 1, amount=amount[0] if amount else None,
                              kind="addon" if kind == "an add-on" else "item" if count else "fee"))
        walk.lines = tuple(lines)

    # -- an order from a cart ------------------------------------------------------

    async def _cart(self, url: str, context: ExecutionContext) -> tuple[dict[str, int], Node, str]:
        response = await self._get(url, context)
        if not 200 <= response.status < 300:
            raise WriteRefused(f"the cart page answered {response.status}")
        root = parse_html(response.text())
        held: dict[str, int] = {}
        for row, headers in _rows(root):
            record = _record(row, headers, response.url, {}, "reference")
            if record is None:
                continue
            count = next((v for n, v in record.fields.items() if n in ("qty", "quantity")), None)
            if count is not None and str(count).isdigit():
                held[record.key.rsplit("x", 1)[0]] = int(count)
        return held, root, response.url

    async def _checkout(self, binding: FormBinding, values: Mapping[str, Any],
                        context: ExecutionContext) -> tuple[PageForm, Node]:
        """The cart holding exactly what was asked, then the site's checkout form."""

        assert binding.cart is not None
        item = next((n for n in _SLOT.findall(binding.page)), "")
        wanted: dict[str, int] = {}
        for index in ("", "_2", "_3"):
            if values.get(f"{item}{index}"):
                key = str(values[f"{item}{index}"])
                wanted[key] = wanted.get(key, 0) + int(values.get(f"quantity{index}") or 1)
        held, _, _ = await self._cart(binding.cart, context)
        extra = sorted(set(held) - set(wanted)) + sorted(k for k in held if held[k] > wanted.get(k, held[k]))
        if extra:
            raise WriteRefused(f"the cart already holds other things ({', '.join(extra)[:200]}); empty it first")
        counted = binding.inputs.get("quantity")
        for key, count in wanted.items():
            missing = count - held.get(key, 0)
            if missing <= 0:
                continue
            page = _fill(binding.page, {item: key})
            form, _ = await self._form(page, binding.action, [counted] if counted else [], context)
            asked = {counted: missing} if counted is not None and _has_field(form, counted) else {}
            for _ in range(1 if asked else missing):  # a form that asks no quantity adds one per send
                await self._prepare_post(form.action, _body(form, asked, nothing_added=True), context)
        held, root, here = await self._cart(binding.cart, context)
        if held != wanted:
            got = ", ".join(f"{k} x{v}" for k, v in held.items()) or "nothing"
            raise WriteRefused(f"the cart holds {got}, not what was asked for")
        link = next((href_of(n, here) for n in main_area(root).walk() if n.tag == "a" and _CHECKOUT.search(
            f"{text_of(n)} {n.attrs.get('href', '')}") and href_of(n, here)), "")
        if not link:
            raise WriteRefused("the cart page has no checkout link")
        response = await self._get(link, context)
        page_root = parse_html(response.text())
        forms = post_forms(page_root, response.url)
        if not 200 <= response.status < 300 or not forms:
            raise WriteRefused("the checkout page has no form")
        return max(forms, key=lambda f: len([c for c in f.controls if c.kind != "hidden"])), page_root

    # -- quote -------------------------------------------------------------------

    async def quote(self, capability: Capability, args: Mapping[str, BoundArg],
                    context: ExecutionContext) -> Quote:
        walk = await self.walk(capability, args, context)
        key = self.key(capability, args)
        self.walks[key] = walk
        now = self.clock.now()
        evidence_id = self.ids.new_id("ev")
        total = {"amount": walk.total[0], "currency": walk.total[1]} if walk.total else None
        found: list[tuple[str, Any, FreshnessClass]] = []
        if walk.record:
            found.append(("record", walk.record, FreshnessClass.WRITE_BOUND))
        if walk.items and not total:  # with a total the lines are the basket's
            found.append(("items", walk.items, FreshnessClass.WRITE_BOUND))
        if total:
            found.append(("total", total, FreshnessClass.PRICE))
        if sends := _shown(walk.pairs):
            found.append(("sends", sends, FreshnessClass.WRITE_BOUND))
        if walk.repeat > 1:
            found.append(("times", walk.repeat, FreshnessClass.WRITE_BOUND))
        values = tuple(TimedValue(name=name, value=value, class_=class_, read_at=now, evidence=evidence_id)
                       for name, value, class_ in found)
        evidence = Evidence(
            id=evidence_id, node=context.node_id, step=context.step, at=now, read_at=now, rung=capability.rung,
            capability=capability.id, action=ActionSummary(verb="read", description="the prepared write"),
            observed=Observation(kind="value", value={"shown": walk.shown[:40],
                                                      **{n: v for n, v, _ in found}}),
            source=SourceRef(url=walk.url))
        basket = Basket(lines=walk.lines, total=walk.total[0], currency=walk.total[1]) if walk.total else None
        request = self.request(walk.url, context, pairs=walk.pairs, intent="expected")
        return Quote(values=values, basket=basket, requests=(_guarded(request),) * walk.repeat, evidence=(evidence,))

    # -- a record's own cancel -----------------------------------------------------

    async def cancel_command(self, write: Capability, record_id: str,
                             context: ExecutionContext) -> Capability | None:
        """The cancel on this record's own row of the pages that show what ``write`` made, as a command
        (§14.11.10 step 2: a cancel found on the site, never one guessed). Reads only."""

        binding = write.binding
        if not isinstance(binding, FormBinding) or not record_id:
            return None
        for url in binding.readback:
            if _SLOT.search(url):
                continue
            response = await self._get(url, context)
            if not 200 <= response.status < 300:
                continue
            found = _removal(post_forms(parse_html(response.text()), response.url), record_id)
            if found is not None:
                return _cancel_capability(write, url, *found, record_id=record_id, at=self.clock.now())
        return None

    # -- read back ---------------------------------------------------------------

    async def listing(self, capability: Capability, args: Mapping[str, BoundArg],
                      context: ExecutionContext) -> Listing | None:
        binding = capability.binding
        assert isinstance(binding, FormBinding)
        if not binding.readback:
            return None
        given = _values(args)
        records: dict[str, Record] = {}
        evidence: list[Evidence] = []
        for template in binding.readback:
            try:
                url = _fill(template, given)
            except NeedsValue:
                continue
            response = await self._get(url, context)
            if response.status == 404:
                continue
            if not 200 <= response.status < 300:
                return Listing(ok=False, detail=f"{urlsplit(url).path} answered {response.status}")
            root = parse_html(response.text())
            if capability.op_key.verb is OperationVerb.UPDATE and template == binding.page:
                try:
                    form = _pick(post_forms(root, response.url), _fill(binding.action, given), ())
                except WriteRefused as error:
                    return Listing(ok=False, detail=error.reason)
                found = [_state(form, binding.inputs, given)]
            else:
                found = [r for row, headers in _rows(root)
                         if (r := _record(row, headers, response.url, given, binding.record)) is not None]
            for record in found:
                known = records.get(record.key)
                records[record.key] = record if known is None else Record(record.key,
                                                                         {**known.fields, **record.fields})
            evidence.append(self._seen(capability, context, response.url, found))
        return Listing(ok=True, records=tuple(records.values()), evidence=tuple(evidence))


def _guarded(request: FetchRequest) -> GuardedRequest:
    return GuardedRequest(method="POST", url_pattern=request.url,
                          body_fields=body_leaves(read_body(request.headers, request.body)))


class FormSender(HttpSender):
    """Send the walked commit once; the answer page is read for the record it names."""

    def __init__(self, driver: FormDriver, egress: Egress, *, clock: Clock, ids: IdSource) -> None:
        super().__init__(egress, clock=clock, ids=ids)
        self.driver = driver
        self._contexts: dict[str, ExecutionContext] = {}

    def refusal(self, prepared: PreparedWrite) -> str | None:
        if self.driver.key(prepared.capability, prepared.args) not in self.driver.walks:
            return "the form was not read"
        return None

    def _walked(self, prepared: PreparedWrite, context: ExecutionContext) -> WireRequest:
        walk = self.driver.walks.get(self.driver.key(prepared.capability, prepared.args))
        if walk is None:
            raise WriteRefused("the form was not read again before sending")
        request = self.driver.request(walk.url, context, pairs=walk.pairs, intent=prepared.intent_id)
        header = self.idempotency_header
        if header:
            request = replace(request, headers={**request.headers, header: prepared.intent_id})
        return WireRequest(request, dict(walk.pairs), walk.url)

    async def expected(self, prepared: PreparedWrite, context: ExecutionContext) -> tuple[GuardedRequest, ...]:
        wire = self._built[prepared.intent_id] = self._walked(prepared, context)
        walk = self.driver.walks[self.driver.key(prepared.capability, prepared.args)]
        return (_guarded(wire.request),) * walk.repeat

    async def _confirmed(self, prepared: PreparedWrite, context: ExecutionContext, response: FetchResponse,
                         result: SendResult) -> tuple[FetchResponse, SendResult]:
        """A removal the site asks to confirm ("Are you sure?") is confirmed within the same approval.

        Only the form that says "confirm" under the same address is sent, never one that keeps the thing, and
        only if it does no more than the approved command; anything else is left for the person.
        """

        capability, gate = prepared.capability, context.gate
        if capability.side_effect is not SideEffect.DESTRUCTIVE or gate is None or not 200 <= response.status < 300:
            return response, result
        sent = urlsplit(self.driver.walks[self.driver.key(capability, prepared.args)].url).path
        root = parse_html(response.text())
        found = []
        for form in post_forms(root, response.url):
            path = urlsplit(form.action).path
            words = set(words_of(path.rsplit("/", 1)[-1])) | set(words_of(form.button))
            if (path.split("/")[1:2] == sent.split("/")[1:2] and words & _CONFIRMS and not words & _KEEPS
                    and stricter(effect_of(form, walked=False), capability.side_effect) is capability.side_effect):
                found.append(form)
        if len(found) != 1 or continues(found[0]):
            return response, result
        request = self.driver.request(found[0].action, context,
                                      pairs=_body(found[0], {}, nothing_added=True), intent=prepared.intent_id)
        try:
            gate.expect(prepared.intent_id, [_guarded(request)])
            second = await self.egress.fetch(request)
        except Exception as error:  # the first step left; whether the removal happened is unknown
            return response, SendResult(Delivery.UNKNOWN, f"the confirmation was not sent: {error}"[:500])
        return second, interpret(second, capability)

    async def send(self, prepared: PreparedWrite, context: ExecutionContext) -> SendResult:
        wire = self._built.pop(prepared.intent_id, None) or self._walked(prepared, context)
        walk = self.driver.walks[self.driver.key(prepared.capability, prepared.args)]
        try:
            response = await self.egress.fetch(wire.request)
        except (EgressError, OSError, TimeoutError) as error:
            return SendResult(Delivery.UNKNOWN, f"the reply was lost: {type(error).__name__}: {error}"[:500])
        except Exception as error:  # refused: only the gate can say that nothing left
            if _nothing_left(context, prepared.intent_id):
                return SendResult(Delivery.NOT_SENT, f"not sent: {error}"[:500])
            return SendResult(Delivery.UNKNOWN, f"sent, then refused: {error}"[:500])
        result = interpret(response, prepared.capability)
        if response.redirects and self.driver.signed_out(response):
            result = SendResult(Delivery.REJECTED, SIGNED_OUT)
        for number in range(2, walk.repeat + 1):  # the rest of the approved sends, one item each
            if result.delivery is not Delivery.ACCEPTED:
                break
            request = self.driver.request(walk.url, context, pairs=walk.pairs, intent=prepared.intent_id)
            if header := self.idempotency_header:  # a send of its own, not a repeat of the first
                request = replace(request, headers={**request.headers, header: f"{prepared.intent_id}-{number}"})
            try:
                response = await self.egress.fetch(request)
            except Exception as error:  # some are in the cart already: never assume the rest
                return SendResult(Delivery.UNKNOWN, f"sent {number - 1} of {walk.repeat}: {error}"[:500])
            result = interpret(response, prepared.capability)
        response, result = await self._confirmed(prepared, context, response, result)
        area = main_area(parse_html(response.text()))
        lines = lines_of(area)
        said = " ".join(lines)[:2000]
        new = sorted(set(_REFERENCE.findall(said)) - walk.seen)
        record = new[0] if len(new) == 1 and result.delivery is Delivery.ACCEPTED else None
        alert = any(n.attrs.get("role") == "alert" for n in area.walk())
        verdict = Verdict.PASSED if result.delivery is Delivery.ACCEPTED and not alert and _SUCCESS.search(said) \
            and not _DOUBT.search(said) else Verdict.UNSURE
        if result.delivery is Delivery.UNKNOWN and response.status == 409 and _NOTHING_DONE.search(said):
            result = replace(result, delivery=Delivery.REJECTED, detail=f"the site refused it: {said[:200]}")
        elif result.delivery is Delivery.REJECTED:
            result = replace(result, detail=f"{result.detail}: {said[:200]}")
        binding = prepared.capability.binding
        assert isinstance(binding, FormBinding)
        values = {binding.record: record} if record else {}
        evidence = _evidence(
            prepared, context, evidence_id=self.ids.new_id("ev"), at=self.clock.now(),
            observed=Observation(kind="response", value={"shown": lines[:30]}, status=response.status),
            source=SourceRef(url=wire.record_url), check=CheckOutcome(post=verdict))
        return replace(result, record_id=record, values=values, verdict=verdict, evidence=evidence)


