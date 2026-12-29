"""Amounts, currencies, price bounds and ranges from the goal's words."""

from __future__ import annotations

import re
from collections.abc import Iterator

from .entity import Entity, Source
from .numbers import AMOUNT, ENGLISH, MULTIPLIER, multiplier, parse_amount

SYMBOLS = {"us$": "USD", "a$": "AUD", "c$": "CAD", "r$": "BRL", "$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY",
           "₹": "INR", "₩": "KRW", "₽": "RUB", "₺": "TRY", "₪": "ILS", "฿": "THB", "₫": "VND", "zł": "PLN",
           "chf": "CHF", "sfr": "CHF", "rs.": "INR", "rs": "INR", "usd": "USD", "eur": "EUR", "gbp": "GBP",
           "inr": "INR", "jpy": "JPY", "cny": "CNY", "rmb": "CNY", "cad": "CAD", "aud": "AUD", "sek": "SEK",
           "nok": "NOK", "dkk": "DKK", "brl": "BRL", "sgd": "SGD", "hkd": "HKD", "nzd": "NZD", "mxn": "MXN",
           "zar": "ZAR", "aed": "AED", "krw": "KRW", "pln": "PLN"}
_WORD_CURRENCY = {"dollar": "USD", "dollars": "USD", "bucks": "USD", "dolares": "USD", "dolar": "USD",
                  "euro": "EUR", "euros": "EUR", "pound": "GBP", "pounds": "GBP", "quid": "GBP", "franc": "CHF",
                  "francs": "CHF", "franken": "CHF", "franchi": "CHF", "rupee": "INR", "rupees": "INR",
                  "yen": "JPY", "yuan": "CNY", "swiss franc": "CHF", "reais": "BRL", "pesos": "MXN",
                  "डॉलर": "USD", "रुपये": "INR", "रुपए": "INR", "रुपया": "INR", "円": "JPY", "元": "CNY",
                  "块": "CNY", "원": "KRW", "달러": "USD"}
for _adjective, _unit, _code in (
        ("us", "dollars", "USD"), ("u.s.", "dollars", "USD"), ("american", "dollars", "USD"),
        ("canadian", "dollars", "CAD"), ("australian", "dollars", "AUD"), ("new zealand", "dollars", "NZD"),
        ("hong kong", "dollars", "HKD"), ("singapore", "dollars", "SGD"), ("swiss", "francs", "CHF"),
        ("british", "pounds", "GBP"), ("indian", "rupees", "INR"), ("japanese", "yen", "JPY"),
        ("chinese", "yuan", "CNY")):
    for _name in {_unit, _unit.rstrip("s")}:
        _WORD_CURRENCY[f"{_adjective} {_name}"] = _code
_WORD_CURRENCY["pounds sterling"] = "GBP"

_SYM = "|".join(sorted(map(re.escape, SYMBOLS), key=len, reverse=True))
_CWORD = "|".join(sorted(map(re.escape, _WORD_CURRENCY), key=len, reverse=True))
_ENGLISH_NUMBER = "|".join(sorted((re.escape(w) for w in ENGLISH if w not in ("a", "an", "a single")),
                                  key=len, reverse=True))
_MONEY = re.compile(
    rf"(?<![a-z0-9])(?P<pre>{_SYM})\s?(?P<a>{AMOUNT})(?!\d)(?:\s?(?P<k>{MULTIPLIER}))?|"
    rf"(?<![a-z0-9_.,])(?P<b>{AMOUNT})(?:\s?(?P<k2>{MULTIPLIER}))?\s?(?P<post>{_SYM}|{_CWORD})(?![a-z])|"
    rf"(?<![a-z-])(?P<w>{_ENGLISH_NUMBER})\s+(?P<wpost>{_CWORD})(?![a-z])")
_MAX = (r"under|below|less than|lower than|at most|max(?:imum)?(?: of)?|up to|no more than|not more than|"
        r"cheaper than|within|budget(?: is| of)?|price (?:below|under)|not exceeding|menos de|hasta|maximo(?: de)?|"
        r"presupuesto de|moins de|jusqu'a|maximum de|budget de|unter|hochstens|maximal|bis zu|budget von|"
        r"meno di|fino a|al massimo|massimo|budget di|menos que|ate|no maximo|orcamento de|onder|maximaal")
_MIN = (r"over|above|more than|at least|min(?:imum)?(?: of)?|starting (?:at|from)|mas de|al menos|como minimo|"
        r"plus de|au moins|uber|mindestens|piu di|almeno|mais de|pelo menos|meer dan")
_BEFORE_MAX = re.compile(rf"(?<![a-z])(?:{_MAX})\s*$")
_BEFORE_MIN = re.compile(rf"(?<![a-z])(?:{_MIN})\s*$")
_AFTER_MAX = re.compile(r"^\s*(?:or less|or under|or below|or cheaper|max(?![a-z])|से कम|तक|以下|以内|内|이하|까지)")
_AFTER_MIN = re.compile(r"^\s*(?:or more|or above|\+|से ज्यादा|से अधिक|से ऊपर|以上|이상)")
_BEFORE_CJK_MAX = re.compile(r"(?:低于|少于|不超过|最多|不到)\s*$")
_BEFORE_CJK_MIN = re.compile(r"(?:超过|高于|至少)\s*$")
# A bare number is a price only after a bound word and before nothing countable.
_BARE_BOUND = re.compile(rf"(?<![a-z])(?P<kw>{_MAX}|under|over)\s+(?P<n>{AMOUNT})(?![\d,.:%])"
                         r"(?!\s*(?!(?:total|per|each|all|in|on|for|at|with|and|or|if|please|today|tomorrow)"
                         r"(?![a-z]))[a-zà-ÿऀ-ॿ])")
