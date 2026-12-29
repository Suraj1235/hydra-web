"""Numbers written as digits or words, in several languages and numbering systems.

Why: "two adults", "fifty dollars", "a family of four", "1'200.50", "1.200,50",
"5 lakh", "5万円" and "三天" all state numbers a parameter needs; the model should
not convert them. Words of a language are read only when the goal shows that
language (:mod:`.lang`), because "due" or "once" mean something else in English.
"""

from __future__ import annotations

import re
from functools import lru_cache

from .text import fold

_UNITS = "one two three four five six seven eight nine".split()
_TEENS = "ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()

_WORDS: dict[str, str] = {
    "es": "uno=1 un=1 una=1 dos=2 tres=3 cuatro=4 cinco=5 seis=6 siete=7 ocho=8 nueve=9 diez=10 once=11 doce=12 "
          "quince=15 veinte=20 treinta=30 cincuenta=50 cien=100 mil=1000",
    "fr": "un=1 une=1 deux=2 trois=3 quatre=4 cinq=5 six=6 sept=7 huit=8 neuf=9 dix=10 onze=11 douze=12 quinze=15 "
          "vingt=20 trente=30 cinquante=50 cent=100 mille=1000",
    "de": "ein=1 eins=1 eine=1 einen=1 zwei=2 drei=3 vier=4 funf=5 sechs=6 sieben=7 acht=8 neun=9 zehn=10 elf=11 "
          "zwolf=12 zwanzig=20 dreissig=30 funfzig=50 hundert=100 tausend=1000",
    "it": "uno=1 una=1 un=1 due=2 tre=3 quattro=4 cinque=5 sei=6 sette=7 otto=8 nove=9 dieci=10 undici=11 dodici=12 "
          "venti=20 cinquanta=50 cento=100 mille=1000",
    "pt": "um=1 uma=1 dois=2 duas=2 tres=3 quatro=4 cinco=5 seis=6 sete=7 oito=8 nove=9 dez=10 onze=11 doze=12 "
          "vinte=20 cinquenta=50 cem=100 mil=1000",
    "nl": "een=1 twee=2 drie=3 vier=4 vijf=5 zes=6 zeven=7 acht=8 negen=9 tien=10 elf=11 twaalf=12",
    "hi": "एक=1 दो=2 तीन=3 चार=4 पांच=5 पाँच=5 छह=6 छः=6 सात=7 आठ=8 नौ=9 दस=10 ग्यारह=11 बारह=12 बीस=20 पचास=50 सौ=100",
    "ko": "한=1 두=2 세=3 네=4 다섯=5 여섯=6 일곱=7 여덟=8 아홉=9 열=10",
}
_CJK_DIGITS = {c: i for i, c in enumerate("零一二三四五六七八九")} | {"〇": 0, "两": 2, "兩": 2}
_CJK_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10_000, "萬": 10_000, "億": 100_000_000, "亿": 100_000_000}
CJK_NUMBER = "[零〇一二三四五六七八九十百千万萬億亿两兩]+"


def _english_words() -> dict[str, int]:
    out = {word: i for i, word in enumerate(_UNITS, 1)}
    out |= {word: i for i, word in enumerate(_TEENS, 10)}
    for i, ten in enumerate(_TENS, 2):
        out[ten] = i * 10
        for j, unit in enumerate(_UNITS, 1):
            out[f"{ten} {unit}"] = out[f"{ten}-{unit}"] = i * 10 + j
    for word, value in list(out.items()) + [("a", 1), ("an", 1)]:
        out[f"{word} hundred"] = value * 100
        out[f"{word} thousand"] = value * 1000
    out |= {"a dozen": 12, "one dozen": 12, "a couple": 2, "half a dozen": 6, "a single": 1}
    return out


ENGLISH = _english_words()


@lru_cache(maxsize=32)
def word_values(langs: frozenset[str]) -> dict[str, int]:
    """Number words usable for a goal in ``langs`` (English always)."""

    out = dict(ENGLISH)
    for lang in sorted(langs):
        for pair in _WORDS.get(lang, "").split():
            word, _, value = pair.partition("=")
            out.setdefault(fold(word), int(value))
    return out


