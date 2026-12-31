"""A page's POST forms: what each one sends, what it changes, and the command it becomes (§15.1.3).

Why here: compiling a command and preparing its write must read a form the same
way, so discovery and the write protocol share this parser. A form becomes one
write command whose hidden fields and current values are read fresh at prepare
time. Its side effect is the strictest of what its address, its button and its
fields say; a POST is never a read. Exploring only reads these forms: nothing
here sends anything (§15.1.5).
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any
from urllib.parse import parse_qsl, urljoin, urlsplit

from ..safety.effects import classify
from ..safety.gate import is_antiforgery_name
from ..schema import (FormBinding, OperationVerb, OutputSchema, Param, Rung, SideEffect, Source,
                      SourcePolicy, Trust, stricter)
from .htmlpage import Node, parse_html, singular, slug, text_of
from .records import Draft
from .schemas import field_classes

__all__ = ["Control", "PageForm", "Spot", "continues", "effect_of", "form_drafts", "lines_of", "post_forms",
           "query_slots", "shape_of", "words_of"]

_BLOCKS = frozenset("p div tr li ul ol table h1 h2 h3 h4 h5 h6 form fieldset legend label br dt dd section "
                    "article main".split())
_SESSION = frozenset("login log signin signup register logout signout sign password".split())  # the access layer's
_BOX_FIELDS = frozenset("email e mail name first last".split())  # a marketing sign-up asks for these and no more
_CONTINUE = frozenset("review preview continue next proceed summary".split())
_REVIEW_STEP = frozenset("review preview summary continue next step".split())
_CART = frozenset("cart basket bag".split())
_REMOVALS = {"cancel": OperationVerb.CANCEL, "delete": OperationVerb.DELETE, "remove": OperationVerb.DELETE,
             "destroy": OperationVerb.DELETE}
_DRAFTED = frozenset("message body subject comment comments description title note notes text content enquiry "
                     "inquiry".split())  # words the model may write; the card shows them
_ADDRESSED = frozenset("to recipient email subject topic".split())
_CONTACT_DATA = frozenset("email phone tel mobile street postcode zip city address iban".split())
_PASSED_OVER = frozenset("account accounts api submit do action new edit index".split())
_PRICE = re.compile(r"(?i)\(?\s*(?:\b(?:CHF|EUR|USD|GBP)|[$\u20ac\u00a3])\s?\d[\d'\u2019,]*(?:\.\d{1,2})?\s*\)?")
_GENERIC_BUTTON = frozenset("submit send save ok go apply update confirm".split())
_NOUNS = {"order": "order", "orders": "order", "cart": "cart", "basket": "cart", "booking": "booking",
          "bookings": "booking", "reservation": "booking", "reservations": "booking", "message": "message",
          "messages": "message", "payment": "payment", "payments": "payment", "account": "account",
          "documents": "document", "docs": "document", "holds": "hold"}
_ALSO_SHOWS = {"trip": "booking", "trips": "booking"}  # a traveller's page of bookings
_BOOKS = frozenset("book rent reserve".split())
# Words of a button or address that make something new: such a form is never one that holds the current state.
_CREATES = frozenset("add book buy checkout donate enrol enroll hold join order pay purchase register rent request "
                     "reserve send signup subscribe volunteer".split())


def words_of(text: str) -> list[str]:
    return [w for w in re.split(r"[^a-z0-9]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text).lower()) if w]


@dataclass
class Control:
    name: str
    kind: str  # hidden, text, textarea, number, date, email, tel, select, checkbox, radio ...
    value: str = ""
    checked: bool = False
    options: list[tuple[str, str]] = field(default_factory=list)  # (value, what the page calls it)
    label: str = ""
    required: bool = False


@dataclass
class PageForm:
    action: str  # absolute, same origin
    controls: list[Control]
    buttons: list[tuple[str, str, str]]  # (name, value, text)
    page: str
    heading: str
    near: str = ""  # the row or card the form sits in: what a one-button form is about

    @property
    def button(self) -> str:
        return self.buttons[0][2] if self.buttons else ""

    def control(self, name: str) -> Control | None:
        return next((c for c in self.controls if c.name == name), None)


def _raw(node: Node) -> str:
    """A textarea's own characters: line breaks are part of what it holds."""

    text = "".join(c for c in node.children if isinstance(c, str))
    return text[1:] if text.startswith("\n") else text


