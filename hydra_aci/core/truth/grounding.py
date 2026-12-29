"""Every number, entity and quote in a sentence must appear in the records it cites (§17.2).

Why deterministic: a weak model reports a price from another row or a currency it
saw elsewhere in fluent words. LLM judges disagree with themselves; a lexical
check does not. It does not judge whether a sentence follows from its sources
(§17.2.4), only that its facts are in them. A failed sentence is removed and
listed with the reason, never corrected in place.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..ports import Grounding, Sentence
from ..schema import Evidence, constants, thaw_json
from .numbers import Token, tokens

__all__ = ["Conflict", "EvidenceGrounder", "entities", "is_dump"]


@dataclass(frozen=True)
class Conflict:
    """Two sources disagree on a value (marked by the reconcile step, §18.1.2)."""

    field: str
    values: tuple[Any, ...]
    evidence: tuple[str, ...]


_QUOTE = re.compile(r"\"([^\"\n]{3,})\"|“([^”\n]{3,})”|«\s*([^»\n]{3,}?)\s*»|„([^“”\n]{3,})[“”]")
_DISAGREE = re.compile(r"\b(?:but|while|whereas|however|disagree|differ|conflict|another|other source|according|"
                       r"versus|vs|or|although|though|not agree)\b", re.I)
# Capitalised words that are not names when they start a sentence or stand alone.
_COMMON = frozenset("""a about above across after again against all also although am an and another any are around as at
available be because been before being below best better between both but by can cheap cheaper cheapest check
choose chosen compared confirmed could currently date day days delivery departure arrival details did do does done
due during each earliest either else enough even every everything except expect fare fares fast faster fastest
few final find first flight flights following for found free from full further get given good great had has have
he her here hers him his hotel hotels how however i if in included including into is it its itself just last later
latest least less like listed low lower lowest many may me might more most much must my near need neither never
new next no none nor not note nothing now of off offer offers often on once one only onto open option options or
order orders other others otherwise our out over overall page per plan plus price prices probably product
products quite rather read reading really result results same saved see selected sent several shall shipping she
should shown since so sold some something still stock such sure take tax than that the their them then there
therefore these they thing this those though through thus time times to today together tomorrow too total two
under unless until up upon us use used value values very via was we well were what when where whether which while
who whom whose why will with within without would yes yet you your added all arrives book booked booking cancel
cancelled change changed cost costs amount room rooms night nights seat seats ticket tickets item items message
receipt invoice payment paid refund refunded account balance status return returns returned train bus car cars
rate rates review reviews rating ratings source sources summary""".split())
_NOT_ENTITY = frozenset("""chf eur usd gbp jpy inr am pm ok january february march april may june july august
september october november december jan feb mar apr jun jul aug sep sept oct nov dec monday tuesday wednesday
thursday friday saturday sunday mon tue wed thu fri sat sun""".split())
_PHRASE = re.compile(r"(?<![\w@./-])[A-ZÀ-ÖØ-Þ][\w’'&.-]*(?:[ \t]+(?:(?:of|de|del|da|di|du|la|le|von|van|der|den|am|"
                     r"&)[ \t]+)?[A-ZÀ-ÖØ-Þ0-9][\w’'&.-]*)*")
_SENTENCE_START = re.compile(r"(?:^|[.!?:]\s+|\n\s*|[(\[\"“])$")


def _fold(text: str) -> str:
    flat = unicodedata.normalize("NFKD", text)
    flat = "".join(c for c in flat if not unicodedata.combining(c)).casefold()
    return " " + " ".join(re.findall(r"[^\W_]+", flat)) + " "


def entities(sentence: str) -> list[str]:
    """Names the sentence asserts: capitalised phrases that are not ordinary words."""

    found: list[str] = []
    for match in _PHRASE.finditer(sentence):
        words = [w.strip(".'’-") for w in match.group().split()]
        words = [w for w in words if w]
        if words and _SENTENCE_START.search(sentence[: match.start()]):
            while words and (words[0].casefold() in _COMMON or words[0].casefold() in _NOT_ENTITY):
                words = words[1:]
        words = [w for w in words if w.casefold() not in _NOT_ENTITY]
        while words and not words[0][0].isalpha():  # "CHF 1,299" is an amount, not a name
            words = words[1:]
        if words and not all(w.casefold() in _COMMON for w in words):
            phrase = " ".join(words)
            found.append(re.sub(r"[’']s$", "", phrase))
    return found


_MONEY_FIELDS = ("price", "total", "amount", "fare", "cost", "fee", "rate", "balance", "tax", "charge", "deposit",
                 "discount", "value", "paid", "refund")
_PERCENT_FIELDS = ("percent", "pct", "rate", "discount", "ratio", "share", "%")


@dataclass(frozen=True)
class _Number:
    value: float
    currency: str | None
    observed: bool
    key: str | None  # the field or unit it was read under
    percent: bool = False

    def fits(self, kind: str) -> bool:
        """A price claim rests on a price, never on "11 hours"; a percentage on a percentage."""

        if kind == "money":
            return self.currency is not None or self.key is None or any(w in self.key for w in _MONEY_FIELDS)
        if kind == "percent":
            return self.percent or self.key is None or any(w in self.key for w in _PERCENT_FIELDS)
        return True


@dataclass
class _Facts:
    numbers: list[_Number] = field(default_factory=list)
    keyed: dict[str, set[float]] = field(default_factory=dict)  # unit or field -> values
    dates: set[str] = field(default_factory=set)
    times: set[str] = field(default_factory=set)
    currencies: set[str] = field(default_factory=set)
    texts: list[str] = field(default_factory=list)  # for quotes, as written
    corpus: list[str] = field(default_factory=list)  # folded, for names

    def number(self, value: float, *, key: str | None = None, currency: str | None = None,
               observed: bool = True, percent: bool = False) -> None:
        self.numbers.append(_Number(value, currency, observed, key, percent))
        if key:
            self.keyed.setdefault(key, set()).add(value)

    def text(self, value: str, *, observed: bool, key: str | None = None) -> None:
        self.texts.append(value)
        self.corpus.append(_fold(value))
        for token in tokens(value):
            self.take(token, key=key, observed=observed)

    def take(self, token: Token, *, key: str | None, observed: bool) -> None:
        if token.kind == "date" and token.key:
            self.dates.add(token.key)
        elif token.kind == "time" and token.key:
            self.times.add(token.key)
        elif token.value is not None and (observed or token.kind == "number" and abs(token.value) <= 20):
            if token.currency:
                self.currencies.add(token.currency)
            self.number(token.value, key=token.unit or key, currency=token.currency, observed=observed,
                        percent=token.kind == "percent")


def _field(name: str) -> str:
    word = re.sub(r"\[\d*\]", "", name).rsplit(".", 1)[-1].lower()
    return word[:-1] if len(word) > 3 and word.endswith("s") else word


def _walk(facts: _Facts, value: Any, key: str | None, *, observed: bool, scale: float | None) -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, (int, float)):
        if observed or abs(value) <= 20:  # a parameter's price is not a price seen
            facts.number(float(value), key=key, observed=observed)
            if scale:
                facts.number(float(value) / scale, key=key, observed=observed)
    elif isinstance(value, str):
        facts.text(value, observed=observed, key=key)
    elif isinstance(value, Mapping):
        currency = value.get("currency")
        if isinstance(currency, str):
            facts.currencies.add(currency.upper())
            amount = value.get("amount")
            if isinstance(amount, (int, float)) and observed:
                facts.number(float(amount), key=key, currency=currency.upper())
        for name, child in value.items():
            facts.corpus.append(_fold(str(name)))
            _walk(facts, child, _field(str(name)), observed=observed, scale=scale)
    elif isinstance(value, (list, tuple)):
        if observed:
            facts.number(float(len(value)), key=key, observed=observed)  # a count of what was seen
        for child in value:
            _walk(facts, child, key, observed=observed, scale=scale)


def _gather(records: Iterable[Evidence], scale_of: Callable[[Evidence], float | None] | None) -> _Facts:
    facts = _Facts()
    for record in records:
        scale = scale_of(record) if scale_of else None
        _walk(facts, thaw_json(record.observed.value), None, observed=True, scale=scale)
        for text in (record.observed.text, record.verbatim.text if record.verbatim else None):
            if text:
                facts.text(text, observed=True)
        for arg in record.action.args:
            _walk(facts, thaw_json(arg.value), _field(arg.name), observed=False, scale=None)
        if record.source.url:
            facts.corpus.append(_fold(record.source.url))
    return facts


def _anchor(token: Token, facts: _Facts) -> str | None:
    """Why this token is not in the records, or None when it is."""

    if token.kind == "date":
        key = token.key or ""
        if any(d == key or d.endswith("-" + key) or key.endswith("-" + d) for d in facts.dates):
            return None
        return f"the date {token.text} is not in the cited records"
    if token.kind == "time":
        return None if token.key in facts.times else f"the time {token.text} is not in the cited records"
    assert token.value is not None
    money = token.kind == "money"
    wanted = {token.value} | ({token.alternate} if token.alternate is not None else set())
    matches = [n for n in facts.numbers
               if (n.observed or not money) and n.fits(token.kind) and any(abs(n.value - w) < 0.005 for w in wanted)]
    if matches:
        if money and token.currency:
            currencies = {n.currency for n in matches if n.currency} or facts.currencies
            if currencies and token.currency not in currencies:
                return f"{token.text}: the records say {'/'.join(sorted(currencies))}, not {token.currency}"
        return None
    # The record's own notation, as a whole number (never a slice of "14:30" or "1,299").
    verbatim = re.compile(rf"(?<![\d.,:'-]){re.escape(token.text)}(?![\d.,:'-]*\d)")
    if any(verbatim.search(text) for text in facts.texts):
        return None
    said = facts.keyed.get(token.unit or "")
    if said:
        values = ", ".join(f"{v:g}" for v in sorted(said))
        return f"{token.text} contradicts its source, which says {values} {token.unit}"
    return f"{token.text} is not in the cited records"


def _named(name: str, facts: _Facts) -> bool:
    folded = _fold(name)
    if any(folded in text for text in facts.corpus):
        return True
    words = folded.split()
    singular = [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words]
    return any(all(f" {w} " in text or f" {s} " in text for w, s in zip(words, singular)) for text in facts.corpus)


def _without_figures(name: str) -> str:
    """``name`` without the numbers a composed sentence put after it ("Skillet 4.6" -> "Skillet")."""

    words = name.split()
    while len(words) > 1 and re.fullmatch(r"\d+(?:\.\d+)?", words[-1]):
        words = words[:-1]
    return " ".join(words)


class EvidenceGrounder:
    """:class:`hydra_aci.core.ports.Grounder`."""

    def __init__(self, *, conflicts: Sequence[Conflict] = (),
                 scale_of: Callable[[Evidence], float | None] | None = None) -> None:
        self.conflicts = tuple(conflicts)
        self.scale_of = scale_of

    def ground(self, sentences: Sequence[Sentence], evidence: Mapping[str, Evidence]) -> Grounding:
        kept: list[Sentence] = []
        removed: list[tuple[Sentence, str]] = []
        for sentence in sentences:
            reason = self.reason(sentence, evidence)
            if reason is None:
                kept.append(sentence)
            else:
                removed.append((sentence, reason))
        return Grounding(tuple(kept), tuple(removed))

    def reason(self, sentence: Sentence, evidence: Mapping[str, Evidence]) -> str | None:
        if not sentence.evidence:
            return "it cites no record"
        cited = [evidence[i] for i in sentence.evidence if i in evidence]
        if len(cited) != len(sentence.evidence):
            return "it cites a record that does not exist"
        facts = _gather(cited, self.scale_of)
        text = sentence.text
        for match in _QUOTE.finditer(text):
            quote = " ".join(next(g for g in match.groups() if g).split())
            if not any(quote in " ".join(span.split()) for span in facts.texts):
                return f"the quote “{quote[:80]}” is not in the cited text"
        unquoted = _QUOTE.sub(" ", text)
        for token in tokens(unquoted):
            reason = _anchor(token, facts)
            if reason:
                return reason
        for name in entities(unquoted):
            # "Cast Iron Skillet 4.6": every figure is checked on its own above, so a name may end before it.
            if not _named(name, facts) and not _named(_without_figures(name), facts):
                return f"{name} is not in the cited records"
        return self._one_side(sentence)

    def _one_side(self, sentence: Sentence) -> str | None:
        for conflict in self.conflicts:
            if not set(sentence.evidence) & set(conflict.evidence) or _DISAGREE.search(sentence.text):
                continue
            stated = [v for v in conflict.values if re.search(rf"(?<![\w.]){re.escape(str(v))}(?![\w.]*\d)",
                                                              sentence.text)]
            if len(stated) == 1:
                return (f"sources disagree on {conflict.field} ({', '.join(map(str, conflict.values))}) "
                        "and the sentence states one as fact")
        return None


def is_dump(text: str, evidence: Mapping[str, Evidence]) -> bool:
    """Mostly copied page text past 900 characters: refused as an answer, returned as an extract."""

    if len(text) <= constants.DUMP_REFUSAL_CHARS:
        return False
    words = _fold(text).split()
    if len(words) < 8:
        return False
    sources = [_fold(t) for record in evidence.values()
               for t in (record.observed.text, record.verbatim.text if record.verbatim else None) if t]
    copied = sum(1 for i in range(len(words) - 7) if any(" " + " ".join(words[i:i + 8]) + " " in s for s in sources))
    return copied >= 0.6 * (len(words) - 7)
