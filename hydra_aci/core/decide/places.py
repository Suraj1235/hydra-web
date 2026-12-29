"""Places from the goal's words: origin, destination and location.

Why only the person's words: a place is never geocoded or invented; a code
("London" -> "LHR") is the site's job through its own place search. Latin names
need a capital letter, or lowercase "from X to Y" in a travel goal. A name
followed by a link is a site, not a place.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from .dates import MONTHS, WEEKDAYS
from .entity import Entity, Source
from .text import fold

_WORD = r"[A-ZÀ-ÞŁŚŻŹĆŃ][\w'’.-]*"
_JOIN = r"(?:(?:de|del|da|am|an|der|upon|sur|les|la|le|y|of|on(?=\s+(?:Thames|Sea|Tyne|Avon|Trent)))\s+)?"
_PLACE = rf"{_WORD}(?:\s+{_JOIN}{_WORD}){{0,3}}"
_FROM_TO = re.compile(rf"(?<![\w])(?:[Ff]rom|[Dd]e|[Dd]esde|[Vv]on|[Dd]a|[Dd]o|[Dd]u|[Vv]an)\s+(?P<a>{_PLACE})\s+"
                      rf"(?:to|a|à|nach|naar|bis|para|->|→)\s+(?P<b>{_PLACE})")
_TO = re.compile(rf"(?<![\w])(?:[Tt]o|[Nn]ach|[Nn]aar|[Hh]acia|[Vv]ers|[Pp]ara|->|→)\s+(?P<b>{_PLACE})")
_FROM = re.compile(rf"(?<![\w])(?:[Ff]rom|[Dd]esde|[Vv]on)\s+(?P<a>{_PLACE})")
_IN = re.compile(rf"(?<![\w])(?:[Ii]n|[Ee]n|[Ee]m|à|À|[Nn]ear|[Aa]round|[Ii]m Raum)\s+(?P<c>{_PLACE})")
_IT_IN = re.compile(rf"(?<![\w])(?:hotel|albergo|camera|appartamento|ristorante|meteo)\s+a\s+(?P<c>{_PLACE})")
_AT_HUB = re.compile(rf"(?<![\w])[Aa]t\s+(?P<c>{_PLACE}\s+(?:Airport|Station|Hbf|Central|Terminal|Port))(?![\w])")
_CODES = re.compile(r"(?<![\w])(?P<a>[A-Z]{3})\s*(?:to|-|→|–)\s*(?P<b>[A-Z]{3})(?![\w])")
_PAIR = re.compile(rf"(?<![\w])(?:[Vv]ols?|[Ff]lights?|[Tt]rains?|[Tt]rajet|[Ff]l[uü]g|[Vv]uelos?|[Vv]olo|[Vv]oo|"
                   rf"[Tt]rein|[Zz]ug)\s+(?P<a>{_WORD})\s*[-–→]\s*(?P<b>{_WORD})")
_LOWER = re.compile(r"(?<![\w])from\s+(?P<a>[a-z]{2,}(?:\s[a-z]{2,}){0,2}?)\s+to\s+(?P<b>[a-z]{2,}(?:\s[a-z]{2,}){0,2}?)"
                    r"(?=\s*(?:$|[.,!?;]|\s(?:on|tomorrow|today|tonight|next|this|for|in|at|with|by|under|below|"
                    r"one|return|cheap)(?![a-z])))")
_TRAVEL = re.compile(r"(?<![a-z])(?:flights?|fly|flying|trains?|bus|coach|drive|trip|travel|ride|taxi|ferry|route|"
                     r"tickets? (?:from|to)|vuelos?|tren|volo|treno|voo|trem|vlucht|trein)(?![a-z])")
_BUY = re.compile(r"(?<![a-z])(?:buy|order|purchase|add|download|get)(?![a-z])")
_HINDI = re.compile(r"(?P<a>[\u0900-\u097F]+)\s+से\s+(?P<b>[\u0900-\u097F]+?)(?=\s+(?:के|तक|की|का|जाने|वाली|लिए)|\s|$)")
_HINDI_IN = re.compile(r"(?P<c>[\u0900-\u097F]+)\s+में(?![\u0900-\u097F])")
_JA = re.compile(r"(?P<a>[\u30A0-\u30FF\u4E00-\u9FFF]{1,8}?)から(?P<b>[\u30A0-\u30FF\u4E00-\u9FFF]{1,8}?)(?:まで|へ|行き|に)")
_JA_LOCATION = re.compile(r"(?P<c>[\u30A0-\u30FF\u4E00-\u9FFF]{2,6})の(?=ホテル|旅館|レストラン|天気|観光|賃貸|イベント|カフェ)")
_ZH = re.compile(r"从(?P<a>[\u4E00-\u9FFF]{2,6}?)(?:到|飞往|飞到|飞|去|至)(?P<b>[\u4E00-\u9FFF]{2,6}?)"
                 r"(?=明天|今天|后天|大后天|下周|下个|下星期|周[一二三四五六日]|星期|本周|这周|的|机票|航班|高铁|动车|火车|汽车|票|"
                 r"[，,。！？\d\s]|$)")
_ZH_TO = re.compile(r"(?:去|飞往|飞到|前往)(?P<b>[\u4E00-\u9FFF]{2,4}?)(?=的|机票|航班|高铁|火车|旅游|出差|玩|[，,。！？\d\s]|$)")
_KO = re.compile(r"(?P<a>[\uAC00-\uD7A3]{2,6})에서\s*(?P<b>[\uAC00-\uD7A3]{2,6}?)(?:까지|으로|로|행)")

_NOT_PLACES = frozenset(fold(w) for w in (
    "I The A An My Our Your This That It Me Us Them Please Book Find Search Buy Get Send Add Cancel Show Tell Cheapest "
    "And Or If Then Email Mail Flight Flights Hotel Hotels Train Trains Price Time Today Tomorrow Next Last Just Only "
    "One Two Three Adult Adults Q1 Q2 Q3 Q4 SKU API PDF CSV USD EUR GBP CHF INR JPY CNY AUD CAD BRL "
    "GB MB TB KB KM KG MI ML CM MM HZ GHZ KWH MW AM PM OK ID VAT TV PC USB HD AI "
    "Swiss US American British Canadian Australian Japanese Indian Chinese European "
    "English German French Spanish Italian Portuguese Dutch Hindi Japanese Arabic Russian Korean "
    "Deutsch Français Español Italiano Cart Basket Checkout Inbox Calendar Account Settings List Order Orders "
    "Total Economy Business First Basic Flex Standard Premium Deluxe Pro Plus Free Christmas Easter").split()) \
    | frozenset(MONTHS) | frozenset(WEEKDAYS)
_NOT_CJK = frozenset("""明日 明後日 今日 昨日 来週 今週 先週 来月 今月 先月 明天 今天 后天 昨天 下周 本周 这周 周末 上午 下午 晚上
कल आज परसों अगले पिछले इस हफ्ते महीने साल दिन बजे सुबह शाम रात दोपहर कार्ट टोकरी बजट खाते सूची फोन ऑनलाइन ऐप साइट वेबसाइट
내일 오늘 모레 어제 다음 이번 지난
कम ज्यादा ज़्यादा अधिक ऊपर रुपये रुपए रुपया डॉलर पहले लेकर""".split())
_SEND_VERB = re.compile(r"(?:send|forward|email|mail|reply|message|text|give|sende|schick|envoie|envia|invia|manda|"
                        r"write|wish)\b[^.]{0,60}$", re.IGNORECASE)
_SITE_LINK = re.compile(r"^\s*\(\s*(?:https?:|www\.|\{)")
_CJK_JUNK = re.compile(r"[円万元下上月日年件人名泊]")


def _clean(value: str) -> str | None:
    parts = value.split()
    while parts and (fold(parts[-1].rstrip(".,")) in _NOT_PLACES or parts[-1].islower()):
        parts.pop()  # "Denver on January" is Denver
    cleaned = " ".join(parts).rstrip(".,'’")
    return cleaned if parts and cleaned and fold(parts[0]) not in _NOT_PLACES else None


def find_places(src: Source) -> Iterator[Entity]:
    goal = src.goal
    taken: list[tuple[int, int]] = []

    def emit(name: str, start: int, value: str | None) -> Iterator[Entity]:
        if not value or _SITE_LINK.match(goal[start + len(value):]):
            return
        if any(start < e and s < start + len(value) for s, e in taken):
            return
        taken.append((start, start + len(value)))
        yield Entity(name, value, start, start + len(value), value)

    def pair(m: re.Match[str], a: str | None, b: str | None) -> Iterator[Entity]:
        if a and b and not _SITE_LINK.match(goal[m.start("b") + len(b):]):
            yield from emit("origin", m.start("a"), a)
            yield from emit("destination", m.start("b"), b)

    for pattern in (_CODES, _FROM_TO, _PAIR):
        for m in pattern.finditer(goal):
            a, b = _clean(m["a"]), _clean(m["b"])
            if pattern is _PAIR and (a in ("Saint", "San", "Sainte", "Aix") or (b or "").lower() in ("en", "sur")):
                continue
            yield from pair(m, a, b)
    for pattern in (_HINDI, _JA, _ZH, _KO):
        for m in pattern.finditer(goal):
            a, b = m["a"], m["b"]
            if a in _NOT_CJK or b in _NOT_CJK or a.isdigit() or b.isdigit():
                continue
            yield from pair(m, a, b)
    if _TRAVEL.search(src.folded):
        for m in _LOWER.finditer(goal):
            a, b = m["a"], m["b"]
            stop = {"the", "my", "a", "an", "this", "that", "it", "me", "here", "there", "home", "work", "now"}
            if not (set(a.split()) | set(b.split())) & stop:
                yield from pair(m, a, b)
    for m in _TO.finditer(goal):
        if not _SEND_VERB.search(goal[:m.start()]):
            yield from emit("destination", m.start("b"), _clean(m["b"]))
    for m in _ZH_TO.finditer(goal):
        if m["b"] not in _NOT_CJK:
            yield from emit("destination", m.start("b"), m["b"])
    buying = _BUY.search(src.folded) and not _TRAVEL.search(src.folded)
    for m in _FROM.finditer(goal):
        if not buying:  # "buy it from Daily Pantry": the shop, not a place to leave from
            yield from emit("origin", m.start("a"), _clean(m["a"]))
    if "it" in src.langs:  # "un hotel a Firenze"
        for m in _IT_IN.finditer(goal):
            yield from emit("location", m.start("c"), _clean(m["c"]))
    for m in _AT_HUB.finditer(goal):
        yield from emit("location", m.start("c"), _clean(m["c"]))
    for m in _IN.finditer(goal):
        if not (m.group().startswith(("à", "À")) and _SEND_VERB.search(goal[:m.start()])):  # "envoie à Paul"
            yield from emit("location", m.start("c"), _clean(m["c"]))
    for m in _HINDI_IN.finditer(goal):
        if m["c"] not in _NOT_CJK:
            yield from emit("location", m.start("c"), m["c"])
    for m in _JA_LOCATION.finditer(goal):
        value = m["c"]
        if value not in _NOT_CJK and not _CJK_JUNK.search(value):
            yield from emit("location", m.start("c"), value)
