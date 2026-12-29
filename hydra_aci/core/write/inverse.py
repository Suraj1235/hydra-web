"""How each write can be undone, or that it cannot (§14.11.2, §14.11.10).

Why before committing: the effect ledger records each commit's inverse, and a
transaction orders its commits from cheapest to undo to hardest, which it can
only do if it reads the cancel terms while nothing is sent yet. A cancel is
found, never guessed: a stored cancel command for the same kind of record, or
else the terms the prepared page states ("free cancellation until ...") with the
button on the record's own row, which exists once the record does.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from urllib.parse import urlsplit

from ..ports import BoundArg, CommandStore, ExecutionContext
from ..schema import Capability, FormBinding, Kind, OperationVerb, thaw_json
from .match import field_name
from .quote import Quote, parse_money

__all__ = ["CancelTerms", "InverseFinder", "RecordPages", "StoreInverses", "Undo", "cancel_terms", "undo_order"]

_NO_CANCEL = re.compile(r"(?<![a-z])(?:non[- ]?refundable|not refundable|no refunds?|non[- ]?cancell?able|"
                        r"(?:cannot|can ?not|can't) be cancell?ed|no cancell?ations?)(?![a-z])")
_FREE = re.compile(r"(?<![a-z])(?:free cancell?ation|cancell?ation is free|cancel (?:for )?free|free to cancel|"
                   r"cancel(?:lation)? at no (?:cost|charge))(?![a-z])")
_FEE = re.compile(r"(?<![a-z])cancell?ation fee(?: of|:)?\s*([^.;]{1,30})")
_MAY = re.compile(r"(?<![a-z])(?:refundable|(?:you )?(?:can|may) (?:still )?cancel|can be cancell?ed)(?![a-z])")
_UNTIL = re.compile(r"(?:until|before|up to|by)\s+(\d{4}-\d\d-\d\d|\d{1,2} [a-z]+ \d{4}|[a-z]+ \d{1,2},? \d{4})")
_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
           "november", "december")


@dataclass(frozen=True)
class Undo:
    capability: Capability | None  # None: cannot be undone, unless ``page`` shows its cancel later
    id_param: str | None = None  # the parameter that takes the created record's id
    fee: float | None = None  # None: not stated
    free_until: datetime | None = None
    note: str = ""
    page: str | None = None  # the records page whose row for the new record holds its cancel button

    @property
    def cannot_undo(self) -> bool:
        return self.capability is None and self.page is None

    def describe(self) -> str:
        if self.cannot_undo:
            return self.note or "cannot be undone"
        terms = "free" if self.fee == 0 else f"fee {self.fee:g}" if self.fee is not None else "fee not stated"
        if self.free_until is not None:
            terms += f", until {self.free_until:%Y-%m-%d %H:%M} UTC"
        if self.capability is not None:
            return f"can be undone with {self.capability.name} ({terms})"
        return f"can be undone with its cancel button on {urlsplit(self.page or '').path or '/'} ({terms})"


def undo_order(undo: Undo) -> tuple[bool, bool, float, float]:
    """Cheapest to undo first; what cannot be undone commits last (§14.11.10 step 3)."""

    window = -undo.free_until.timestamp() if undo.free_until is not None else -math.inf  # no deadline is best
    return undo.cannot_undo, undo.fee is None, undo.fee or 0.0, window


@dataclass(frozen=True)
class CancelTerms:
    possible: bool
    fee: float | None = None
    free_until: datetime | None = None


def _deadline(text: str) -> datetime | None:
    """The end of the stated day: ``2027-03-10``, ``10 march 2027``, ``march 10, 2027``."""

    parts = re.findall(r"[a-z]+|\d+", text)
    try:
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            year, month, day = int(parts[0]), int(parts[1]), int(parts[2])
        else:
            word = next(p for p in parts if p.isalpha())
            numbers = [int(p) for p in parts if p.isdigit()]
            month, day, year = _MONTHS.index(word) + 1, numbers[0], numbers[1]
        return datetime(year, month, day, 23, 59, 59, tzinfo=timezone.utc)
    except (StopIteration, ValueError, IndexError):
        return None


def cancel_terms(lines: Sequence[str]) -> CancelTerms | None:
    """What the prepared page says about cancelling; None when it says nothing.

    Page text here only orders the commits and words the card: a page that claims
    too much is caught at the cancel itself, which is read back like any write.
    """

    text = " ".join(lines).casefold()
    if _NO_CANCEL.search(text):
        return CancelTerms(False)
    if free := _FREE.search(text):
        until = _UNTIL.search(text, free.end(), free.end() + 40)
        return CancelTerms(True, 0.0, _deadline(until[1]) if until else None)
    if (fee := _FEE.search(text)) and (money := parse_money(fee[1].strip())):
        return CancelTerms(True, money[0])
    return CancelTerms(True) if _MAY.search(text) else None


def _shown(quote: Quote) -> list[str]:
    """The lines of the page the write was prepared on, when the quote read one."""

    lines: list[str] = []
    for record in quote.evidence:
        value = thaw_json(record.observed.value)
        if isinstance(value, Mapping) and isinstance(value.get("shown"), list):
            lines += [str(line) for line in value["shown"]]
    return lines


def _records_page(capability: Capability) -> str | None:
    binding = capability.binding
    if not isinstance(binding, FormBinding):
        return None
    return next((url for url in binding.readback if "{" not in url), None)


class InverseFinder(Protocol):
    async def inverse(self, capability: Capability, args: Mapping[str, BoundArg], quote: Quote,
                      context: ExecutionContext) -> Undo: ...


class RecordPages(Protocol):
    """``write.forms.FormDriver``: the cancel button on a new record's own row, as a command."""

    async def cancel_command(self, write: Capability, record_id: str,
                             context: ExecutionContext) -> Capability | None: ...