def _label(root: Node, control: Node) -> str:
    wrapper = control.closest("label")
    if wrapper is not None and (text := text_of(wrapper)):
        return text[:120]
    identifier = control.attrs.get("id")
    if identifier:
        for node in root.walk():
            if node.tag == "label" and node.attrs.get("for") == identifier:
                return text_of(node, frozenset())[:120]
    return (control.attrs.get("aria-label") or control.attrs.get("placeholder") or "")[:120]


def _all(node: Node) -> Iterator[Node]:
    """Every element below ``node``, hidden inputs included (they are not shown, but they are sent)."""

    for child in node.elements():
        if child.tag not in ("template", "script", "style"):
            yield child
            yield from _all(child)


def _controls(root: Node, form: Node) -> tuple[list[Control], list[tuple[str, str, str]], bool]:
    """``(controls, buttons, takes a secret or a file)`` of one form."""

    controls: list[Control] = []
    buttons: list[tuple[str, str, str]] = []
    radios: dict[str, Control] = {}
    secret = False
    for node in _all(form):
        name = node.attrs.get("name", "")
        kind = node.attrs.get("type", "").lower() or ("submit" if node.tag == "button" else "text")
        if node.tag == "button" or (node.tag == "input" and kind in ("submit", "image")):
            if kind in ("submit", "image"):
                buttons.append((name, node.attrs.get("value", ""),
                                text_of(node, frozenset()) or node.attrs.get("value", "")))
            continue
        if node.tag not in ("input", "select", "textarea") or not name or kind in ("button", "reset") \
                or "disabled" in node.attrs:
            continue
        if kind in ("password", "file"):
            secret = True
            continue
        required = "required" in node.attrs
        if node.tag == "textarea":
            controls.append(Control(name, "textarea", _raw(node), label=_label(root, node), required=required))
        elif node.tag == "select":
            found = [o for o in _all(node) if o.tag == "option"]
            options = [(o.attrs.get("value", text_of(o, frozenset())), text_of(o, frozenset())) for o in found]
            chosen = next((v for o, (v, _) in zip(found, options, strict=True) if "selected" in o.attrs),
                          options[0][0] if options else "")
            label = _label(root, node)
            shown = text_of(node, frozenset())
            if shown and label.endswith(shown):
                label = label[: -len(shown)].strip()
            controls.append(Control(name, "select", chosen, options=options, label=label, required=required))
        elif kind == "radio":
            value = node.attrs.get("value", "on")
            group = radios.get(name)
            if group is None:
                group = radios[name] = Control(name, "radio", required=required)
                controls.append(group)
            group.options.append((value, _label(root, node) or value))
            if "checked" in node.attrs:
                group.value = value
        elif kind == "checkbox":
            controls.append(Control(name, "checkbox", node.attrs.get("value", "on"), "checked" in node.attrs,
                                    label=_label(root, node), required=required))
        else:
            controls.append(Control(name, kind, node.attrs.get("value", ""), label=_label(root, node),
                                    required=required))
    return controls, buttons, secret


def _sign_up(said: set[str], controls: Sequence[Control]) -> bool:
    """A marketing box: nothing opts the person in (§16.6.3). Opting out, its confirmation and paid plans stay."""

    if "unsubscribe" in said or not said & {"newsletter", "subscribe"}:
        return False
    typed = [c for c in controls if c.kind != "hidden" and c.kind != "checkbox"]
    if typed:  # a box that asks who you are and nothing else
        return all(set(words_of(c.name)) <= _BOX_FIELDS for c in typed)
    return "newsletter" in said and bool(said & {"subscribe", "join", "signup", "sign"})


