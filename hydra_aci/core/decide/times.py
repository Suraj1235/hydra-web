"""Clock times and time bounds from the goal's words (24-hour "HH:MM").

Why: "halb acht" is 07:30, "half past seven" is 07:30, "8 de la tarde" is 20:00
and "after 6pm" is a lower bound, not a departure time. A bare "at 8" is taken
only when a word says which half of the day; nothing else is guessed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

from .lang import languages
from .numbers import CJK_NUMBER, number_pattern, parse_number
from .text import fold_offsets


@dataclass(frozen=True)
class TimeMention:
    value: str  # "HH:MM"
    start: int
    end: int
    text: str
    role: str | None = None  # None (at), "after", "before", "end"
    ambiguous: bool = False


_AM = r"a\.?m\.?"
_PM = r"p\.?m\.?"
_AP = rf"(?P<ap>{_AM}|{_PM})(?![a-z])"
# words that fix the half of the day; "dinner" and "tonight" mean evening
_EVENING = re.compile(r"(?<![a-z])(dinner|evening|tonight|night|afternoon|noche|tarde|cena|soir|diner|abend[s]?|"
                      r"abendessen|nachmittags?|sera|pomeriggio|noite|avond)(?![a-z])|शाम|रात|दोपहर|夜|晚|下午|午後|저녁|오후")
_MORNING = re.compile(r"(?<![a-z])(morning|breakfast|manana|matin|morgens|vormittags?|mattina|manha|ochtend)(?![a-z])|"
                      r"सुबह|朝|早上|上午|午前|아침|오전")
_PM_MARK = frozenset({"पीएम", "शाम", "रात", "दोपहर", "午後", "夜", "下午", "晚上", "晚", "傍晚", "오후", "저녁", "de la tarde",
                      "de la noche", "du soir", "de l'apres-midi", "abends", "nachmittags", "di sera",
                      "del pomeriggio", "da tarde", "da noite", "in the afternoon", "in the evening", "at night",
                      "pm"})
_AM_MARK = frozenset({"एएम", "सुबह", "午前", "朝", "早上", "上午", "오전", "아침", "de la manana", "du matin", "morgens",
                      "di mattina", "da manha", "in the morning", "am"})

_DAY_PARTS = (r"de la manana|de la tarde|de la noche|du matin|du soir|de l'apres-midi|morgens|abends|nachmittags|"
              r"di mattina|di sera|del pomeriggio|da manha|da tarde|da noite|in the morning|in the afternoon|"
              r"in the evening|at night")


@lru_cache(maxsize=32)
def _patterns(langs: frozenset[str]) -> tuple[tuple[str, re.Pattern[str]], ...]:
    n = number_pattern(langs, digits=r"\d{1,2}(?!\d)")
    patterns = [
        ("hm", rf"(?<![\w:.,$€£₹])(?P<h>[01]?\d|2[0-3])(?::|h(?=\d))(?P<min>[0-5]\d)(?![\d:])(?:\s*{_AP})?"),
        ("uhr", r"(?<![\w:.])(?P<h>[01]?\d|2[0-3])\s*uhr(?:\s*(?P<min>[0-5]\d)(?!\d))?"),
        ("hap", rf"(?<![\w:.])(?P<h>1[0-2]|0?[1-9])\s*{_AP}"),
        ("hh", r"(?<![\w:.,$€£₹])(?P<h>[01]?\d|2[0-3])\s*(?:h|heures)(?![a-z0-9])(?!\s*(?:\d|of))"),
        ("oclock", rf"(?P<h>{n})\s+o'?clock(?![a-z])"),
        ("past", rf"(?<![a-z])(?:(?P<half>half past)|(?P<qpast>(?:a )?quarter past)|(?P<qto>(?:a )?quarter (?:to|till)))"
                 rf"\s+(?P<h>{n})(?:\s*{_AP})?"),
        ("de_half", rf"(?<![a-z])(?:(?P<half>halb)|(?P<qpast>viertel nach)|(?P<qto>viertel vor))\s+(?P<h>{n})"),
        ("alas", rf"(?<![a-z])(?:a las|a la|alle|all'|as|om)\s+(?P<h>{n})"
                 rf"(?:\s*(?:h|horas?)(?![a-z]))?(?:\s+(?:y|e)\s+(?P<frac>media|mezza|meia|cuarto|un quarto))?"
                 rf"(?:\s+(?P<part>{_DAY_PARTS}))?"),
        ("at", rf"(?<![a-z])(?:at|um|à)\s+(?P<h>{n})(?![\w:.$%])(?!\s*(?:people|persons?|guests|stars?|rooms?|of|km|"
               rf"miles?|%|chf|usd|eur|dollars?|euros?)(?![a-z]))(?:\s+(?P<part>{_DAY_PARTS}))?"),
        ("hindi", r"(?P<part>सुबह|दोपहर|शाम|रात)?\s*(?:के\s+)?(?:(?P<frac>साढ़े|साढे|सवा|पौने)\s+)?(?P<h>\d{1,2})(?::(?P<min>\d\d))?\s*बजे"),
        ("ja", r"(?P<part>午前|午後|朝|夜)?\s*(?P<h>\d{1,2})時(?:(?P<half>半)|(?P<min>\d{1,2})分)?(?!間)"),
        ("zh", rf"(?P<part>上午|下午|晚上|早上|中午|傍晚)?\s*(?P<h>\d{{1,2}}|{CJK_NUMBER})[点點](?:(?P<half>半)|(?P<min>\d{{1,2}})分?)?"),
        ("ko", r"(?P<part>오전|오후|저녁|아침)?\s*(?P<h>\d{1,2})시(?!간)(?:\s*(?:(?P<half>반)|(?P<min>\d{1,2})분))?"),
        ("noon", r"(?<![a-z])(?P<word>noon|midday|mediodia|midi|mittag|mezzogiorno|meio-dia|midnight|medianoche|minuit|"
                 r"mitternacht|mezzanotte|meia-noite)(?![a-z])"),
    ]
    allowed = {"hindi": {"hi"}, "ja": {"ja", "zh"}, "zh": {"zh", "ja"}, "ko": {"ko"}, "de_half": {"de"},
               "uhr": {"de"}}  # kanji-only Japanese reads as Chinese
    return tuple((name, re.compile(pattern)) for name, pattern in patterns
                 if name not in allowed or allowed[name] & langs)


_GERMAN_ON = re.compile(r"\s*(?:montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonnabend|sonntag|wochenende|"
                        r"\d{1,2}\.)")
_MIDNIGHT = ("midnight", "medianoche", "minuit", "mitternacht", "mezzanotte", "meia-noite")
_AFTER = re.compile(r"(?<![a-z])(?:after|later than|not before|no earlier than|despues de|apres|nach|dopo(?: le)?|"
                    r"depois(?: das| de)?)\s*$")
_BEFORE = re.compile(r"(?<![a-z])(?:before|by|no later than|until|till|antes de(?: las)?|avant|vor|bis(?: spatestens)?|"
                     r"prima(?: delle)?|antes das)\s*$")
_RANGE_SEP = re.compile(r"\s*(?:to|until|till|-|–|~|〜|a|à|bis|al|alle|到|至|से)\s*(?:las\s+)?")
_AFTER_POST = re.compile(r"^\s*(?:以降|以后|以後|之后|之後|過ぎ|के बाद|이후)")
_BEFORE_POST = re.compile(r"^\s*(?:まで|之前|以前|前に|से पहले|까지|이전)")
_BETWEEN = re.compile(r"(?<![a-z])(?:between|entre|zwischen|tra|fra)\s+(?P<a>\d{1,2}(?::\d\d)?)\s*(?P<ap1>am|pm|a\.m\.|p\.m\.)?"
                      r"\s*(?:and|y|et|und|e|-|–)\s*(?P<b>\d{1,2}(?::\d\d)?)\s*(?P<ap2>am|pm|a\.m\.|p\.m\.|uhr|h)?"
                      r"(?![a-z\d])")


def _half(hour: int, mark: str | None, default: int | None = None) -> tuple[int, bool]:
    """The 24-hour value given a half-day mark; ``default`` 12 assumes afternoon."""

    if mark:
        if mark.startswith("p") or mark in _PM_MARK:
            return hour % 12 + 12, False
        if mark.startswith("a") or mark in _AM_MARK:
            return hour % 12, False
    if default is not None and hour < 12:
        return hour % 12 + default, False
    return hour, False


def _context_half(text: str, start: int) -> int | None:
    """12 when an evening word is near, 0 for a morning word, else None."""

    window = text[max(0, start - 60):start + 40]
    if _EVENING.search(window):
        return 12
    if _MORNING.search(window):
        return 0
    return None


def find_times(goal: str) -> list[TimeMention]:
    """Every clock time, with "after"/"before" bounds marked."""

    text, offsets = fold_offsets(goal)
    langs = languages(goal)
    found: list[tuple[int, int, str, str | None, bool]] = []

    def free(start: int, end: int) -> bool:
        return not any(start < e and s < end for s, e, *_ in found)

    def add(start: int, end: int, hour: int, minute: int = 0, role: str | None = None,
            ambiguous: bool = False) -> None:
        if 0 <= hour <= 23 and 0 <= minute <= 59 and free(start, end):
            found.append((start, end, f"{hour:02d}:{minute:02d}", role, ambiguous))

    for m in _BETWEEN.finditer(text):
        ap2 = (m["ap2"] or "").replace(".", "")
        ap1 = (m["ap1"] or "").replace(".", "") or (ap2 if ap2 in ("am", "pm") else "")
        if not ap2 and ":" not in m["a"] + m["b"]:
            continue  # "between 2 and 4" without a unit may be anything
        values = []
        for raw, mark in ((m["a"], ap1), (m["b"], ap2 if ap2 in ("am", "pm") else "")):
            hour, _, minute = raw.partition(":")
            values.append((_half(int(hour), mark or None)[0], int(minute or 0)))
        add(m.start(), m.start("b"), *values[0], role="after")
        add(m.start("b"), m.end(), *values[1], role="before")

    for name, pattern in _patterns(langs):
        for m in pattern.finditer(text):
            groups = m.groupdict()
            if name == "noon":
                add(m.start(), m.end(), 0 if m["word"] in _MIDNIGHT else 12)
                continue
            raw = m["h"]
            hour = parse_number(raw, langs) if raw else None
            if hour is None or hour > 23:
                continue
            minute = int(groups.get("min") or 0)
            if groups.get("half") and name not in ("past", "de_half"):
                minute = 30
            mark = (groups.get("part") or groups.get("ap") or "").replace(".", "") or None
            if "de" in langs and mark == "am" and re.search(r"\d\s+am$", m.group()) \
                    and _GERMAN_ON.match(text[m.end():]):
                continue  # German "am" is "on": "für 6 am Freitag"
            if name == "past":
                if groups.get("half"):
                    minute = 30
                elif groups.get("qpast"):
                    minute = 15
                else:
                    hour, minute = hour - 1, 45
            if name == "de_half":
                if groups.get("half"):
                    hour, minute = hour - 1, 30
                elif groups.get("qpast"):
                    minute = 15
                else:
                    hour, minute = hour - 1, 45
                context = _context_half(text, m.start())
                hour, _ = _half(hour, None, context)
                add(m.start(), m.end(), hour, minute, ambiguous=context is None)
                continue
            if name == "hindi" and groups.get("frac"):
                hour, minute = {"साढ़े": (hour, 30), "साढे": (hour, 30), "सवा": (hour, 15),
                                "पौने": (hour - 1, 45)}[groups["frac"]]
            if name == "alas" and groups.get("frac"):
                minute = 15 if groups["frac"] in ("cuarto", "un quarto") else 30
            context = _context_half(text, m.start()) if mark is None else None
            if name == "at" and context is None and mark is None:
                continue  # "at 8" alone: which half is unknown
            if name in ("past", "oclock", "at") or (name == "alas" and mark is None and hour <= 12):
                hour, _ = _half(hour, mark, context)
                add(m.start(), m.end(), hour, minute, ambiguous=mark is None and context is None and hour <= 12)
                continue
            if mark is not None:
                hour, _ = _half(hour, mark)
            add(m.start(), m.end(), hour, minute)

    out = []
    for start, end, value, role, ambiguous in sorted(found):
        if role is None:
            before = text[max(0, start - 25):start]
            after = text[end:end + 8]
            if _AFTER.search(before) or _AFTER_POST.match(after):
                role = "after"
            elif any(e <= start and r is None and _RANGE_SEP.fullmatch(text[e:start]) for _, e, _, r, _ in found):
                role = "end"
            elif _BEFORE.search(before) or _BEFORE_POST.match(after):
                role = "before"
        a, b = offsets[start], offsets[end - 1] + 1
        out.append(TimeMention(value, a, b, goal[a:b].strip(), role, ambiguous))
    return out