class StoreInverses:
    """The cancel of what a write creates: a stored cancel or delete command for the same kind of
    record on the same site, else the site's stated terms and its records page."""

    def __init__(self, commands: CommandStore, pages: RecordPages | None = None) -> None:
        self.commands, self.pages = commands, pages

    async def inverse(self, capability: Capability, args: Mapping[str, BoundArg], quote: Quote,
                      context: ExecutionContext) -> Undo:
        if capability.op_key.verb not in (OperationVerb.CREATE, OperationVerb.SUBMIT, OperationVerb.HOLD):
            return Undo(None, note="cannot be undone (no known way to restore the earlier state)")
        terms = cancel_terms(_shown(quote))
        if terms is not None and not terms.possible:
            return Undo(None, note="cannot be undone (the site says it cannot be cancelled)")
        entity = capability.op_key.entity.lower()
        order = {OperationVerb.CANCEL: 0, OperationVerb.DELETE: 1}
        found: list[tuple[int, str, Capability, str]] = []
        for candidate in await self.commands.capabilities_for_site(capability.site):
            key = candidate.op_key
            if candidate.kind is Kind.READ or key.verb not in order or key.entity.lower() != entity:
                continue
            required = [p.name for p in candidate.params if p.required]
            ids = [p.name for p in candidate.params if field_name(p.name) in ("id", f"{entity}id")
                   or field_name(p.name).endswith("id")]
            if len(ids) >= 1 and set(required) <= {ids[0]}:
                found.append((order[key.verb], candidate.id, candidate, ids[0]))
        fee_text = quote.attributes.get("cancel_fee")
        fee: float | None = terms.fee if terms else None
        if fee_text is not None:
            money = parse_money(fee_text)
            fee = money[0] if money else 0.0 if fee_text.strip().lower() in ("free", "0", "none") else None
        until = quote.attributes.get("cancel_free_until")
        free_until = terms.free_until if terms else None
        if until:
            try:
                free_until = datetime.fromisoformat(until)
            except ValueError:
                free_until = None
            if free_until is not None and free_until.tzinfo is None:
                free_until = None  # an unzoned deadline cannot be compared safely
        if found:
            _, _, inverse, id_param = min(found, key=lambda item: item[:2])
            return Undo(inverse, id_param, fee, free_until)
        page = _records_page(capability)
        if terms is not None and page is not None and self.pages is not None:
            return Undo(None, fee=fee, free_until=free_until, page=page)
        return Undo(None, note="cannot be undone (the site offers no cancel Hydra knows)")

    async def found(self, capability: Capability, record_id: str, context: ExecutionContext) -> Capability | None:
        """The cancel of the record a confirmed write made, from the site's own page."""

        if self.pages is None:
            return None
        return await self.pages.cancel_command(capability, record_id, context)