def post_forms(html: str | Node, url: str) -> list[PageForm]:
    """The page's own urlencoded POST forms to its own site; sign-in, upload and marketing forms left out."""

    root = parse_html(html) if isinstance(html, str) else html
    heading = next((text_of(n) for n in root.walk() if n.tag == "h1"), "")
    here = urlsplit(url)
    found = []
    for form in [n for n in root.walk(frozenset({"header", "nav", "footer"})) if n.tag == "form"]:
        if form.attrs.get("method", "get").strip().lower() != "post" \
                or "multipart" in form.attrs.get("enctype", "").lower():
            continue
        action = urljoin(url, form.attrs.get("action", "").strip() or url).split("#", 1)[0]
        there = urlsplit(action)
        if (there.scheme, there.netloc) != (here.scheme, here.netloc):
            continue
        controls, buttons, secret = _controls(root, form)
        said = set(words_of(there.path)) | set(words_of(" ".join(b[2] for b in buttons)))
        if secret or _sign_up(said, controls) or said & _SESSION and not said & {"update", "change", "save"}:
            continue
        row = form.closest("li") or form.closest("tr")
        found.append(PageForm(action, controls, buttons, url, heading[:120], text_of(row)[:200] if row else ""))
    return found


def lines_of(node: Node) -> list[str]:
    """The visible text as a person reads it: one line per paragraph, row or item."""

    lines: list[str] = []
    parts: list[str] = []

    def flush() -> None:
        text = " ".join(" ".join(parts).split())
        if text:
            lines.append(text[:500])
        parts.clear()

    def visit(item: Node) -> None:
        for child in item.children:
            if isinstance(child, str):
                parts.append(child)
                continue
            if child.hidden or child.tag in ("button", "select", "option", "textarea"):
                continue
            block = child.tag in _BLOCKS
            if block:
                flush()
            elif child.tag in ("td", "th"):
                parts.append(" ")
            visit(child)
            if block:
                flush()

    visit(node)
    flush()
    return lines


def continues(form: PageForm) -> bool:
    """A button that leads to a review page: its words say so and so does its address."""

    label = words_of(form.button)
    segments = [s for s in urlsplit(form.action).path.split("/") if s]
    return bool(label and segments) and (label[0] in _CONTINUE or "summary" in label) \
        and bool(set(words_of(segments[-1])) & _REVIEW_STEP)


def shape_of(path: str, slots: Mapping[str, str]) -> str:
    """``path`` with each value that names a record replaced by its ``{slot}``."""

    names = {value: name for name, value in slots.items() if value}
    return "/".join("{" + names[s] + "}" if s in names else s for s in path.split("/"))


def _creates(form: PageForm) -> bool:
    button = words_of(form.button)
    last = words_of(urlsplit(form.action).path.rstrip("/").rsplit("/", 1)[-1])
    return bool(_CREATES & {*button, *last}) or "sign up" in " ".join(button)


def _settings(form: PageForm) -> bool:
    """A form that holds the current state: every field filled or ticked already, nothing to write. A form that
    makes something new is none, however much it comes filled in: a booking form with the person's name on it is
    not a booking."""

    if _creates(form):
        return False
    shown = [c for c in form.controls if c.kind != "hidden"]
    return not any(c.kind == "textarea" for c in shown) and all(c.value or c.kind == "checkbox" for c in shown)


