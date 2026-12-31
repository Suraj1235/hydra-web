"""What the site says the write would do, read before the card and again before the send.

Why: §14.7 binds values into the write (price, total, date), and Table 80 makes
a bound value "always revalidated". A quoter reads them from the prepared state
without sending anything. It also reports the basket (lines, add-ons, consents,
recurrence) so the commit guard compares structure, never page wording (§16.6.3).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from urllib.parse import urljoin
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..ports import BoundArg, Clock, CommandStore, ExecutionContext, Executor, ExpectedRequest, IdSource, Snapshot
from ..safety import Basket, Line, field_kind
from ..schema import (ActionSummary, Capability, Evidence, FormBinding, FreshnessClass, Kind, Observation,
                      OperationVerb, SideEffect, SourceRef, TimedValue, Verdict, jsonable)
from .errors import WriteRefused

__all__ = ["NoQuoter", "PageQuoter", "Quote", "Quoter", "RecordQuoter", "find_total", "parse_money"]

# A field that names who receives a write, and the argument names that do.
_ADDRESSEE_FIELD = re.compile(r"^(?:to|cc|bcc)$|recipient|payee|beneficiary|\biban\b|\bsend to\b", re.I)
_ADDRESSEE_ARGS = frozenset({"to", "recipient", "recipients", "email", "phone", "iban", "account_id", "payee"})
_COUNTS = frozenset({"quantity", "tickets", "seats", "hours", "nights", "days"})
_PER = {"hours": "hour", "nights": "night", "days": "day"}  # a price stated per such unit


@dataclass(frozen=True)
class Quote:
    values: tuple[TimedValue, ...] = ()  # site-read values bound into the write
    basket: Basket | None = None
    requests: tuple[ExpectedRequest, ...] = ()  # what the commit will send, when the quoter can see it
    attributes: Mapping[str, str] = field(default_factory=dict)  # variant shown: size, colour, date, class...
    evidence: tuple[Evidence, ...] = ()  # new records behind the values (not yet stored)

    def value(self, name: str) -> Any:
        return next((v.value for v in self.values if v.name == name), None)


class Quoter(Protocol):
    """Read the prepared state; send nothing that changes anything."""

    async def quote(self, capability: Capability, args: Mapping[str, BoundArg],
                    context: ExecutionContext) -> Quote: ...


class NoQuoter:
    """For commands whose request is fully described by their arguments."""

    async def quote(self, capability: Capability, args: Mapping[str, BoundArg],
                    context: ExecutionContext) -> Quote:
        return Quote()


_CURRENCY = {"CHF": "CHF", "EUR": "EUR", "USD": "USD", "GBP": "GBP", "JPY": "JPY", "INR": "INR", "€": "EUR",
             "$": "USD", "£": "GBP", "¥": "JPY", "₹": "INR", "FR.": "CHF"}
_CUR = r"(?:CHF|EUR|USD|GBP|JPY|INR|Fr\.|€|\$|£|¥|₹)"
_AMOUNT = r"\d{1,3}(?:[,.' \u00a0\u202f]\d{3})*(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"
_MONEY = re.compile(rf"(?P<pre>{_CUR})\s?(?P<a>{_AMOUNT})|(?P<b>{_AMOUNT})\s?(?P<post>{_CUR})")
_TOTAL_LINE = re.compile(r"(?i)\b(?:grand\s+total|order\s+total|total\s+(?:price|amount|due|to\s+pay)|total|"
                         r"gesamtbetrag|gesamt|montant\s+total|importe\s+total|totale)\b")


# What follows is another figure the total is held against, not the total.
_COMPARED = re.compile(r"(?i)\(\s*(?:now|was|currently|previously|before|instead of)\b|\b(?:instead of|previously|was)\s")


def _number(text: str) -> float:
    raw = re.sub(r"[ '\u00a0\u202f]", "", text)
    if "," in raw and "." in raw:
        decimal = "," if raw.rfind(",") > raw.rfind(".") else "."
        raw = raw.replace("." if decimal == "," else ",", "").replace(decimal, ".")
    elif "," in raw or "." in raw:
        separator = "," if "," in raw else "."
        head, _, tail = raw.rpartition(separator)
        raw = raw.replace(separator, "") if len(tail) == 3 and head not in ("", "0") else raw.replace(separator, ".")
    return float(raw)


def parse_money(text: str) -> tuple[float, str] | None:
    """The last amount with a currency in ``text``, as (amount, ISO code)."""

    found = list(_MONEY.finditer(text))
    if not found:
        return None
    last = found[-1]
    symbol = (last["pre"] or last["post"]).upper()
    return _number(last["a"] or last["b"]), _CURRENCY[symbol]


def amounts(text: str) -> set[tuple[float, str]]:
    """Every distinct amount with a currency in ``text``."""

    found = set()
    for match in _MONEY.finditer(text):
        symbol = (match["pre"] or match["post"]).upper()
        found.add((_number(match["a"] or match["b"]), _CURRENCY[symbol]))
    return found


def find_total(text: str) -> tuple[float, str] | None:
    """The page's total: the last line naming a total with an amount (never a subtotal)."""

    found: tuple[float, str] | None = None
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = _TOTAL_LINE.search(line)
        if match is None:
            continue
        # The amount sits after the word, or on the next line in a table layout.
        rest = _COMPARED.split(line[match.end():], maxsplit=1)[0]  # "new total CHF 532 (now CHF 415)"
        money = parse_money(rest) or (parse_money(lines[index + 1]) if index + 1 < len(lines) and not rest.strip(" :")
                                      else None)
        if money is not None:
            found = money
    return found


