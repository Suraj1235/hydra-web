"""Which languages a goal is written in, to gate words that collide across them.

Why: number and role words of one language are ordinary words of another.
Italian "due" is two, English "due" is owed; Spanish "once" is eleven. So a
language's ambiguous words count only when the goal shows that language. Scripts
decide the non-Latin ones; Latin languages need two function words, or one
word no other language here shares. English words always count.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

_SCRIPTS: tuple[tuple[str, int, int], ...] = (
    ("hi", 0x0900, 0x097F), ("ja", 0x3040, 0x30FF), ("ko", 0xAC00, 0xD7AF), ("ko", 0x1100, 0x11FF),
    ("zh", 0x4E00, 0x9FFF), ("ru", 0x0400, 0x04FF), ("ar", 0x0600, 0x06FF), ("th", 0x0E00, 0x0E7F),
)

# (function words, words strong enough on their own)
_LATIN: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    lang: (frozenset(words.split()), frozenset(strong.split()))
    for lang, (words, strong) in {
        "es": ("el la los las un una de del para por con en mi mis y que al reserva busca quiero vuelo vuelos "
               "personas adultos niños noches días semana hasta desde entre pasado próximo cenar",
               "mañana vuelos quiero busca envía próximo adultos niños habitación muéstrame cenar reserva pasado"),
        "fr": ("le la les des du un une de pour avec je mon ma mes et au aux dans vol personnes adultes enfants "
               "semaine jours nuits chez moins réserve trouve",
               "demain après pour vendredi trouve montre réserve personnes adultes enfants"),
        "de": ("der die das den ein eine einen und für von nach am vom bis um mit nicht tage wochen personen "
               "erwachsene zimmer tisch flug zug höchstens abends",
               "für nach übermorgen nächsten erwachsene reserviere bestelle zeig höchstens uhr"),
        "it": ("il lo gli le un una di da per con su mio mia e al dal alle giorni persone adulti bambini volo treno",
               "domani dopodomani cerca cerco prenota persone adulti bambini prossimo venerdì biglietti massimo"),
        "pt": ("o os um uma do da dos das para com em no na de e minha meu dias semana pessoas adultos crianças voo",
               "amanhã voo orçamento pessoas crianças próxima às"),
        "nl": ("de het een van naar met voor op niet dagen weken personen trein vlucht tot",
               "overmorgen vlucht volgende naar"),
    }.items()
}

_WORD = re.compile(r"\w+")


@lru_cache(maxsize=512)
def languages(text: str) -> frozenset[str]:
    """The goal's languages, always including ``en``."""

    found = {"en"}
    scripts: set[str] = set()
    for char in text:
        code = ord(char)
        if code < 0x0250:
            continue
        for lang, low, high in _SCRIPTS:
            if low <= code <= high and unicodedata.category(char)[0] == "L":
                scripts.add(lang)
    if "ja" in scripts:
        scripts.discard("zh")  # kanji with kana is Japanese
    found |= scripts
    words = set(_WORD.findall(unicodedata.normalize("NFKC", text).casefold()))
    for lang, (common, strong) in _LATIN.items():
        if words & strong or len(words & common) >= 2:
            found.add(lang)
    return frozenset(found)