def effect_of(form: PageForm, *, walked: bool) -> SideEffect:
    """The strictest of the address, the button and the fields; a POST is never a read."""

    path = urlsplit(form.action).path
    signals = [classify(method="POST", url=form.action)]
    signals += [classify(method="POST", label=text) for _, _, text in form.buttons if text]
    if walked:  # a form that asks for a review before it commits is consequential
        signals.append(SideEffect.FINANCIAL)
    names = {w for c in form.controls if c.kind != "hidden" for w in words_of(c.name)}
    textarea = any(c.kind == "textarea" for c in form.controls)
    if textarea and (names & _ADDRESSED or set(words_of(path)) & {"contact", "message", "messages", "send"}):
        signals.append(SideEffect.SEND)
    if not textarea and not walked and names & _CONTACT_DATA:
        signals.append(SideEffect.IDENTITY)  # it changes how the person is reached
    return stricter(*signals)


@dataclass(frozen=True)
class Spot:
    """Where a form was found, and what of that address names one record."""

    form: PageForm
    page: str  # URL template of the page holding the form
    slots: tuple[tuple[str, str], ...] = ()  # (param, the value in the sample address)
    noun: str = ""  # what a record there is called ("room", "car", "order")
    choices: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = ()  # hidden field -> (value, row text) per record
    records: tuple[str, ...] = ()  # slots that name a record by id, besides "id"
    extra: tuple[Param, ...] = ()  # inputs the page's address takes beyond the record


def _type_of(control: Control) -> dict[str, Any]:
    if control.kind == "checkbox":
        return {"type": "boolean"}
    if control.kind in ("select", "radio"):
        values = [v for v, _ in control.options if v]
        return {"type": "string", "enum": values[:60]} if values else {"type": "string"}
    if control.kind == "number":
        whole = not control.value or re.fullmatch(r"-?\d+", control.value)
        return {"type": "integer" if whole else "number"}
    if control.kind == "date":
        return {"type": "string", "format": "date"}
    return {"type": "string"}


def _note_of(control: Control) -> str:
    note = control.label or control.name.replace("_", " ")
    if control.kind in ("select", "radio"):
        named = "; ".join(f"{v} = {t}" for v, t in control.options if v and t != v)
        note = f"{note} ({named})" if named else note
    if control.kind == "checkbox":
        note = f"{note}: true ticks the box, false unticks it"
    elif control.value and control.kind != "textarea":
        note = f"{note}; the form holds {control.value[:40]!r} unless you give another"
    return note[:200]


def _params(spot: Spot) -> tuple[list[Param], dict[str, str]]:
    params: list[Param] = []
    inputs: dict[str, str] = {}
    for name, value in spot.slots:
        dated = bool(re.fullmatch(r"\d{4}-\d\d-\d\d", value))
        record = not dated and (name == "id" or name in spot.records)
        params.append(Param(
            name=name, ty={"type": "string", "format": "date"} if dated else {"type": "string"}, required=True,
            source_policy=SourcePolicy.PAGE_OPTION if record else SourcePolicy.GOAL,
            description=f"which {spot.noun or 'record'}: the id of a row of the {spot.noun or 'record'} list"
            if record else name.replace("_", " ")))
    params += spot.extra
    taken = {p.name for p in params}
    seen: set[str] = set()
    for control in spot.form.controls:
        if control.kind == "hidden" or control.name in seen:
            continue
        seen.add(control.name)
        name = slug(control.name, 60) or "value"
        if name in taken:
            name = f"{name}_field"
        taken.add(name)
        words = set(words_of(control.name))
        chosen = control.kind in ("checkbox", "radio", "select", "textarea") or bool(words & _DRAFTED)
        empty = not control.value and control.kind not in ("checkbox", "radio", "select")
        params.append(Param(
            name=name, ty=_type_of(control), required=empty and control.required,
            source_policy=SourcePolicy.MODEL_CHOICE if chosen else SourcePolicy.GOAL,
            description=_note_of(control)))
        inputs[name] = control.name
    for key, options in spot.choices:
        name = slug(key, 60) or "choice"
        if name in taken:
            name = f"{name}_field"
        taken.add(name)
        described = "; ".join(f"{v} = {t}" if t else v for v, t in options)
        params.append(Param(name=name, ty={"type": "string", "enum": [v for v, _ in options][:60]}, required=True,
                            source_policy=SourcePolicy.PAGE_OPTION, description=f"which one: {described}"[:2000]))
        inputs[name] = key
    return params, inputs