@lru_cache(maxsize=32)
def number_pattern(langs: frozenset[str], *, digits: str = r"\d{1,4}(?!\d)") -> str:
    """A regex alternative matching one number in ``langs`` (longest word first)."""

    words = sorted((w for w in word_values(langs) if w.isascii() or not _is_cjk(w)), key=len, reverse=True)
    alternation = "|".join(re.escape(w) for w in words)
    cjk = f"|{CJK_NUMBER}" if langs & {"ja", "zh"} else ""
    return rf"(?:(?<![\d.,]){digits}|(?<![a-z])(?:{alternation})(?![a-z]){cjk})"


def _is_cjk(word: str) -> bool:
    return any("\u3400" <= c <= "\u9fff" for c in word)


def cjk_number(text: str) -> int | None:
    """二十五 -> 25, 三百 -> 300, 五万 -> 50000, 两 -> 2."""

    if not text or any(c not in _CJK_DIGITS and c not in _CJK_UNITS for c in text):
        return None
    total = section = digit = 0
    for char in text:
        if char in _CJK_DIGITS:
            digit = _CJK_DIGITS[char]
        else:
            unit = _CJK_UNITS[char]
            if unit >= 10_000:
                total = (total + section + digit) * unit
                section = 0
            else:
                section += (digit or 1) * unit
            digit = 0
    return total + section + digit


def parse_number(token: str, langs: frozenset[str]) -> int | None:
    token = fold(token).strip()
    if re.fullmatch(r"\d+", token):
        return int(token)
    value = word_values(langs).get(token)
    return value if value is not None else cjk_number(token)


# Amounts as written: 1,200.50 · 1.200,50 · 1'200 · 1 200 · 1,00,000 · 1,5
AMOUNT = r"\d{1,3}(?:[,.' \u00a0\u202f]\d{2,3}(?!\d))+(?:[.,]\d{1,2}(?!\d))?|\d+(?:[.,]\d{1,3}(?!\d))?"


def parse_amount(text: str) -> float | int | None:
    """The value of a written amount; grouping is read from the separators."""

    raw = re.sub(r"[\s'\u00a0\u202f]", "", text)
    if "," in raw and "." in raw:
        decimal = "," if raw.rfind(",") > raw.rfind(".") else "."
        raw = raw.replace("," if decimal == "." else ".", "").replace(decimal, ".")
    elif "," in raw or "." in raw:
        separator = "," if "," in raw else "."
        groups = raw.split(separator)
        # "1,200" / "1.200" / "1,00,000" group thousands; "1,5" / "0.125" are decimals
        grouping = (len(groups[-1]) == 3 and groups[0] not in ("", "0")
                    and all(len(g) in (2, 3) for g in groups[1:]))
        raw = raw.replace(separator, "") if grouping else raw.replace(separator, ".")
    try:
        value = float(raw)
    except ValueError:
        return None
    return int(value) if value.is_integer() and abs(value) < 2**53 else value


# A multiplier word right after the digits.
MULTIPLIERS: tuple[tuple[str, int], ...] = (
    (r"k(?![a-z])", 1_000), (r"thousand(?![a-z])", 1_000), (r"tausend(?![a-z])", 1_000), (r"mil(?![a-z])", 1_000),
    (r"(?:million|millionen|millones|millions|mn|m(?![a-z/]))", 1_000_000), (r"(?:billion|bn)(?![a-z])", 1_000_000_000),
    (r"(?:lakh|lac|लाख)s?", 100_000), (r"(?:crore|करोड़|करोड)s?", 10_000_000), (r"(?:हज़ार|हजार)", 1_000),
    (r"千", 1_000), (r"万|萬", 10_000), (r"億|亿", 100_000_000), (r"(?:만)", 10_000),
)
MULTIPLIER = "|".join(pattern for pattern, _ in MULTIPLIERS)


def multiplier(word: str | None) -> int:
    if not word:
        return 1
    return next((value for pattern, value in MULTIPLIERS if re.fullmatch(pattern, word.strip())), 1)