_IF = re.compile(r"(?<![a-z])(?:if|when|unless|whenever|in case|si|wenn|falls|se il|se o|अगर|यदि)(?![a-z])")
_SENTENCE = re.compile(r"[.;!?。！？](?:\s|$)")
_BARE_RANGE = re.compile(rf"(?<![a-z])(?:between|zwischen|entre|from|von|de)\s+(?P<a>{AMOUNT})\s*(?:-|–|and|und|y|et|e|to|bis)\s*"
                         rf"(?P<b>{AMOUNT})\s?(?P<post>{_SYM}|{_CWORD})(?![a-z])")
_RANGE = re.compile(r"\s*(?:-|–|—|to|and|bis|a|à|y|et|und|e|al|से|~|〜)\s*")
_TARGET = re.compile(rf"(?<![a-z])(?:in|to|into|en|a|nach|em)\s+(?P<c>{_CWORD}|{_SYM})(?![a-z])")


def bound_role(text: str, start: int, end: int) -> str:
    """"max_price", "min_price", "threshold" (inside a condition) or "amount"."""

    before = text[max(0, start - 30):start]
    after = text[end:end + 20]
    clause_start = 0
    for m in _SENTENCE.finditer(text[:start]):
        clause_start = m.end()
    conditional = bool(_IF.search(text[clause_start:start]))
    if _BEFORE_MAX.search(before) or _AFTER_MAX.search(after) or _BEFORE_CJK_MAX.search(before):
        return "threshold" if conditional else "max_price"
    if _BEFORE_MIN.search(before) or _AFTER_MIN.search(after) or _BEFORE_CJK_MIN.search(before):
        return "threshold" if conditional else "min_price"
    return "threshold" if conditional else "amount"


def find_money(src: Source) -> Iterator[Entity]:
    """Money mentions; "between $800 and $1,200" becomes a minimum and a maximum."""

    text = src.folded
    found: list[tuple[int, int, float, str]] = []
    for m in _MONEY.finditer(text):
        if m["w"]:
            value: float | None = ENGLISH[m["w"]]
            currency = m["wpost"]
        else:
            value = parse_amount(m["a"] or m["b"])
            currency = m["pre"] or m["post"]
        if value is None:
            continue
        value *= multiplier(m["k"] or m["k2"])
        value = int(value) if float(value).is_integer() else value
        code = SYMBOLS.get(currency) or _WORD_CURRENCY[currency]
        found.append((m.start(), m.end(), value, code))
    for match in _BARE_RANGE.finditer(text):  # "zwischen 700 und 900 Franken"
        low, high = parse_amount(match["a"]), parse_amount(match["b"])
        if low is None or high is None or low >= high:
            continue
        code = SYMBOLS.get(match["post"]) or _WORD_CURRENCY[match["post"]]
        found = [f for f in found if not (f[0] >= match.start() and f[1] <= match.end())]
        yield src.entity("min_price", low, match.start("a"), match.end("a"), currency=code)
        yield src.entity("max_price", high, match.start("b"), match.end(), currency=code)
    used: set[int] = set()
    for index in range(len(found) - 1):
        first, second = found[index], found[index + 1]
        lead = text[max(0, first[0] - 12):first[0]]
        if index not in used and first[3] == second[3] and first[2] < second[2] and \
                _RANGE.fullmatch(text[first[1]:second[0]]) and \
                (re.search(r"(?:between|from|entre|zwischen|de|von|da|tra)\s*$", lead)
                 or re.fullmatch(r"\s*(?:-|–|—|~|〜)\s*", text[first[1]:second[0]])):
            yield src.entity("min_price", first[2], first[0], first[1], currency=first[3])
            yield src.entity("max_price", second[2], second[0], second[1], currency=second[3])
            used |= {index, index + 1}
    for index, (start, end, value, code) in enumerate(found):
        if index not in used:
            yield src.entity(bound_role(text, start, end), value, start, end, currency=code)
    for m in _BARE_BOUND.finditer(text):
        if any(m.start("n") < e and s < m.end("n") for s, e, *_ in found):
            continue
        if re.match(r"(?:19|20)\d\d$", m["n"]) and not _BEFORE_MAX.search(text[max(0, m.start() - 10):m.start("n")]):
            continue  # a year
        value = parse_amount(m["n"])
        if value is not None:
            yield src.entity(bound_role(text, m.start("n"), m.end("n")), value, m.start(), m.end())


def find_target_currency(src: Source) -> Iterator[Entity]:
    for m in _TARGET.finditer(src.folded):
        code = SYMBOLS.get(m["c"]) or _WORD_CURRENCY[m["c"]]
        yield src.entity("to_currency", code, *m.span("c"))