def _segments(form: PageForm, slots: Mapping[str, str]) -> list[str]:
    path = shape_of(urlsplit(form.action).path, slots)
    found = [slug(s) for s in path.split("/") if s and "{" not in s and not re.search(r"\d", s)]
    return [s for s in found if s not in _PASSED_OVER] or found


def _named(spot: Spot, effect: SideEffect, walked: bool) -> tuple[str, OperationVerb, str]:
    """``(name, verb, entity)`` from the address first: button words change with the wording of the day."""

    form, slots = spot.form, dict(spot.slots)
    segments = _segments(form, slots) or ["form"]
    last = segments[-1]
    previous = singular(segments[-2]) if len(segments) > 1 else ""
    words = set(words_of(urlsplit(form.action).path)) | set(words_of(form.button))
    visible = [c for c in form.controls if c.kind != "hidden"]
    hidden_ids = [singular(w) for c in form.controls if c.kind == "hidden"
                  for w in words_of(c.name)[:1] if words_of(c.name)[-1:] == ["id"]]
    if spot.choices:  # one command for every row: named after what it does, not after the sampled row
        noun = slug(spot.choices[0][0], 40) or "record"
        verb = (words_of(form.button) or [last])[0]
        return f"{verb}_{noun}", _REMOVALS.get(verb, OperationVerb.SUBMIT), noun
    if last in _REMOVALS:
        noun = previous or (hidden_ids[0] if hidden_ids else spot.noun or "record")
        if words & _CART:
            return "remove_from_cart", OperationVerb.DELETE, "cart_item"
        return f"{last}_{noun}", _REMOVALS[last], noun
    if words & _CART:
        if "add" in words:
            return "add_to_cart", OperationVerb.CREATE, "cart_item"
        return f"{last}_cart", OperationVerb.UPDATE, "cart_item"
    if walked:
        steps = [s for s in _segments(PageForm(spot.page.replace("{", "").replace("}", ""), [], [], "", ""), {})
                 if s not in slots]
        first = steps[0] if steps else slug(form.button) or "submit"
        verb = first if first not in _REVIEW_STEP else "submit"
        if verb in _BOOKS:
            return f"{verb}_{spot.noun or 'item'}", OperationVerb.CREATE, "booking"
        if verb == "pay":
            return "pay", OperationVerb.SUBMIT, "payment"
        return f"{verb}_{spot.noun}" if spot.noun else verb, OperationVerb.SUBMIT, spot.noun or verb
    if effect is SideEffect.SEND and any(c.kind == "textarea" for c in visible):
        return "send_message", OperationVerb.SUBMIT, "message"
    noun = singular(last)
    if not visible:  # one button: the page offers one change
        label = slug(_PRICE.sub(" ", form.button), 40)  # "Pay CHF 64.60" is paying, at whatever price
        if label and set(label.split("_")) - _GENERIC_BUTTON:
            return label, OperationVerb.HOLD if "hold" in words else OperationVerb.UPDATE, \
                hidden_ids[0] if hidden_ids else noun
    if _settings(form):
        return f"update_{last}", OperationVerb.UPDATE, last
    if slots and not _creates(form):  # an edit of the record the address names
        return f"update_{previous or noun}", OperationVerb.UPDATE, previous or noun
    if any(c.kind == "textarea" for c in visible) or "title" in {c.name for c in visible}:
        return f"create_{noun}", OperationVerb.CREATE, noun
    return f"submit_{noun}", OperationVerb.SUBMIT, noun


def _record_name(verb: OperationVerb, entity: str) -> str:
    """What the site's answer calls the record: ``order_number``, ``booking_reference``."""

    if entity == "order":
        return "order_number"
    if entity in ("booking", "payment"):
        return f"{entity}_reference"
    return "reference"


