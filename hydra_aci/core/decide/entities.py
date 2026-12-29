"""Counts, ids, flags and sort order, and every other value read from the goal.

Why: "required arguments missing" was a main planning failure (research report
06). The harness reads these from the goal itself, so it can fill them, show
them to the model, and refuse a value the person never gave. Patterns abstain
rather than guess: a number with no noun or currency is not a price or a count.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from functools import lru_cache

from .contact import find_contacts
from .content import find_items, find_quotes
from .entity import Entity, Source
from .money import find_money, find_target_currency
from .numbers import number_pattern, parse_number
from .places import find_places
from .text import fold

# canonical count -> words per language; gated so "camera" (Italian room) is not an English camera
_NOUNS: dict[str, dict[str, str]] = {
    "adults": {"en": "adult adults grown-ups", "es": "adulto adultos", "fr": "adulte adultes",
               "de": "erwachsene erwachsenen erwachsener", "it": "adulti adulto", "pt": "adultos",
               "hi": "वयस्क", "ja": "大人 成人", "zh": "成人 大人", "ko": "성인 어른"},
    "children": {"en": "child children kid kids", "es": "nino ninos nina ninas", "fr": "enfant enfants",
                 "de": "kind kinder kindern", "it": "bambino bambini", "pt": "crianca criancas", "nl": "kinderen",
                 "hi": "बच्चे बच्चा बच्चों", "ja": "子供 子ども", "zh": "儿童 小孩", "ko": "어린이"},
    "infants": {"en": "infant infants baby babies", "es": "bebe bebes", "fr": "bebe bebes"},
    "bedrooms": {"en": "bedroom bedrooms br", "es": "dormitorio dormitorios", "de": "schlafzimmer",
                 "fr": "chambres-a-coucher"},
    "bathrooms": {"en": "bathroom bathrooms", "es": "banos", "de": "badezimmer"},
    "rooms": {"en": "room rooms", "es": "habitacion habitaciones", "fr": "chambre chambres", "it": "camera camere",
              "pt": "quarto quartos", "de": "zimmer", "nl": "kamer kamers", "hi": "कमरे कमरा", "ja": "部屋",
              "zh": "房间 间房", "ko": "객실"},
    "nights": {"en": "night nights", "es": "noche noches", "fr": "nuit nuits", "de": "nacht nachte nachten",
               "it": "notte notti", "pt": "noite noites", "nl": "nacht nachten", "hi": "रात रातें रातों",
               "ja": "泊", "zh": "晚", "ko": "박"},
    "seats": {"en": "seat seats", "es": "asiento asientos plazas", "fr": "place places", "de": "sitze sitzplatze platze",
              "it": "posto posti", "pt": "lugares assentos", "hi": "सीट सीटें", "ja": "席", "zh": "座位 个座位"},
    "covers": {"en": "people persons person guests guest passengers passenger travellers travelers traveller traveler pax",
               "es": "personas persona pasajeros huespedes", "fr": "personne personnes voyageurs",
               "de": "personen person gaste leute", "it": "persone persona passeggeri ospiti",
               "pt": "pessoas pessoa passageiros", "nl": "personen persoon", "hi": "लोग लोगों व्यक्ति यात्री",
               "ja": "人 名 名様", "zh": "人 位", "ko": "명 사람 인"},
    "quantity": {"en": "units unit copies copy bottles bottle tickets ticket pieces piece packs pack boxes box cartons "
                       "carton cans can bags bag jars jar bars bar rolls roll pairs pair loaves loaf",
                 "es": "unidades botellas entradas billetes paquetes cajas", "fr": "unites bouteilles billets paquets",
                 "de": "stuck flaschen karten tickets packungen", "it": "bottiglie biglietti pezzi confezioni",
                 "pt": "unidades garrafas bilhetes ingressos", "hi": "टिकट बोतल बोतलें पैकेट", "ja": "個 枚 本 冊",
                 "zh": "张 个 瓶 本", "ko": "개 장 병"},
    "stops": {"en": "stop stops", "es": "escala escalas", "fr": "escale escales", "de": "zwischenstopps umstiege"},
}
_DURATIONS: dict[str, dict[str, str]] = {
    "hours": {"en": "hours hour hrs hr", "es": "horas hora", "fr": "heures heure", "de": "stunden stunde",
              "it": "ore ora", "pt": "horas hora", "hi": "घंटे घंटा", "ja": "時間", "zh": "小时 个小时", "ko": "시간"},
    "minutes": {"en": "minutes minute mins min", "es": "minutos", "fr": "minutes", "de": "minuten", "ja": "分間",
                "zh": "分钟", "ko": "분"},
    "days": {"en": "days day", "es": "dias dia", "fr": "jours jour", "de": "tage tag tagen", "it": "giorni",
             "pt": "dias", "hi": "दिन", "ja": "日間", "zh": "天", "ko": "일"},
    "weeks": {"en": "weeks week", "es": "semanas semana", "fr": "semaines semaine", "de": "wochen woche",
              "it": "settimane settimana", "pt": "semanas semana", "hi": "हफ्ते सप्ताह", "ja": "週間", "zh": "周",
              "ko": "주"},
}
_SIZE = r"\d+(?:[.,]\d+)?\s?(?:l|ml|cl|g|kg|oz|lb|gb|tb|inch|in|cm|mm|ltr|litre|liter)\s"


@lru_cache(maxsize=32)
def _count_tables(langs: frozenset[str]) -> tuple[dict[str, str], str, dict[str, str], str]:
    def table(groups: dict[str, dict[str, str]]) -> tuple[dict[str, str], str]:
        words: dict[str, str] = {}
        for canonical, by_lang in groups.items():
            for lang, listed in by_lang.items():
                if lang in langs or (lang == "ja" and "zh" in langs):
                    for word in listed.split():
                        words.setdefault(fold(word), canonical)
        return words, "|".join(sorted(map(re.escape, words), key=len, reverse=True))

    nouns, noun_alt = table(_NOUNS)
    durations, duration_alt = table(_DURATIONS)
    return nouns, noun_alt, durations, duration_alt


@lru_cache(maxsize=32)
def _count_patterns(langs: frozenset[str]) -> dict[str, re.Pattern[str]]:
    _, nouns, _, durations = _count_tables(langs)
    n = number_pattern(langs, digits=r"\d{1,3}(?![\d.,]\d)(?!\d)")
    boundary = r"(?![a-z])"
    return {
        "count": re.compile(rf"(?<![\w.$€£₹,-])(?P<n>{n}|a|an)(?:\s+|-)?(?:(?:more|extra|additional|other)\s+)?"
                            rf"(?:{_SIZE})?(?P<noun>{nouns}){boundary}"),
        "party": re.compile(
            rf"(?<![a-z])(?:party of|group of|family of|table for|dinner for|lunch for|for|pour|para|fur|per)\s+"
            rf"(?P<n>{n})(?![\w])(?!\s*(?:(?:{nouns}|{durations})(?![a-z])|am(?!\s+(?:montag|dienstag|mittwoch|"
            r"donnerstag|freitag|samstag|sonnabend|sonntag|wochenende|\d{1,2}\.))|pm|o'clock|:|%|\d|more|of))"),
        "of_us": re.compile(rf"(?<![a-z])(?:the\s+)?(?P<n>{n}|both)\s+of us{boundary}"),
        "me_and_partner": re.compile(r"(?<![a-z])(?:me and my (?:wife|husband|partner|girlfriend|boyfriend)|"
                                     r"my (?:wife|husband|partner|girlfriend|boyfriend) and (?:i|me))(?![a-z])"),
        "me_and_n": re.compile(rf"(?<![a-z])(?:me and|i and)\s+(?P<n>{n})\s+(?:friends?|others?|colleagues?|people)"),
        "just_me": re.compile(r"(?<![a-z])(?:just me|only me|just myself|by myself|solo travell?er)(?![a-z])"),
        "duration": re.compile(rf"(?<![a-z])(?:for|por|durante|pendant|fur|per|dauer von)\s+(?P<n>{n}|a|an)\s*"
                               rf"(?P<unit>{durations}){boundary}"),
        "quantity": re.compile(
            rf"(?<![a-z])(?P<n>{n})\s+(?:of\s+(?:the\s+)?(?:product|item|sku|article)|each(?![a-z])|x\s)|"
            r"(?<![a-z])(?:quantity|qty)\s*(?:of|:|=)?\s*(?P<q>\d{1,4})"),
        "singular": re.compile(
            r"(?<![a-z])(?:buy|order|purchase|add|get|compra|comprar|achete|acheter|kaufe|bestelle|bestell)"
            r"(?:\s+me)?\s+(?P<one>a|an|one|un|una|uno|une|ein|eine|einen)\s+(?!(?:few|couple|lot|bit|number|pack|set|"
            r"pair|dozen)(?![a-z]))(?=[a-z])"),
        "limit": re.compile(
            rf"(?<![a-z])(?<!a )(?:(?:top|first|los|las|les)\s+(?P<n>{n})(?![\w:])(?!\s*(?:(?:{nouns})|h(?![a-z])|de la))|"
            rf"(?P<m>{n})\s+(?:cheapest|best|top|most|highest|lowest|latest|newest|first|primeros|primeras|mejores|"
            rf"meilleurs|premiers|besten|gunstigsten|results?|resultados|resultats|ergebnisse){boundary})"),
        "max_stops": re.compile(rf"(?<![a-z])(?:at most|max(?:imum)?(?: of)?|no more than|up to)\s+(?P<n>{n})\s+stops?{boundary}"),
    }


_CJK_COUNT = re.compile(r"(?P<adult>大人|成人)?\s*(?<!周)(?<!星期)(?<!礼拜)(?P<n>\d{1,2}|[一二三四五六七八九十两兩])\s*"
                        r"(?P<noun>人|名|泊|部屋|间房|間|间|晚(?!上)|枚|张|張)")
_KO_COUNT = re.compile(r"(?P<n>\d{1,2})\s*(?P<noun>명|박|개|장)")


def _counts(src: Source) -> Iterator[Entity]:
    text, langs = src.folded, src.langs
    nouns, _, durations, _ = _count_tables(langs)
    patterns = _count_patterns(langs)
    seen: list[tuple[int, int]] = []

    def free(start: int, end: int) -> bool:
        return not any(start < e and s < end for s, e in seen)

    def number(raw: str) -> int | None:
        if raw in ("a", "an"):
            return 1
        return 2 if raw == "both" else parse_number(raw, langs)

    def take(name: str, raw: str, start: int, end: int, extra: int = 0) -> Iterator[Entity]:
        value = number(raw)
        if value is not None and free(start, end):
            seen.append((start, end))
            yield src.entity(name, value + extra, start, end)

    for m in patterns["max_stops"].finditer(text):
        yield from take("max_stops", m["n"], *m.span())
    for m in patterns["quantity"].finditer(text):
        yield from take("quantity", m["n"] or m["q"], *m.span())
    for m in patterns["me_and_n"].finditer(text):
        yield from take("covers", m["n"], *m.span(), extra=1)
    for name, value in (("me_and_partner", 2), ("just_me", 1)):
        for m in patterns[name].finditer(text):
            if free(*m.span()):
                seen.append(m.span())
                yield src.entity("covers", value, *m.span())
    for m in patterns["of_us"].finditer(text):
        yield from take("covers", m["n"], *m.span())
    for m in patterns["duration"].finditer(text):
        yield from take(durations[m["unit"]], m["n"], *m.span())
    singular = patterns["singular"].search(text)
    if singular and free(singular.start("one"), singular.end("one") + 1) \
            and not patterns["count"].match(text, singular.start("one")):
        yield src.entity("quantity", 1, singular.start("one"), singular.end("one"))
    for m in patterns["count"].finditer(text):
        noun, raw = nouns[m["noun"]], m["n"]
        if raw in ("a", "an") and noun not in ("adults", "children", "infants"):
            continue  # "a room" is rarely a count; "an adult" is
        if noun == "stops":
            noun = "max_stops"
        yield from take(noun, raw, *m.span())
    for m in patterns["party"].finditer(text):
        yield from take("covers", m["n"], *m.span())
    for m in patterns["limit"].finditer(text):
        yield from take("limit", m["n"] or m["m"], *m.span())
    for pattern, lang in ((_CJK_COUNT, "zh"), (_CJK_COUNT, "ja"), (_KO_COUNT, "ko")):
        if lang not in langs:
            continue
        for m in pattern.finditer(text):
            raw, noun = m["n"], m["noun"]
            name = {"泊": "nights", "晚": "nights", "박": "nights", "部屋": "rooms", "间房": "rooms", "間": "rooms",
                    "间": "rooms", "枚": "quantity", "张": "quantity", "張": "quantity", "개": "quantity",
                    "장": "quantity"}.get(noun, "adults" if m.groupdict().get("adult") else "covers")
            yield from take(name, raw, *m.span())


_ID = re.compile(r"(?<![\w@./-])(?:(?P<dashed>[A-Z]{1,6}-[A-Z0-9]*\d[A-Z0-9]*(?:-[A-Z0-9]+)*)|"
                 r"(?P<code>[A-Z]{2,4}\d{2,}[A-Z0-9]*)|(?P<tracking>1Z[A-Z0-9]{8,}))(?![\w@-])|"
                 r"#\s?(?P<hash>\d+)")
_ID_LEAD = r"\s*(?:number|no\.?|id|code|reference)?\s*(?:is\s+|[:#]\s*)?$"
_ID_NOUNS = (("product_id", r"product|sku|item|article|producto|produit"), ("order_id", r"order|pedido|commande|bestellung"),
             ("invoice_id", r"invoice|bill|factura|facture|rechnung"), ("flight_number", r"flight|vuelo|vol|flug"),
             ("tracking_number", r"tracking|parcel|package|shipment|paquete|colis|sendung"),
             ("booking_reference", r"booking|reservation|reserva|buchung|pnr"), ("account_id", r"account|cuenta|compte|konto"),
             ("number", r"issue|ticket|pull request|pr"), ("message_id", r"message"), ("event_id", r"event"))
_REFERENCE = re.compile(r"(?<![a-z])(?:order|booking|reservation|invoice|tracking|confirmation|account|reference|pnr)"
                        r"\s*(?:number|no\.?|id|code|reference)?\s*(?:is|:|#)?\s+(?P<ref>[A-Za-z0-9][A-Za-z0-9-]{3,29})"
                        r"(?![\w-])", re.IGNORECASE)
_REPO = re.compile(r"(?<![a-z])(?:repo|repository|project)\s+(?P<r>[A-Za-z0-9_.-]+/[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)|"
                   r"(?<![\w/.])(?P<s>[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+)(?=\s+repo(?:sitory)?)", re.IGNORECASE)


def _ids(src: Source) -> Iterator[Entity]:
    goal = src.goal
    taken: list[tuple[int, int]] = []

    def named(start: int, value: str) -> str:
        lead = fold(goal[max(0, start - 25):start])
        for candidate, nouns in _ID_NOUNS:
            if re.search(rf"(?<![a-z])(?:{nouns})s?{_ID_LEAD}", lead):
                return candidate
        return "product_id" if value.startswith("SKU") else "id"

    for m in _ID.finditer(goal):
        value = m["hash"] or m.group()
        name = named(m.start(), value)
        if m["hash"] and name == "id":
            name = "number"
        taken.append(m.span())
        yield Entity(name, int(value) if name == "number" else value, m.start(), m.end(), m.group())
    for m in _REFERENCE.finditer(goal):
        value = m["ref"]
        if not re.search(r"\d", value) or any(m.start("ref") < e and s < m.end("ref") for s, e in taken):
            continue
        name = named(m.start("ref"), value)
        if name in ("id", "number"):
            continue
        yield Entity(name, value, m.start("ref"), m.end("ref"), value)
    for m in _REPO.finditer(goal):
        group = "r" if m["r"] else "s"
        yield Entity("repo", m[group].rstrip("."), m.start(group), m.end(group), m[group].rstrip("."))


_FLAGS = (("nonstop", True, r"non[- ]?stop|direct flights?|a direct flight|sin escalas|vuelos? directos?|sans escale|"
                            r"vol direct|ohne zwischenstopp|direktflug|senza scalo|voo direto|नॉनस्टॉप|सीधी उड़ान|"
                            r"直行便|直飞|직항"),
          ("one_way", True, r"one[- ]way|solo ida|aller simple|nur hin|solo andata|片道|单程|편도"),
          ("round_trip", True, r"round[- ]trip|return flight|return ticket|ida y vuelta|aller[- ]retour|hin- und ruck|"
                               r"andata e ritorno|ida e volta|往復|往返|왕복"))
_SORTS = (("price", "asc", r"cheapest|lowest[- ]priced?|lowest price|least expensive|mas barat[oa]s?|moins chere?s?|"
                           r"gunstigste[ns]?|billigste[ns]?|piu economic[oa]|piu basso|mais barat[oa]|goedkoopste|"
                           r"सबसे सस्त[ीाे]|最安|最便宜|가장 싼|최저가"),
          ("price", "desc", r"most expensive|highest price|highest fare|priciest|mas caro|plus cher|teuerste[ns]?|सबसे महंग[ीा]"),
          ("rating", "desc", r"highest[- ]rated|best[- ]rated|top[- ]rated|best reviewed|highest rating|"
                             r"mejor valorad[oa]|mieux notes?|best bewertete[ns]?|評価が高い|评分最高"),
          ("duration", "asc", r"shortest|fastest|quickest|mas rapido|le plus rapide|schnellste[ns]?|सबसे तेज"),
          ("duration", "desc", r"longest"),
          ("time", "asc", r"earliest|soonest|leaves? first|departs? first|first to leave|mas temprano|le plus tot|"
                          r"fruheste[ns]?|最早"),
          ("time", "desc", r"latest departure|leaves? last|departs? last"),
          ("date", "asc", r"due first|due soonest|oldest"),
          ("date", "desc", r"newest|most recent|latest(?! departure)|mas reciente|le plus recent|neueste[ns]?|最新"))


def _flags_and_sort(src: Source) -> Iterator[Entity]:
    for name, value, pattern in _FLAGS:
        match = re.search(rf"(?<![a-z])(?:{pattern})(?![a-z])", src.folded)
        if match:
            yield src.entity(name, value, *match.span())
            if name == "nonstop":
                yield src.entity("max_stops", 0, *match.span())
    for name, order, pattern in _SORTS:
        match = re.search(rf"(?<![a-z])(?:{pattern})", src.folded)
        if match:
            yield src.entity("sort", name, *match.span(), order=order)
            break


def find_entities(goal: str) -> list[Entity]:
    """Amounts, counts, places, contacts, ids, names, texts, flags and sort order."""

    src = Source(goal)
    money = list(find_money(src))
    out: list[Entity] = list(_counts(src)) + money
    out += [Entity("currency", e.extra["currency"], e.start, e.end, e.text) for e in money if "currency" in e.extra]
    out += list(find_target_currency(src)) + list(_ids(src))
    out += list(find_quotes(src))
    items = list(find_items(src))
    out += items
    quantities = [e for e in out if e.name == "quantity"]
    if items and isinstance(items[0].value, list) and len(items[0].value) == 1 and not quantities:
        out.append(Entity("quantity", items[0].value[0]["quantity"], items[0].start, items[0].end, items[0].text))
    places = list(find_places(src))
    item_names = frozenset(fold(str(i["name"])) for e in items if isinstance(e.value, list)
                           for i in e.value if isinstance(i, dict))
    contacts = list(find_contacts(src, frozenset(fold(str(p.value)) for p in places), item_names))
    names = {fold(str(e.value)) for e in contacts if e.name == "person_name"}
    taken = [(e.start, e.end) for e in contacts if e.name == "address"]
    places = [p for p in places if fold(str(p.value)) not in names
              and not any(p.start < e and s < p.end for s, e in taken)]
    out += contacts + places
    out += list(_flags_and_sort(src))
    return sorted(out, key=lambda e: (e.start, e.name))
