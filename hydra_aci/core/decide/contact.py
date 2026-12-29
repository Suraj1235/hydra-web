"""Emails, phone numbers, postal addresses, links and people's names.

Why: these are the values writes carry (a recipient, a delivery address, a
booking name). Each is taken verbatim from the person's words, only where the
words say what it is; a digit run without a phone word or a leading "+" or "0"
is not a phone number.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from .entity import Entity, Source
from .text import fold

_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_SEND_BEFORE = re.compile(r"(?<![a-z])(?:to|send|forward|email|mail|cc|an|a|envia|enviar|envoie|sende)\s*$")
_URL = re.compile(r"https?://[^\s)\]}>'\"<，。]+")
_PHONE = re.compile(r"(?<![\w+/.-])(?P<n>(?:\+\d{1,3}[\s.-]?)?(?:\(\d{1,4}\)[\s.-]?)?\d{2,5}(?:[\s.-]\d{2,5}){0,4})"
                    r"(?![\d/-])(?!\.\d)")
_PHONE_WORDS = re.compile(r"(?<![a-z])(?:phone|tel|telephone|call|mobile|cell|whatsapp|sms|text|contact|handy|telefon|"
                          r"telefono|movil|telephone|portable|cellulare|telefone|numero|number)(?![a-z])|"
                          r"फ़ोन|फोन|मोबाइल|電話|电话|手机|전화")
_NOT_PHONE = re.compile(r"(?<![a-z])(?:order|invoice|tracking|booking|reference|account|sku|product|iban|card|"
                        r"parcel|flight|issue|ticket)(?![a-z])[^\d]{0,12}$")
_DATEISH = re.compile(r"^\d{4}-\d\d-\d\d$|^\d{1,2}[.\s]\d{1,2}[.\s](?:19|20)\d\d$")
_UNIT = r"(?:[A-ZÄÖÜÀ-Þ][\w'’.-]*)"
_STREETS = (
    # German compounds: "Seestrasse 5", "Bahnhofstrasse 12a"
    r"[A-ZÄÖÜ][\wäöüß.-]*(?:straße|strasse|str\.|gasse|weg|platz|allee|ring|quai|rain|halde|matte?|hof)\s+\d+[a-z]?",
    # English: "221B Baker Street", "10 Downing Street"
    rf"\d{{1,5}}[A-Za-z]?\s+(?:{_UNIT}\s+){{0,4}}(?:Street|St\.?|Road|Rd\.?|Avenue|Ave\.?|Lane|Drive|Boulevard|"
    rf"Blvd\.?|Way|Court|Place|Square|Terrace|Crescent|Highway)",
    # Romance: "Rue de la Paix 12", "Via Roma 1", "Rua Augusta, 100"
    rf"(?:Rue|Via|Calle|Avenida|Av\.|Rua|Piazza|Place|Avenue|Boulevard|Chemin|Corso|Paseo|Plaza)\s+"
    rf"(?:(?:de|del|della|la|las|los|des|du|da|do|dos)\s+){{0,2}}{_UNIT}(?:\s+{_UNIT}){{0,3}},?\s+\d+[a-z]?",
)
_ADDRESS = re.compile(rf"(?<![\w])(?P<street>{'|'.join(_STREETS)})"
                      rf"(?:,\s*(?:(?P<zip>\d{{4,6}}|[A-Z]{{1,2}}\d[A-Z\d]?\s*\d[A-Z]{{2}})\s+(?P<city>{_UNIT}(?:\s+{_UNIT})?)"
                      rf"|(?P<city2>{_UNIT}(?:\s+{_UNIT})?)(?:\s+(?P<zip2>\d{{4,6}}))?))?")

_PARTICLE = r"(?:(?:van|von|de|del|da|der|den|la|le|bin|al|di|dos|y)\s+)?"
_GIVEN = r"[A-ZÀ-Þ][\w'’-]*"
_FULL = rf"{_GIVEN}(?:\s+{_PARTICLE}{_GIVEN}){{1,3}}"
_EXPLICIT_NAME = re.compile(
    rf"(?<![\w])(?:[Uu]nder the name(?: of)?|[Ii]n the name of|(?:[Mm]y )?[Nn]ame is|[Nn]ame:|[Pp]assenger(?: name)?:?|"
    rf"[Dd]river:?|[Gg]uest:|[Aa]u nom de|[Aa]uf den Namen|[Aa] nombre de|[Aa] nome di|[Ee]m nome de|[Oo]p naam van|"
    rf"[Ff]or one passenger:?)\s+(?P<n>{_GIVEN}(?:\s+{_PARTICLE}{_GIVEN}){{0,3}})(?![\w])")
_NAME = re.compile(rf"(?<![\w])(?:for|to|with|para|pour|für|per|as)\s+(?P<n>{_FULL})(?![\w])")
_NOT_AFTER = re.compile(r"(?:search(?:ing)?|look(?:ing)?|reviews?|prices?|deals?|tickets?|results?|offers?|flights?)\s*$",
                        re.IGNORECASE)
_TRAVEL_BEFORE = re.compile(r"(?:go(?:ing)?|fly(?:ing)?|travel(?:l?ing)?|trip|flight|train|drive|driving|ride|moving)\s*$",
                            re.IGNORECASE)
_POSSESSIVE = re.compile(r"(?<![\w])(?P<n>[A-ZÀ-Þ][a-zà-þ]+)['’]s\s+(?=(?:e-?mail|message|mail|calendar|note|reply)\b)")
_HINDI_NAME = re.compile(r"(?P<n>[\u0900-\u097F]+(?:\s[\u0900-\u097F]+)?)\s+के\s+नाम")
_JA_NAME = re.compile(r"(?P<n>[\u4E00-\u9FFF\u30A0-\u30FF]{2,8})(?:の名前で|という名前|の名義)")
_ZH_NAME = re.compile(r"(?:姓名[:：]?\s*|以)(?P<n>[\u4E00-\u9FFF]{2,4}?)(?:的名义|名义)")
_NOT_NAMES = frozenset(fold(w) for w in (
    "Google Amazon Apple Microsoft Express Standard Basic Flex Premium Delivery Shipping Christmas New York Los Angeles "
    "San Francisco The Pro Plan").split())


def find_contacts(src: Source, places: frozenset[str], not_names: frozenset[str] = frozenset()) -> Iterator[Entity]:
    """``places`` and ``not_names`` (folded) are never taken as people."""

    goal = src.goal
    for m in _URL.finditer(goal):
        value = m.group().rstrip(".,;:!?")
        yield Entity("url", value, m.start(), m.start() + len(value), value)
    for m in _EMAIL.finditer(goal):
        value = m.group().rstrip(".")
        before = fold(goal[max(0, m.start() - 20):m.start()])
        name = "recipient" if _SEND_BEFORE.search(before.rstrip()) else "email"
        if goal[max(0, m.start() - 2):m.start()].rstrip().endswith("("):
            name = "email"
        yield Entity(name, value, m.start(), m.start() + len(value), value)
    yield from _phones(goal)
    address_spans: list[tuple[int, int]] = []
    for m in _ADDRESS.finditer(goal):
        value = m.group().rstrip(".,")
        address_spans.append((m.start(), m.start() + len(value)))
        yield Entity("address", value, m.start(), m.start() + len(value), value)
        postal, city = m["zip"] or m["zip2"], m["city"] or m["city2"]
        if postal:
            yield Entity("postal_code", postal, m.start(), m.start() + len(value), value)
        if city:
            yield Entity("city", city.rstrip("."), m.start(), m.start() + len(value), value)
    yield from _names(goal, places, not_names, address_spans)


def _phones(goal: str) -> Iterator[Entity]:
    for m in _PHONE.finditer(goal):
        raw = m["n"].strip()
        digits = re.sub(r"\D", "", raw)
        if not 7 <= len(digits) <= 15 or _DATEISH.match(raw):
            continue
        before = fold(goal[max(0, m.start() - 30):m.start()])
        if _NOT_PHONE.search(before):
            continue
        if not (raw.startswith(("+", "0", "(")) and re.search(r"[\s.()-]", raw)) and not raw.startswith("+") \
                and not _PHONE_WORDS.search(before):
            continue
        yield Entity("phone", raw, m.start("n"), m.start("n") + len(raw), raw)


def _names(goal: str, places: frozenset[str], not_names: frozenset[str],
           address_spans: list[tuple[int, int]]) -> Iterator[Entity]:
    taken: list[tuple[int, int]] = list(address_spans)

    def person(start: int, value: str, explicit: bool) -> Iterator[Entity]:
        value = value.rstrip(".,")
        parts = [fold(p) for p in value.split()]
        end = start + len(value)
        if any(start < e and s < end for s, e in taken) or fold(value) in not_names:
            return
        if not explicit and (fold(value) in places or any(p in _NOT_NAMES for p in parts)
                             or goal[end:].lstrip().startswith(("(http", "({"))):
            return
        taken.append((start, end))
        yield Entity("person_name", value, start, end, value)

    for m in _EXPLICIT_NAME.finditer(goal):
        yield from person(m.start("n"), m["n"], True)
    for pattern in (_HINDI_NAME, _JA_NAME, _ZH_NAME):
        for m in pattern.finditer(goal):
            yield from person(m.start("n"), m["n"], True)
    for m in _NAME.finditer(goal):
        before = goal[max(0, m.start() - 20):m.start()]
        if _NOT_AFTER.search(before) or _TRAVEL_BEFORE.search(before):
            continue
        yield from person(m.start("n"), m["n"], False)
    for m in _POSSESSIVE.finditer(goal):
        if fold(m["n"]) not in places and fold(m["n"]) not in _NOT_NAMES:
            yield Entity("sender", m["n"], m.start("n"), m.end("n"), m["n"])