def _record_noun(name: str, entity: str) -> str:
    if name.endswith("cart") or entity == "cart_item":
        return "cart"
    if name == "pay":
        return "payment"
    return {"hold": "account"}.get(entity, entity)


def _readback(spot: Spot, name: str, verb: OperationVerb, entity: str,
              links: Mapping[str, str], *, listed: bool) -> tuple[str, ...]:
    """The pages that show what the send did: the form's own state, or the site's list of such records."""

    if _settings(spot.form) and verb is OperationVerb.UPDATE and not spot.slots:
        return (spot.page,)
    wanted = _record_noun(name, entity)
    found = [url for url, label in links.items()
             if wanted in {n for w in words_of(f"{urlsplit(url).path} {label}")
                           for n in (_NOUNS.get(w, singular(w)), _ALSO_SHOWS.get(w))}]
    if verb in (OperationVerb.CANCEL, OperationVerb.DELETE, OperationVerb.UPDATE) and spot.slots:
        found.append(spot.page)
    elif listed:  # the form's page lists records itself (a sent folder under the message form)
        found.append(spot.page)
    origin = "{0.scheme}://{0.netloc}/".format(urlsplit(spot.form.action))
    if wanted == "payment" or entity in ("doc", "document", "note"):  # a history or the list on the start page
        found.append(origin)
    return tuple(dict.fromkeys(found))[:4]


def _output(record: str, walked: bool) -> OutputSchema:
    properties: dict[str, Any] = {record: {"type": "string"}, "status": {"type": "string"}}
    if walked:
        properties["total"] = {"type": "number"}
    schema = {"type": "object", "properties": properties}
    return OutputSchema(schema_=schema, classes=field_classes(schema))


def _draft(name: str, verb: OperationVerb, entity: str, effect: SideEffect, spot: Spot, params: Sequence[Param],
           binding: FormBinding, description: str) -> Draft:
    return Draft(source=Source.FORM, name=name[:64], verb=verb, entity=entity, side_effect=effect,
                 location=spot.form.page, description=description, params=tuple(params),
                 output=_output(binding.record, binding.review or binding.cart is not None),
                 binding=binding, trust=Trust.LEARNED, rung=Rung.L3, origins=(spot.form.page,))


def _rank(spot: Spot) -> int:
    """Of two forms that send the same thing, the one with more to fill."""

    return len([c for c in spot.form.controls if c.kind != "hidden"])


def _per_record(spots: Sequence[Spot]) -> list[Spot]:
    """One form per row, told apart only by a hidden value, is one command that takes that value."""

    groups: dict[tuple[str, str, str, tuple[str, ...]], list[Spot]] = {}
    for spot in spots:
        form = spot.form
        key = (spot.page, shape_of(urlsplit(form.action).path, dict(spot.slots)), " ".join(words_of(form.button)[:1]),
               tuple(sorted(c.name for c in form.controls)))
        groups.setdefault(key, []).append(spot)
    merged: list[Spot] = []
    for group in groups.values():
        hidden: dict[str, dict[str, str]] = {}
        for spot in group:
            for control in spot.form.controls:
                if control.kind == "hidden" and not is_antiforgery_name(control.name):
                    hidden.setdefault(control.name, {}).setdefault(control.value, spot.form.near)
        choices = tuple((field, tuple(values.items())) for field, values in hidden.items() if len(values) > 1)
        merged.append(replace(group[0], choices=choices) if choices else group[0])
        if not choices:
            merged += group[1:]
    return merged