class FormRequests:
    """What a press would send, read from the pressed button's own form (as form commands derive theirs)."""

    async def quote(self, capability: Capability, args: Mapping[str, BoundArg],
                    context: ExecutionContext) -> Quote:
        form_of = getattr(context.page, "form_of", None)
        targets = [s.human.target for s in capability.steps if s.human is not None and s.human.target is not None]
        if form_of is None or context.page is None or not targets:
            return Quote()
        found = await context.page.resolve(targets[-1], write=True)
        form = await form_of(found.handle) if found.handle is not None else None
        if not form or str(form.get("method", "get")).upper() == "GET":
            return Quote()  # a script's button: what it sends is unknown, so it is not pressed
        address = urljoin(await context.page.url(), str(form.get("action") or ""))
        sent = {str(a.value) for a in args.values()}
        body = {str(f["name"]): f["value"] for f in form.get("fields", ())
                if f.get("name") and str(f.get("value")) in sent}
        return Quote(requests=(ExpectedRequest(str(form["method"]).upper(), address, body),))


class PageQuoter:
    """The total and every ticked extra, read from the settled review page."""

    def __init__(self, *, clock: Clock, ids: IdSource, requests: Quoter | None = None) -> None:
        self.clock, self.ids = clock, ids
        self._requests = requests  # an optional reader of the form's would-be request (page/)

    async def quote(self, capability: Capability, args: Mapping[str, BoundArg],
                    context: ExecutionContext) -> Quote:
        if context.page is None:
            raise LookupError("no page to read the prepared state from")
        snapshot: Snapshot = await context.page.snapshot()
        total = find_total(snapshot.text)
        lines, consents, recurring = self._ticked(snapshot)
        now = self.clock.now()
        evidence_id = self.ids.new_id("ev")
        shown: dict[str, Any] = {"total": {"amount": total[0], "currency": total[1]}} if total else {}
        evidence = Evidence(
            id=evidence_id, node=context.node_id, step=context.step, at=now, read_at=now, rung=capability.rung,
            capability=capability.id, action=ActionSummary(verb="read", description="the prepared write"),
            observed=Observation(kind="value", value={**shown, "ticked": [line.name for line in lines]},
                                 page_state=snapshot.state),
            source=SourceRef(url=snapshot.url or None))
        values: tuple[TimedValue, ...]
        values = (TimedValue(name="total", value=shown["total"], class_=FreshnessClass.PRICE, read_at=now,
                             evidence=evidence_id),) if total else ()
        values += tuple(TimedValue(name=name, value=who, class_=FreshnessClass.WRITE_BOUND, read_at=now,
                                   evidence=evidence_id) for name, who in self._recipients(capability, args, snapshot))
        basket = Basket(lines=tuple(lines), total=total[0] if total else None, currency=total[1] if total else None,
                        recurring=recurring, consents=frozenset(consents))
        requests: tuple[ExpectedRequest, ...] = ()
        if self._requests is not None:
            requests = (await self._requests.quote(capability, args, context)).requests
        return Quote(values=values, basket=basket, requests=requests, evidence=(evidence,))

    @staticmethod
    def _recipients(capability: Capability, args: Mapping[str, BoundArg], snapshot: Snapshot) -> list[tuple[str, str]]:
        """Who receives the press, as the page's fields say (SCH-100); bound, so a change is shown again.

        A payment or change with no such field goes to the site itself. A message nobody can be named for is refused.
        """

        named = [str(e.value) for e in snapshot.elements
                 if e.descriptor.role in ("textbox", "searchbox", "combobox", "spinbutton") and e.value
                 and _ADDRESSEE_FIELD.search((e.descriptor.name or "").strip(" :*"))]
        if not named and capability.side_effect is SideEffect.SEND:
            if _ADDRESSEE_ARGS & set(args):
                return []  # the card already lists the argument that names them
            raise WriteRefused(f"{capability.name} is not sent: the page does not show who would receive it")
        if not named:
            named = [capability.site]
        return [("recipient" if i == 0 else f"recipient {i + 1}", who) for i, who in enumerate(named)]

    @staticmethod
    def _ticked(snapshot: Snapshot) -> tuple[list[Line], list[str], bool]:
        lines: list[Line] = []
        consents: list[str] = []
        recurring = False
        for element in snapshot.elements:
            role = element.descriptor.role
            if role not in ("checkbox", "switch", "radio") or str(element.value).lower() != "true":
                continue
            name = element.descriptor.name or "an unnamed box"
            kind = field_kind(name)
            if kind == "a recurring charge":
                recurring = True
                lines.append(Line(name=name, kind="subscription"))
            elif kind in ("an add-on", "a fee"):
                money = parse_money(name)
                lines.append(Line(name=name, kind="addon" if kind == "an add-on" else "fee",
                                  amount=money[0] if money else None))
            elif role != "radio":
                # Every other ticked box agrees to something ("weekly offers"): the person sees it.
                consents.append(name)
        return lines, consents, recurring


