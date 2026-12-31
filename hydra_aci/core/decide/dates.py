"""Deterministic date expressions and periods, so the model does no calendar arithmetic.

Why: in the planning study the local models failed tasks by computing "this
Friday" wrongly or writing last year's date (research report 06), and a 2026
multilingual benchmark finds date arithmetic still fails in low-resource
languages (arXiv 2603.19017). The harness resolves every expression against
today and shows the model the result beside the person's words. Ambiguous
forms (03/05, "next Friday", Hindi कल) are flagged, not silently guessed.
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import date, timedelta
from functools import lru_cache

from .lang import languages
from .numbers import number_pattern, parse_number
from .text import fold, fold_offsets

_MONTH_NAMES = (
    "january jan enero ene janvier janv januar janner gennaio janeiro januari जनवरी",
    "february feb febrero fevrier fevr februar febbraio fevereiro februari फ़रवरी फरवरी",
    "march mar marzo mars marz marco maart मार्च",
    "april apr abril abr avril avr aprile अप्रैल अप्रेल",
    "may mayo mai maggio maio mei मई",
    "june jun junio juin juni giugno junho जून",
    "july jul julio juillet juil juli luglio julho जुलाई",
    "august aug agosto aout augustus अगस्त",
    "september sep sept septiembre setiembre septembre settembre setembro सितंबर सितम्बर",
    "october oct octubre octobre oktober okt ottobre outubro अक्टूबर अक्तूबर",
    "november nov noviembre novembre novembro नवंबर नवम्बर",
    "december dec diciembre decembre dezember dez dicembre dezembro दिसंबर दिसम्बर",
)
MONTHS: dict[str, int] = {fold(name): number for number, names in enumerate(_MONTH_NAMES, 1) for name in names.split()}
_GATED_MONTHS = {"marco": "pt", "mars": "fr"}  # "Marco 5" is a person, not March

_WEEKDAY_NAMES = (
    "monday mon lunes lundi montag lunedi segunda-feira maandag सोमवार 월요일",
    "tuesday tue tues martes mardi dienstag martedi terca-feira dinsdag मंगलवार 화요일",
    "wednesday wed miercoles mercredi mittwoch mercoledi quarta-feira woensdag बुधवार 수요일",
    "thursday thu thur thurs jueves jeudi donnerstag giovedi quinta-feira donderdag गुरुवार बृहस्पतिवार 목요일",
    "friday fri viernes vendredi freitag venerdi sexta-feira vrijdag शुक्रवार 금요일",
    "saturday sat sabado samedi samstag sonnabend sabato zaterdag शनिवार 토요일",
    "sunday sun domingo dimanche sonntag domenica zondag रविवार 일요일",
)
WEEKDAYS: dict[str, int] = {fold(name): number for number, names in enumerate(_WEEKDAY_NAMES) for name in names.split()}
_SHORT_WEEKDAYS = frozenset({"mon", "tue", "tues", "wed", "thu", "thur", "thurs", "fri", "sat", "sun"})
_PT_WEEKDAYS = {"segunda": 0, "terca": 1, "quarta": 2, "quinta": 3, "sexta": 4}  # ordinals elsewhere
_CJK_DAY = {char: i for i, char in enumerate("一二三四五六")} | {"日": 6, "天": 6}
_JA_DAY = {char: i for i, char in enumerate("月火水木金土日")}


@dataclass(frozen=True)
class DateMention:
    """A date found in the goal; ``end_value`` set means a range or period."""

    value: date
    start: int  # span in the original text
    end: int
    text: str
    role: str | None = None  # depart_on, return_on, check_in, check_out, deadline, since, start_date, end_date
    end_value: date | None = None
    ambiguous: bool = False
    kind: str = "explicit"


@dataclass(frozen=True)
class _Found:
    start: int
    end: int
    priority: int
    kind: str  # "explicit", "weekday", "relative", "period"
    value: date | None = None
    end_value: date | None = None
    ambiguous: bool = False
    weekday: int | None = None
    pre: str = ""
    post: str = ""
    has_year: bool = False
    later: tuple[int, str] | None = None  # "N days later": counted from the previous date


def _alternation(names: list[str] | tuple[str, ...]) -> str:
    return "|".join(re.escape(n) for n in sorted(set(names), key=len, reverse=True))


def add_months(value: date, months: int) -> date:
    month = value.month - 1 + months
    year, month = value.year + month // 12, month % 12 + 1
    return date(year, month, min(value.day, calendar.monthrange(year, month)[1]))


def _month_range(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def _next_occurrence(month: int, day: int, today: date) -> date | None:
    for year in range(today.year, today.year + 5):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate >= today:
            return candidate
    return None


def _latest_occurrence(month: int, day: int, today: date) -> date | None:
    for year in range(today.year, today.year - 5, -1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate <= today:
            return candidate
    return None


def _calendar(year: str | None, month: int, day: int, today: date) -> date | None:
    try:
        if year:
            return date(int(year) + (2000 if len(year) == 2 else 0), month, day)
    except ValueError:
        return None
    return _next_occurrence(month, day, today)


def _weekday_after(base: date, weekday: int, *, strictly: bool) -> date:
    delta = (weekday - base.weekday()) % 7
    if strictly and delta == 0:
        delta = 7
    return base + timedelta(days=delta)


# === patterns ================================================================

_UNIT_WORDS = {
    "day": "days? dias? jours? tage[n]? giorni giorno dagen dag दिन 日 天 일",
    "week": "weeks? semanas? semaines? wochen woche settimane settimana weken हफ्ते हफ़्ते सप्ताह 週間 周 個星期 个星期 星期 주",
    "month": "months? mes(?:es)? mois monate?n? mesi mese maanden महीने महीना ヶ月 か月 个月 個月 개월 달",
    "year": "years? anos? ans? annees? jahre[n]? anni anno jaar साल वर्ष 年間 年 년",
}
_UNIT_ALT = "|".join(f"(?P<u_{unit}>{words.replace(' ', '|')})" for unit, words in _UNIT_WORDS.items())


def _unit(match: re.Match[str]) -> str:
    return next(unit for unit in _UNIT_WORDS if match.groupdict().get(f"u_{unit}"))


_FURTHEST = {"day": 36_500, "week": 5_200, "month": 1_200, "year": 100}  # a century either way


def _shift(base: date, count: int, unit: str) -> date | None:
    """``base`` moved by ``count`` units, or None for a count no date can hold."""

    if abs(count) > _FURTHEST[unit]:
        return None
    try:
        if unit == "day":
            return base + timedelta(days=count)
        if unit == "week":
            return base + timedelta(weeks=count)
        return add_months(base, count * (1 if unit == "month" else 12))
    except (OverflowError, ValueError):
        return None


_PAST_PERIOD = (r"last|past|previous|ultimos|ultimas|los ultimos|derniers|dernieres|letzten|letzte|vergangenen|ultimi|"
                r"afgelopen|पिछले|पिछली|过去|過去|最近|直近|지난")
_NEXT_PERIOD = (r"next|coming|proximos|proximas|los proximos|prochains|prochaines|nachsten|kommenden|prossimi|"
                r"volgende|komende|अगले|未来|今後|향후|다음")


@lru_cache(maxsize=32)
def _patterns(langs: frozenset[str]) -> dict[str, re.Pattern[str]]:
    number = number_pattern(langs)
    month = _alternation([m for m, _ in MONTHS.items() if _GATED_MONTHS.get(m) in (None, *langs)])
    day = r"(?P<d>3[01]|[12]\d|0?[1-9])(?:st|nd|rd|th|er|e|o|a|\.)?"
    year = r"(?:(?:\s*,\s*|\s+)(?:de\s+|del\s+|of\s+)?(?P<y>20\d{2}))?"
    b = r"(?<![\w\-/.:])"  # a date does not start inside another token
    end = r"(?![\w])"
    weekdays = list(WEEKDAYS) + (list(_PT_WEEKDAYS) if "pt" in langs else [])
    pre = (r"the following|the next|following|coming|this|next|last|past|on|the|este|esta|el proximo|la proxima|"
           r"proximo|proxima|ce|diesen|diese|nachsten|nachste|kommenden|am|questo|prossimo|deze|volgende|komende|"
           r"अगले|इस|पिछले|다음 주|이번 주|지난 주")
    post = r"after next|after that|after|later|following|prochain|que viene|que vem|prossimo|dernier|passado"
    return {
        "range_dmy": re.compile(
            rf"{b}(?P<d1>\d{{1,2}})(?:st|nd|rd|th|\.)?\s*(?:-|–|—|~|to|and|bis|al|au|a|ao|tot|से)\s*(?:the\s+|den\s+)?"
            rf"(?P<d2>\d{{1,2}})(?:st|nd|rd|th|\.)?\s+(?:of\s+|de\s+)?(?P<m>{month}){end}{year}"),
        "range_mdy": re.compile(
            rf"{b}(?P<m>{month})\.?\s+(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?\s*(?:-|–|—|~|to|until|through)\s*"
            rf"(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?(?!\d|:\d)(?![a-z]){year}"),
        "range_cjk": re.compile(
            r"(?:(?P<y>\d{4})年)?(?P<m1>\d{1,2})月(?P<d1>\d{1,2})[日号號]\s*(?:から|到|至|-|–|~|〜)\s*"
            r"(?:(?P<m2>\d{1,2})月)?(?P<d2>\d{1,2})[日号號]"),
        "dmy": re.compile(rf"{b}{day}\s*(?:of\s+|de\s+|del\s+)?(?P<m>{month})\.?{end}{year}"),
        "mdy": re.compile(rf"{b}(?P<m>{month})\.?\s+(?:the\s+)?{day}(?!\d|:\d)(?![a-z]){year}"),
        "cjk": re.compile(r"(?:(?P<y>\d{4})年)?(?P<m>\d{1,2})月(?P<d>\d{1,2})[日号號]"),
        "hangul": re.compile(r"(?:(?P<y>\d{4})년\s*)?(?P<m>\d{1,2})월\s*(?P<d>\d{1,2})일"),
        "iso": re.compile(r"(?<![\d\w-])(?P<y>20\d{2})([-/])(?P<m>\d{1,2})\2(?P<d>\d{1,2})(?![\d-])"),
        "numeric": re.compile(
            r"(?<![\d./-])(?P<a>\d{1,2})(?P<s>[./-])(?P<b>\d{1,2})(?P=s)(?P<y>20\d{2}|\d{2})(?![\d/-])"),
        "german_short": re.compile(r"(?<![\d.])(?P<d>3[01]|[12]\d|0?[1-9])\.(?P<m>1[0-2]|0?[1-9])\.(?!\d)"),
        "day_of_month": re.compile(r"(?<![a-z])(?:on|by|before|until) the (?P<d>3[01]|[12]\d|0?[1-9])"
                                   r"(?:st|nd|rd|th)(?![a-z])(?!\s+(?:of\s+)?(?:next|this|floor|row|item|page))"),
        "next_month_day": re.compile(
            r"(?<![a-z])(?P<d>3[01]|[12]\d|0?[1-9])(?:st|nd|rd|th)? of (?:the )?(?P<which>next|this) month|"
            r"(?:下个月|下個月|来月(?:の)?|다음\s*달)\s*(?P<d2>\d{1,2})[日号號일]"),
        "part_of_month": re.compile(
            rf"(?<![a-z])(?:the\s+)?(?P<part>first week of|last week of|early|beginning of|mid|middle of|late|end of)"
            rf"[\s-]+(?P<m>{month})(?![a-z])(?:\s+(?P<y>20\d{{2}}))?"),
        "month_year": re.compile(
            rf"(?<![\w/.-])(?P<m>{month})\.?\s+(?:de\s+|del\s+|of\s+)?(?P<y>20\d{{2}})(?![\d-])"),
        "cjk_month": re.compile(r"(?<!\d)(?:(?P<y>\d{4})年)?(?P<m>1[0-2]|0?[1-9])月(?!\s*\d{1,2}[日号號])(?!間)"),
        "in_month": re.compile(
            rf"(?<![a-z])(?:in|for|of|during|im|en|durante|a|em|au mois de|el mes de)\s+(?P<m>{month})(?![\w-])"
            r"(?!\s*\d)"),
        "month_in": re.compile(rf"(?P<m>{month})\s+(?:में|के महीने)"),
        "year": re.compile(
            r"(?<![\w$€£₹.,-])(?:(?:in|for|of|during|over|across|throughout|year|all|the year|en|em|im|pendant|nel|साल|वर्ष)\s+"
            r"(?P<y>20\d{2})(?![\d.,:%/-])(?!\s*(?:chf|usd|eur|gbp|inr|dollars?|euros?|rupees?|points?|units?))|"
            r"(?P<y2>20\d{2})(?=\s+(?:bills?|statements?|invoices?|payments?|top[- ]?ups?|orders?|transactions?|"
            r"taxes|tax return|report|में|का|की|के))|(?P<y3>20\d{2})(?:년|年(?![0-9]{1,2}月|間|间)))"),
        "weekday": re.compile(rf"(?<![\w-])(?:(?P<pre>{pre})\s*)?(?P<wd>{_alternation(weekdays)})"
                              rf"(?![a-z])(?P<post>\s+(?:{post})(?![a-z]))?"),
        "weekday_cjk": re.compile(r"(?P<pre>下个|下個|下|来週の|來週の|今週の|本周|这个|這個|这|這)?\s*"
                                  r"(?:(?:星期|周|週|礼拜|禮拜)(?P<zh>[一二三四五六日天])|(?P<ja>[月火水木金土日])曜日?)"),
        "relative": re.compile(
            r"(?<![a-z])(?:"
            r"(?P<d3>大后天|大後天)|"
            r"(?P<d2>day after tomorrow|overmorgen|pasado manana|apres-demain|apres demain|ubermorgen|dopodomani|"
            r"depois de amanha|परसों|परसो|明後日|后天|後天|모레|послезавтра)|"
            r"(?P<y2>day before yesterday|anteayer|avant-hier|vorgestern|l'altro ieri|anteontem|一昨日|前天)|"
            r"(?P<d1>tomorrow|manana|demain|morgen|domani|amanha|明日|明天|내일|завтра|غدا|غدًا)|"
            r"(?P<kal>कल)|"
            r"(?P<d0>today|tonight|hoy|esta noche|aujourd'hui|aujourd’hui|ce soir|heute|oggi|stasera|hoje|vandaag|"
            r"vanavond|आज|今日|今天|今晚|오늘|сегодня|اليوم)|"
            r"(?P<y1>yesterday|ayer|hier|gestern|ieri|ontem|gisteren|昨日|昨天|어제|вчера|أمس))(?![a-z])"),
        "in_n": re.compile(
            rf"(?<![a-z])(?:in|en|dans|dentro de|tra|fra|daqui a|over|within)\s+(?P<n>{number})\s*(?:{_UNIT_ALT})"
            r"(?![a-z])(?!\s+(?:ago|from))"),
        "n_later": re.compile(
            rf"(?<![a-z])(?P<n>{number}|a|an)\s*(?:{_UNIT_ALT}|(?P<u_night>nights?))(?![a-z])\s*"
            r"(?P<how>from now|from today|from tomorrow|later|after that|after(?!\s+(?:the\s+)?(?:\d|[a-z]+day))|"
            r"बाद|後|后|之后|之後|以后|以後|후|뒤)"),
        "n_after_weekday": re.compile(rf"(?<![a-z])(?P<n>{number}|a|an)\s+(?:{_UNIT_ALT})\s+(?:from|after)\s+(?:the\s+)?"),
        "n_ago": re.compile(
            rf"(?<![a-z])(?:(?P<n>{number}|a|an)\s*(?:{_UNIT_ALT})\s*(?:ago|earlier|atras|giorni fa|पहले|前|전)|"
            rf"(?:hace|il y a|vor|ha)\s+(?P<n2>{number})\s*(?:{_UNIT_ALT.replace('?P<u_', '?P<v_')}))(?![a-z])"),
        "past_n": re.compile(
            rf"(?<![a-z])(?P<lead>{_PAST_PERIOD}|{_NEXT_PERIOD})\s*(?P<n>{number})\s*(?:{_UNIT_ALT})(?![a-z])"),
        "n_past": re.compile(  # Japanese/Chinese/French order: 30日間, les 30 derniers jours
            rf"(?<![a-z])(?P<n>{number})\s*(?:(?P<lead>derniers|dernieres|prochains|prochaines|letzten|ultimi)\s*)?"
            rf"(?:{_UNIT_ALT})(?![a-z])"),
        "period": re.compile(
            r"(?<![a-z])(?:"
            r"(?P<next_week>next week|la semana que viene|la proxima semana|la semaine prochaine|nachste woche|"
            r"la prossima settimana|semana que vem|proxima semana|volgende week|अगले हफ्ते|अगले सप्ताह|来週(?!の)|"
            r"下周(?![一二三四五六日天])|下星期(?![一二三四五六日天])|다음\s*주(?![\s]*[월화수목금토일]요))|"
            r"(?P<last_week>last week|la semana pasada|la semaine derniere|letzte woche|vorige woche|la settimana scorsa|"
            r"semana passada|vorige week|पिछले हफ्ते|पिछले सप्ताह|先週|上周|上星期|지난\s*주)|"
            r"(?P<this_week>this week|esta semana|cette semaine|diese woche|questa settimana|deze week|इस हफ्ते|今週|本周|이번\s*주(?![\s]*[월화수목금토일]요))|"
            r"(?P<next_month>next month|el mes que viene|el proximo mes|le mois prochain|nachsten monat|nachster monat|"
            r"il mese prossimo|mes que vem|proximo mes|volgende maand|अगले महीने|来月|下个月(?!\d)|下個月(?!\d)|다음\s*달(?!\s*\d))|"
            r"(?P<last_month>last month|el mes pasado|le mois dernier|letzten monat|letzter monat|il mese scorso|"
            r"mes passado|vorige maand|पिछले महीने|先月|上个月|上個月|지난\s*달)|"
            r"(?P<this_month>this month|este mes|ce mois|diesen monat|dieser monat|questo mese|deze maand|इस महीने|今月|本月|这个月|이번\s*달)|"
            r"(?P<next_year>next year|el ano que viene|l'annee prochaine|nachstes jahr|अगले साल|来年|明年|내년)|"
            r"(?P<last_year>last year|el ano pasado|l'annee derniere|letztes jahr|l'anno scorso|ano passado|पिछले साल|去年|작년)|"
            r"(?P<this_year>this year|este ano|cette annee|dieses jahr|quest'anno|इस साल|今年|올해)|"
            r"(?P<last_quarter>last quarter|el trimestre pasado|letztes quartal)|"
            r"(?P<this_quarter>this quarter|este trimestre|dieses quartal)|"
            r"(?P<next_weekend>next weekend|el proximo fin de semana|nachstes wochenende)|"
            r"(?P<last_weekend>last weekend)|"
            r"(?P<weekend>this weekend|the weekend|este fin de semana|ce week-end|dieses wochenende|am wochenende|"
            r"questo fine settimana|इस वीकेंड|今週末|这个周末|这周末|周末)|"
            r"(?P<end_next_month>end of next month)|"
            r"(?P<end_month>(?:the )?end of (?:the |this )?month|fin de mes|fin du mois|ende des monats|月末|月底)|"
            r"(?P<end_year>(?:the )?end of (?:the |this )?year|年末|年底)|"
            r"(?P<end_week>(?:the )?end of (?:the |this )?week)|"
            r"(?P<start_next_month>(?:the )?(?:start|beginning) of next month)|"
            r"(?P<start_next_week>(?:the )?(?:start|beginning) of next week))(?![a-z])"),
    }


# Role words that come before the date (Latin), and markers that follow it (CJK, Hindi, Korean).
_ROLE_WORDS: tuple[tuple[str, str], ...] = (
    ("return_on", r"coming back|come back|back|return(?:ing)?|vuelta|regreso|volviendo|retour|revenant|zuruck|"
                  r"ruckflug|ritorno|volta|terug|वापसी"),
    ("check_out", r"check(?:ing)?[ -]?out|abreise|salida del hotel"),
    ("check_in", r"check(?:ing)?[ -]?in|llegada|arrivee|anreise|arrivo|chegada"),
    ("arrive_on", r"arriv(?:e|ing|al)"),
    ("depart_on", r"leav(?:e|ing)|depart(?:ing|ure)?|outbound|fly(?:ing)? out|salida|saliendo|ida|partant|"
                  r"abflug|hinflug|partenza|partida"),
    ("deadline", r"by|before|no later than|due(?: on| by)?|antes de|avant|bis spatestens|spatestens|entro|hasta el|"
                 r"at the latest"),
    ("since", r"since|desde|depuis|seit"),
    ("end_date", r"until|till|through|thru|jusqu'au|bis zum|fino al|ate"),
    ("start_date", r"from|starting|starting on|as of|a partir de|a partir du|ab dem|ab|dal|da|vanaf"),
)
_ROLES = tuple((role, re.compile(rf"(?<![a-z])(?:{pattern})(?![a-z])")) for role, pattern in _ROLE_WORDS)
_POSTFIX_ROLES: tuple[tuple[str, str], ...] = (
    ("start_date", r"から|から|起|부터|से"), ("end_date", r"まで|까지|तक"), ("deadline", r"までに|之前|以前|前|전까지|से पहले"),
    ("return_on", r"帰り|返程|복귀|को वापसी"), ("depart_on", r"出発|发|出发|출발"),
)
_POSTFIX = tuple((role, re.compile(rf"^\s*(?:{pattern})")) for role, pattern in _POSTFIX_ROLES)
_CLAUSE = re.compile(r"[.;!?。！？]")
_LODGING = re.compile(r"(?<![a-z])(?:hotel|room|stay|apartment|hostel|nights?|check ?in|accommodation|bnb|inn)(?![a-z])")
# "the week of 18 January", "the week starting Monday 25 January": the whole week, not the one day.
_WEEK_OF = re.compile(r"(?<![a-z])week\s+(?P<how>of|starting|commencing|beginning)\s+(?:on\s+)?(?:the\s+)?$")
_PAST = re.compile(r"(?<![a-z])(?:did|was|were|spent|paid|ordered|received|sent|bought|charged|history|previous|"
                   r"ago|been)(?![a-z])|था|थी|थे|गया|गई|हुआ|मिला|भेजा|पिछल|昨|先月|先週|しました|でした|了|过")


def _explicit(text: str, today: date, patterns: dict[str, re.Pattern[str]], langs: frozenset[str]) -> Iterator[_Found]:
    for name in ("range_dmy", "range_mdy"):
        for m in patterns[name].finditer(text):
            month = MONTHS[m["m"]]
            first = _calendar(m["y"], month, int(m["d1"]), today)
            last = _calendar(str(first.year) if first else None, month, int(m["d2"]), today)
            if first and last and last >= first:
                yield _Found(m.start(), m.end(), 0, "explicit", first, last, has_year=bool(m["y"]))
    for m in patterns["range_cjk"].finditer(text):
        first = _calendar(m["y"], int(m["m1"]), int(m["d1"]), today)
        if not first:
            continue
        month2 = int(m["m2"] or m["m1"])
        last = _calendar(str(first.year + (month2 < first.month)), month2, int(m["d2"]), today)
        if last and last >= first:
            yield _Found(m.start(), m.end(), 0, "explicit", first, last, has_year=bool(m["y"]))
    for name, priority in (("iso", 1), ("dmy", 2), ("mdy", 2), ("cjk", 2), ("hangul", 2)):
        for m in patterns[name].finditer(text):
            raw = m["m"]
            month = int(raw) if raw.isdigit() else MONTHS[raw]
            value = _calendar(m["y"], month, int(m["d"]), today)
            yield _Found(m.start(), m.end(), priority, "explicit", value, has_year=bool(m["y"]))
    for m in patterns["numeric"].finditer(text):
        a, b = int(m["a"]), int(m["b"])
        ambiguous = False
        if m["s"] == "." or a > 12:
            day, month = a, b
        elif b > 12:
            month, day = a, b
        else:  # 03/05: day or month first depends on the locale; month first, flagged
            month, day, ambiguous = a, b, a != b
        yield _Found(m.start(), m.end(), 3, "explicit", _calendar(m["y"], month, day, today), ambiguous=ambiguous,
                     has_year=True)
    if "de" in langs:
        for m in patterns["german_short"].finditer(text):
            yield _Found(m.start(), m.end(), 3, "explicit", _calendar(None, int(m["m"]), int(m["d"]), today))
    for m in patterns["day_of_month"].finditer(text):
        day = int(m["d"])
        value = None
        for offset in range(3):
            candidate = add_months(today.replace(day=1), offset)
            if day <= calendar.monthrange(candidate.year, candidate.month)[1] and candidate.replace(day=day) >= today:
                value = candidate.replace(day=day)
                break
        yield _Found(m.start(), m.end(), 3, "explicit", value)
    for m in patterns["next_month_day"].finditer(text):
        base = add_months(today.replace(day=1), 1 if (m["which"] or "next") == "next" else 0)
        day = int(m["d"] or m["d2"])
        if day <= calendar.monthrange(base.year, base.month)[1]:
            yield _Found(m.start(), m.end(), 2, "explicit", base.replace(day=day))


def _months_and_years(text: str, today: date, patterns: dict[str, re.Pattern[str]], langs: frozenset[str],
                      goal_folded: str) -> Iterator[_Found]:
    past = bool(_PAST.search(goal_folded))

    def for_month(month: int, year: str | None) -> tuple[date, date]:
        if year:
            return _month_range(int(year), month)
        y = today.year
        if past and month > today.month:
            y -= 1
        elif not past and month < today.month:
            y += 1
        start, end = _month_range(y, month)
        return (start if past else max(start, today)), end

    for m in patterns["part_of_month"].finditer(text):
        start, end = for_month(MONTHS[m["m"]], m["y"])
        start = start.replace(day=1)
        first, last = {"first week of": (1, 7), "early": (1, 10), "beginning of": (1, 7), "mid": (11, 20),
                       "middle of": (11, 20), "late": (21, end.day), "end of": (24, end.day),
                       "last week of": (end.day - 6, end.day)}[m["part"]]
        yield _Found(m.start(), m.end(), 3, "period", start.replace(day=first), start.replace(day=last))
    for m in patterns["month_year"].finditer(text):
        start, end = _month_range(int(m["y"]), MONTHS[m["m"]])
        yield _Found(m.start(), m.end(), 4, "period", start, end, has_year=True)
    for name in ("in_month", "month_in"):
        for m in patterns[name].finditer(text):
            if m["m"] in ("may", "mar", "sat", "set") and name == "in_month" and not m.group().startswith("im "):
                continue  # "may" and "mar" are words; only a capital "May" counts (checked below)
            start, end = for_month(MONTHS[m["m"]], None)
            yield _Found(m.start(), m.end(), 6, "period", start, end)
    if langs & {"ja", "zh"}:
        for m in patterns["cjk_month"].finditer(text):
            start, end = for_month(int(m["m"]), m["y"])
            yield _Found(m.start(), m.end(), 6, "period", start, end, has_year=bool(m["y"]))
    for m in patterns["year"].finditer(text):
        year = int(m["y"] or m["y2"] or m["y3"])
        yield _Found(m.start(), m.end(), 7, "period", date(year, 1, 1), date(year, 12, 31), has_year=True)


def _periods(text: str, today: date, patterns: dict[str, re.Pattern[str]], past: bool) -> Iterator[_Found]:
    monday = today - timedelta(days=today.weekday())
    for m in patterns["period"].finditer(text):
        kind = next(k for k, v in m.groupdict().items() if v)
        start: date
        end: date | None
        if kind.endswith("week") and kind.startswith(("next", "last", "this")):
            offset = {"next": 1, "last": -1, "this": 0}[kind.split("_")[0]]
            start = monday + timedelta(weeks=offset)
            end = start + timedelta(days=6)
            if offset == 0 and not past:
                start = today
        elif kind in ("next_month", "last_month", "this_month"):
            offset = {"next": 1, "last": -1, "this": 0}[kind.split("_")[0]]
            first = add_months(today.replace(day=1), offset)
            start, end = _month_range(first.year, first.month)
            if offset == 0 and not past:
                start = today
        elif kind in ("next_year", "last_year", "this_year"):
            year = today.year + {"next": 1, "last": -1, "this": 0}[kind.split("_")[0]]
            start, end = date(year, 1, 1), date(year, 12, 31)
            if kind == "this_year":
                end = today if past else end
        elif kind in ("last_quarter", "this_quarter"):
            quarter = (today.month - 1) // 3 - (kind == "last_quarter")
            first = add_months(date(today.year, 1, 1), 3 * quarter)
            start, end = first, add_months(first, 3) - timedelta(days=1)
        elif kind == "next_weekend":
            start, end = monday + timedelta(days=12), monday + timedelta(days=13)
        elif kind == "last_weekend":
            start, end = monday - timedelta(days=2), monday - timedelta(days=1)
        elif kind == "weekend":
            start, end = max(today, monday + timedelta(days=5)), monday + timedelta(days=6)
        elif kind == "end_month":
            start, end = _month_range(today.year, today.month)[1], None
        elif kind == "end_next_month":
            first = add_months(today.replace(day=1), 1)
            start, end = _month_range(first.year, first.month)[1], None
        elif kind == "end_year":
            start, end = date(today.year, 12, 31), None
        elif kind == "end_week":
            start, end = monday + timedelta(days=6), None
        elif kind == "start_next_month":
            start, end = add_months(today.replace(day=1), 1), None
        else:  # start_next_week
            start, end = monday + timedelta(weeks=1), None
        yield _Found(m.start(), m.end(), 6, "period", start, end)
    for m in patterns["past_n"].finditer(text):
        count = parse_number(m["n"], languages(text))
        if count is None:
            continue
        unit = _unit(m)
        backwards = bool(re.fullmatch(_PAST_PERIOD, m["lead"]))
        far = _shift(today, -count if backwards else count, unit)
        if far is not None:
            yield _Found(m.start(), m.end(), 5, "period", *((far, today) if backwards else (today, far)))
    for m in patterns["n_past"].finditer(text):
        lead = m["lead"] or ""
        around = text[max(0, m.start() - 6):m.start()] + text[m.end():m.end() + 3]
        if not lead and not re.search(r"过去|過去|最近|直近", around):
            continue
        count = parse_number(m["n"], languages(text))
        if count is None:
            continue
        backwards = lead not in ("prochains", "prochaines")
        far = _shift(today, -count if backwards else count, _unit(m))
        if far is not None:
            yield _Found(m.start(), m.end(), 5, "period", *((far, today) if backwards else (today, far)))


# "Friday 15 to Sunday 17 January", "Friday the 15th": a day of the month named by its weekday, with no month.
# Only where nothing follows that could make the number a count or a time.
_DAY_AFTER_WEEKDAY = re.compile(
    r"(?<![a-z])(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s+(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?"
    r"(?=\s*(?:to|and|until|till|through)\s|\s*[-,.;!?)\u2013\u2014](?!\d)|\s*$)")


def _named_days(text: str, today: date) -> Iterator[_Found]:
    for m in _DAY_AFTER_WEEKDAY.finditer(text):
        weekday, day = WEEKDAYS[m[1]], int(m[2])
        if not 1 <= day <= 31:
            continue
        dated = [d for n in range(400) if (d := today + timedelta(days=n)).day == day]
        value = next((d for d in dated[:6] if d.weekday() == weekday), dated[0] if dated else None)
        if value is not None:
            yield _Found(m.start(), m.end(), 3, "explicit", value=value, ambiguous=value.weekday() != weekday)


def _weekdays(text: str, today: date, patterns: dict[str, re.Pattern[str]]) -> Iterator[_Found]:
    for m in patterns["weekday"].finditer(text):
        word, pre, post = m["wd"], (m["pre"] or "").strip(), (m["post"] or "").strip()
        if word in _SHORT_WEEKDAYS and pre not in ("next", "this", "coming", "on", "following"):
            continue  # "sat", "sun" and "wed" alone (or after "the") are ordinary words
        weekday = WEEKDAYS.get(word, _PT_WEEKDAYS.get(word))
        assert weekday is not None
        yield _Found(m.start(), m.end(), 4, "weekday", weekday=weekday, pre=pre, post=post)
    for m in patterns["weekday_cjk"].finditer(text):
        wd = _CJK_DAY[m["zh"]] if m["zh"] else _JA_DAY[m["ja"]]
        yield _Found(m.start(), m.end(), 4, "weekday", weekday=wd, pre=(m["pre"] or "").strip())


def _resolve_weekday(found: _Found, today: date, previous: date | None) -> tuple[date, bool]:
    wd, pre, post = found.weekday, found.pre, found.post
    assert wd is not None
    monday_next = today + timedelta(days=7 - today.weekday())
    if post in ("after", "later", "following", "after that") or pre in ("following", "the following"):
        base = previous or _weekday_after(today, wd, strictly=False)
        return _weekday_after(base, wd, strictly=True), previous is None
    if pre in ("last", "past", "지난 주", "पिछले") or post in ("dernier", "passado"):
        return today - timedelta(days=(today.weekday() - wd) % 7 or 7), False
    if post == "after next":
        return _weekday_after(today, wd, strictly=True) + timedelta(days=7), False
    if pre in ("next", "the next"):  # "next Friday" is read as Friday of next week, and flagged
        return monday_next + timedelta(days=wd), True
    if pre in ("this", "coming", "este", "esta", "ce", "diesen", "diese", "questo", "deze", "इस", "今週の", "这",
               "这个", "這", "這個", "本周", "이번 주"):
        return _weekday_after(today, wd, strictly=False), False
    if pre in ("下", "下个", "下個", "来週の", "來週の", "다음 주"):
        return monday_next + timedelta(days=wd), False
    ambiguous = post in ("prochain", "que viene", "que vem", "prossimo") or pre in (
        "proximo", "proxima", "el proximo", "la proxima", "nachsten", "nachste", "prossimo", "volgende", "अगले")
    return _weekday_after(today, wd, strictly=True), ambiguous


def _relative(text: str, today: date, patterns: dict[str, re.Pattern[str]], past: bool,
              future: bool) -> Iterator[_Found]:
    for m in patterns["relative"].finditer(text):
        before = text[max(0, m.start() - 8):m.start()]
        if m["d1"] in ("manana", "morgen") and re.search(r"(?<![a-z])(?:por la|de la|am|jeden|guten|in the)\s+$", before):
            continue  # "in the morning", not "tomorrow"
        ambiguous = False
        if m["kal"]:  # कल is yesterday or tomorrow by tense; the tense is often absent
            offset = -1 if past and not future else 1
            ambiguous = not (past ^ future)
        else:
            offset = next(o for name, o in (("d3", 3), ("d2", 2), ("y2", -2), ("d1", 1), ("d0", 0), ("y1", -1))
                          if m[name])
            if m["d2"] in ("परसों", "परसो") and past:
                offset = -2
        yield _Found(m.start(), m.end(), 5, "relative", today + timedelta(days=offset), ambiguous=ambiguous)
    for m in patterns["in_n"].finditer(text):
        count = parse_number(m["n"], languages(text))
        if count is not None and _unit(m) != "year":
            yield _Found(m.start(), m.end(), 5, "relative", _shift(today, count, _unit(m)))
    for m in patterns["n_later"].finditer(text):
        count = 1 if m["n"] in ("a", "an") else parse_number(m["n"], languages(text))
        if count is None:
            continue
        unit = "day" if m.groupdict().get("u_night") else _unit(m)
        how = m["how"]
        if how in ("later", "after", "after that", "후", "뒤"):
            yield _Found(m.start(), m.end(), 5, "relative", _shift(today, count, unit), later=(count, unit))
        else:
            base = today + timedelta(days=1) if how == "from tomorrow" else today
            yield _Found(m.start(), m.end(), 5, "relative", _shift(base, count, unit))
    for m in patterns["n_ago"].finditer(text):
        raw = m["n"] or m["n2"]
        count = 1 if raw in ("a", "an") else parse_number(raw, languages(text))
        if count is None:
            continue
        groups = m.groupdict()
        unit = next(u for u in _UNIT_WORDS if groups.get(f"u_{u}") or groups.get(f"v_{u}"))
        yield _Found(m.start(), m.end(), 4, "relative", _shift(today, -count, unit))


def _role(text: str, start: int, previous_end: int, end: int, langs: frozenset[str]) -> str | None:
    """The nearest role word before the date (or marker after it), within its clause."""

    for role, pattern in _POSTFIX:
        m = pattern.match(text[end:end + 6])
        if m and ord(m.group().strip()[:1] or "a") > 0x024F:
            return role
    window = text[max(previous_end, start - 30):start]
    window = _CLAUSE.split(window)[-1]
    best: tuple[int, str] | None = None
    for role, pattern in _ROLES:
        for m in pattern.finditer(window):
            gap = window[m.end():].strip()
            adjacent = role in ("start_date", "end_date", "since", "deadline")
            if len(gap) > (6 if adjacent else 18) or (role == "deadline" and re.search(r"\d", gap)):
                continue  # "before 10am on Monday": the bound is on the time
            if m.group() == "due" and "it" in langs or m.group() == "da" and "it" not in langs:
                continue  # Italian "due" is two; "da" starts a date only in Italian
            if role == "arrive_on" and (re.search(r"\d", gap) or not _LODGING.search(text)):
                continue  # arriving is a check-in only where the goal books a room
            if best is None or m.end() > best[0]:
                best = (m.end(), role)
    return ("check_in" if best[1] == "arrive_on" else best[1]) if best else None


def _merge_weekdays(found: list[_Found], text: str) -> list[_Found]:
    """"Thursday 14 January" is one date; a weekday that disagrees flags it."""

    explicit = [f for f in found if f.kind == "explicit" and f.value]
    out: list[_Found] = []
    drop: set[int] = set()
    for item in found:
        if item.kind != "weekday":
            continue
        for other in explicit:
            between = text[item.end:other.start] if item.end <= other.start else text[other.end:item.start]
            if len(between) <= 6 and re.fullmatch(r"[\s,.()]*(?:the|den|le|el|il|,)?[\s,.()]*", between):
                assert other.value is not None
                out.append(replace(other, ambiguous=other.value.weekday() != item.weekday, priority=-1,
                                   start=min(other.start, item.start), end=max(other.end, item.end)))
                drop |= {id(item), id(other)}
                break
    return out + [f for f in found if id(f) not in drop]


def find_dates(goal: str, today: date) -> list[DateMention]:
    """Every date expression in the goal, resolved, in reading order."""

    text, offsets = fold_offsets(goal)
    langs = languages(goal)
    patterns = _patterns(langs)
    past = bool(_PAST.search(text))
    future = bool(re.search(r"(?<![a-z])(?:book|reserve|need|want)(?![a-z])|बुक|चाहिए|लिए|जाना|जाऊंगा|जाएंगे|होगा", text))
    found = [*_explicit(text, today, patterns, langs), *_months_and_years(text, today, patterns, langs, text),
             *_periods(text, today, patterns, past), *_weekdays(text, today, patterns), *_named_days(text, today),
             *_relative(text, today, patterns, past, future)]
    # "in May": "may" counts as a month only when written with a capital
    for m in re.finditer(r"(?<![A-Za-z])(?:[Ii]n|[Ff]or|[Oo]f|[Dd]uring)\s+May(?![A-Za-z])(?!\s*\d)", goal):
        start = offsets.index(m.start()) if m.start() in offsets else None
        if start is not None:
            year = today.year + (5 < today.month and not past)
            first, last = _month_range(year, 5)
            found.append(_Found(start, offsets.index(m.end() - 1) + 1, 6, "period", first, last))
    found = _merge_weekdays(found, text)
    chosen: list[_Found] = []
    for item in sorted(found, key=lambda f: (f.priority, -(f.end - f.start), f.start)):
        if item.value is None and item.weekday is None:
            continue
        if not any(item.start < other.end and other.start < item.end for other in chosen):
            chosen.append(item)
    chosen.sort(key=lambda f: f.start)
    out: list[DateMention] = []
    previous: date | None = None
    previous_end = 0
    for item in chosen:
        value, end_value, ambiguous = item.value, item.end_value, item.ambiguous
        if item.kind == "weekday":
            value, ambiguous = _resolve_weekday(item, today, previous)
        elif item.later is not None and previous is not None:
            value = _shift(previous, *item.later) or value
        assert value is not None
        start = item.start
        offset = patterns["n_after_weekday"].search(text[max(0, item.start - 24):item.start])
        if offset and offset.end() == len(text[max(0, item.start - 24):item.start]) and item.end_value is None:
            count = 1 if offset["n"] in ("a", "an") else parse_number(offset["n"], langs)
            shifted = None if count is None else _shift(value, count, _unit(offset))
            if shifted is not None:
                value = shifted
                start = max(0, item.start - 24) + offset.start()
        kind = item.kind
        if end_value is None and (week := _WEEK_OF.search(text[max(0, start - 40):start])):
            if week["how"] == "of":
                value -= timedelta(days=value.weekday())
            end_value, kind = value + timedelta(days=6), "week"
        a, b = offsets[start], offsets[item.end - 1] + 1
        role = _role(text, start, previous_end, item.end, langs)
        if item.kind == "explicit" and not item.has_year and value > today and end_value is None and \
                (role == "since" or (past and _PAST.search(_CLAUSE.split(text[:item.start])[-1]))):
            value = _latest_occurrence(value.month, value.day, today) or value
        out.append(DateMention(value=value, start=a, end=b, text=goal[a:b].strip(), role=role, end_value=end_value,
                               ambiguous=ambiguous, kind=kind))
        previous = end_value or value
        previous_end = item.end
    return _pair_ranges(goal, out)


def _pair_ranges(goal: str, mentions: list[DateMention]) -> list[DateMention]:
    """"12 March to 15 March", "from Monday to Wednesday": the second date closes the first."""

    out = list(mentions)
    for index in range(1, len(out)):
        first, second = out[index - 1], out[index]
        between = fold(goal[first.end:second.start])
        if not re.fullmatch(r"\s*(?:-|–|—|~|to|and|until|till|al|au|bis|a|à|ao|tot|से|から|到|至|〜)\s*"
                            r"(?:the\s+|el\s+|le\s+|den\s+)?", between):
            continue
        if first.role not in (None, "start_date"):
            continue  # "leaving Friday and back Monday" already says which is which
        later = second.value
        while later < first.value:  # "Friday to Monday", "28 December to 3 January"
            later = later + timedelta(weeks=1) if second.kind == "weekday" else add_months(later, 12)
        out[index - 1] = replace(first, role="start_date")
        out[index] = replace(second, value=later,
                             role="end_date" if second.role in (None, "end_date") else second.role)
    return out


def parse_date(expression: str, today: date) -> date | None:
    """One date from a short expression, e.g. a model-written "this Friday"."""

    mentions = find_dates(expression, today)
    if len(mentions) != 1 or mentions[0].ambiguous or mentions[0].end_value:
        return None
    return mentions[0].value