def form_drafts(spots: Sequence[Spot], links: Mapping[str, str], listed: frozenset[str],
                today: date) -> list[Draft]:
    """One write command per form; with a cart, also one that orders what is put in it.

    ``links`` are the site's own navigation (``url -> words``), where the pages that
    show results are found; ``listed`` are the pages that hold lists of records.
    """

    best: dict[tuple[str, str, tuple[str, ...]], Spot] = {}
    for spot in _per_record(spots):
        slots = dict(spot.slots)
        key = (shape_of(urlsplit(spot.form.action).path, slots), " ".join(words_of(spot.form.button)[:1]),
               tuple(sorted(c.name for c in spot.form.controls)))
        same = next((k for k in best if k[0] == key[0] and set(k[2]) <= set(key[2]) | {"csrf"}
                     or k[0] == key[0] and set(key[2]) <= set(k[2])), None)
        if same is None:
            best[key] = spot
        elif _rank(spot) > _rank(best[same]):
            best.pop(same)
            best[key] = spot
    drafts: list[Draft] = []
    for spot in best.values():
        form = spot.form
        walked = continues(form)
        effect = effect_of(form, walked=walked)
        name, verb, entity = _named(spot, effect, walked)
        params, inputs = _params(spot)
        slots = dict(spot.slots)
        parts = urlsplit(form.action)
        action = f"{parts.scheme}://{parts.netloc}{shape_of(parts.path, slots)}"
        if parts.query:
            action += f"?{parts.query}"
        binding = FormBinding(
            page=spot.page, action=action, inputs=inputs, review=walked,
            readback=_readback(spot, name, verb, entity, links, listed=spot.page in listed),
            record=_record_name(verb, entity))
        said = form.button or name.replace("_", " ")
        if spot.choices:
            said = f"one button per row: {(words_of(form.button) or ['send'])[0]}"
        steps = "; the review page's total is shown before it is sent" if walked else ""
        drafts.append(_draft(name, verb, entity, effect, spot, params, binding,
                             f"Send the site's form {form.heading!r} ({said}){steps}"))
        if name == "add_to_cart" and (cart := next((u for u, label in links.items() if _CART & set(
                words_of(f"{urlsplit(u).path} {label}"))), None)) and slots:
            drafts.append(_order(spot, inputs, cart, links))
    return drafts


def _order(spot: Spot, inputs: Mapping[str, str], cart: str, links: Mapping[str, str]) -> Draft:
    """Order: put the items in the cart, check out, stop at the review page for the person (§14.7)."""

    counted = next((n for n, f in inputs.items() if set(words_of(f)) & {"qty", "quantity", "count"}), None)
    item = spot.noun or "product"
    params: list[Param] = []
    mapped: dict[str, str] = {}
    for index in ("", "_2", "_3"):
        params.append(Param(
            name=f"{item}{index}", ty={"type": "string"}, required=not index, source_policy=SourcePolicy.PAGE_OPTION,
            description=f"{'another ' if index else 'the '}{item} to order: the id of a row of the {item} list"))
        params.append(Param(
            name=f"quantity{index}", ty={"type": "integer", "minimum": 1}, source_policy=SourcePolicy.GOAL,
            description=f"how many of {item}{index} (1 if left out)"))
    params.append(Param(name="delivery", ty={"type": "string"}, source_policy=SourcePolicy.MODEL_CHOICE,
                        description="the delivery or shipping option to tick, in a word the checkout page uses"))
    if counted:
        mapped["quantity"] = inputs[counted]
    orders = tuple(u for u, label in links.items()
                   if "order" in {_NOUNS.get(w) for w in words_of(f"{urlsplit(u).path} {label}")})
    binding = FormBinding(page=spot.page.replace("{id}", "{" + item + "}"),
                          action=spot.form.action, inputs=mapped, cart=cart, readback=orders[:2], record="order_number")
    return _draft("place_order", OperationVerb.SUBMIT, "order", SideEffect.FINANCIAL, spot, params, binding,
                  f"Order {item}s: adds them to the cart, checks out and shows the total before anything is paid. "
                  "No extras are ticked")


def query_slots(url: str) -> dict[str, str]:
    return {k: v for k, v in parse_qsl(urlsplit(url).query) if v}