def _row_of(rows: Sequence[Mapping[str, TimedValue]], wanted: set[str]) -> Mapping[str, TimedValue]:
    """The one row whose id is one the write names."""

    matching = [row for row in rows
                if any(n.rsplit(".", 1)[-1].lower() == "id" and str(v.value) in wanted for n, v in row.items())]
    return matching[0] if len(matching) == 1 else {}


class RecordQuoter:
    """What a published write buys and costs: the record it names, and its listed price times the count.

    A request binding has no review page, so both come from the site's own get command
    for that record, read before the card and again before the send. With no count,
    record or price there is no total: the card then shows none, and nothing is
    computed from a guess. A page write is quoted from its page (``pages``).
    """

    def __init__(self, commands: CommandStore, executor: Executor, *, pages: Quoter | None = None,
                 forms: Quoter | None = None) -> None:
        self.commands, self.executor, self.pages, self.forms = commands, executor, pages, forms

    async def reader_for(self, capability: Capability,
                         args: Mapping[str, BoundArg]) -> tuple[Capability, dict[str, BoundArg], int] | None:
        """``(get command, its arguments, the count)`` for a write naming one record and one count."""

        if capability.binding is None or isinstance(capability.binding, FormBinding):  # a form quotes itself
            return None
        flat = {re.sub(r"[^a-z0-9]", "", name.lower()): arg for name, arg in args.items()}
        counts = [(name, arg.value) for name, arg in flat.items()
                  if name in _COUNTS and type(arg.value) is int and arg.value > 0]
        ids = {name[:-2]: arg for name, arg in flat.items() if name.endswith("id") and arg.value is not None}
        if len(counts) != 1:
            return None
        listed: tuple[Capability, dict[str, BoundArg], int] | None = None
        for candidate in sorted(await self.commands.capabilities_for_site(capability.site), key=lambda c: c.id):
            if candidate.kind is not Kind.READ or candidate.side_effect.is_write:
                continue
            entity = candidate.op_key.entity.lower()
            required = [p.name for p in candidate.params if p.required]
            if candidate.op_key.verb is OperationVerb.GET and entity in ids and len(required) == 1:
                return candidate, {required[0]: ids[entity]}, counts[0][1]
            if listed is None and candidate.op_key.verb is OperationVerb.LIST and not required \
                    and (entity in ids or any(stem and stem in candidate.name.lower() for stem in ids)):
                listed = candidate, {}, counts[0][1]  # no get command: the record's row in the list
        return listed

    async def quote(self, capability: Capability, args: Mapping[str, BoundArg],
                    context: ExecutionContext) -> Quote:
        if isinstance(capability.binding, FormBinding) and self.forms is not None:
            return await self.forms.quote(capability, args, context)
        if capability.binding is None and self.pages is not None:
            return await self.pages.quote(capability, args, context)
        picked = await self.reader_for(capability, args)
        if picked is None:
            return Quote()
        reader, given, count = picked
        result = await self.executor.run(reader, given, context)
        if result.verdict is Verdict.FAILED:
            raise LookupError(f"could not read the price with {reader.name}: {result.detail}"[:300])
        wanted = {str(a.value) for n, a in args.items() if n.lower().endswith("id") and a.value is not None}
        if reader.op_key.verb is OperationVerb.LIST:  # its own values are about the list, not the record
            row = _row_of(result.rows, wanted)
        else:
            row = result.values or (result.rows[0] if len(result.rows) == 1 else {})
        fields = {name.rsplit(".", 1)[-1].lower().replace("_", ""): value for name, value in row.items()}
        entity = reader.op_key.entity.lower()
        named = tuple(  # what the id stands for, so the person sees what they are approving
            TimedValue(name=f"{entity}_{name}", value=jsonable(fields[name].value), class_=FreshnessClass.WRITE_BOUND,
                       read_at=fields[name].read_at, evidence=fields[name].evidence)
            for name in ("title", "name", "date") if name in fields)
        per = next((_PER[n] for n in (re.sub(r"[^a-z0-9]", "", k.lower()) for k in args) if n in _PER), None)
        price = fields.get("price") or fields.get("unitprice") or (
            next((v for n, v in fields.items() if per and (n.endswith("per" + per) or n == "rate")), None))
        if price is None:
            return Quote(values=named, evidence=result.evidence)
        shown: Any = jsonable(price.value)
        currency_value = fields.get("currency") or result.values.get("currency")  # a list states it once
        stated: Any = jsonable(currency_value.value) if currency_value is not None else None
        amount, currency = (shown.get("amount"), shown.get("currency", stated)) if isinstance(shown, Mapping) \
            else (shown, stated)
        if isinstance(amount, bool) or not isinstance(amount, (int, float)):
            return Quote(values=named, evidence=result.evidence)
        money = {"currency": str(currency)} if currency else {}
        values = tuple(TimedValue(name=name, value={"amount": value, **money}, class_=FreshnessClass.PRICE,
                                  read_at=price.read_at, evidence=price.evidence)
                       for name, value in (("unit_price", amount), ("total", round(amount * count, 2))))
        return Quote(values=named + values, evidence=result.evidence)
