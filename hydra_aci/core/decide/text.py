"""Unicode text handling shared by goal extraction, retrieval and grounding.

Why: the first Hydra tokenised with ``[a-z0-9]+``, so a Hindi or Japanese goal
matched nothing (research report 04). Words here keep every letter, mark and
digit of any script, scripts written without spaces are also cut into character
bigrams, and accents are folded only for Latin, Greek and Cyrillic letters,
where they do not carry the vowel (stripping Devanagari marks would).
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from functools import lru_cache

_LATIN_LIKE = ((0x0000, 0x024F), (0x0370, 0x03FF), (0x0400, 0x04FF), (0x1E00, 0x1EFF))
_NO_SPACE = ((0x3040, 0x30FF), (0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF),
             (0x0E00, 0x0E7F), (0x0E80, 0x0EFF), (0x1780, 0x17FF), (0x1000, 0x109F))

# Function words of the languages goal extraction knows; they never identify a
# command, an element or a value.
STOPWORDS = frozenset("""
a an the of to in on at for from by with and or not is are be was were am i me my mine we us our you your
it its this that these those his her their them he she they please can could would will shall do does did
if then else so just also some any all one find show tell give get what which who when where how
de la el los las un una unos unas y o en con por para del al mi mis su sus que le les des du au aux et ou
un une je mon ma mes pour sur dans der die das den dem ein eine einen und oder zu im am von mit mein meine
il lo gli le uno di da e o per con su mio mia os as um uma do dos das no na nos nas meu minha
""".split())


def _in(code: int, ranges: tuple[tuple[int, int], ...]) -> bool:
    return any(low <= code <= high for low, high in ranges)


@lru_cache(maxsize=16_384)
def _pieces(char: str) -> tuple[tuple[str, bool], ...]:
    """The folded pieces of one character, each with "is a combining mark"."""

    out = []
    for piece in unicodedata.normalize("NFKC", char).casefold():
        digit = unicodedata.decimal(piece, None)
        if digit is not None:
            out.append((str(digit), False))
            continue
        decomposed = unicodedata.normalize("NFD", piece)
        if _in(ord(decomposed[0]), _LATIN_LIKE) and decomposed[0].isalpha():
            piece = decomposed[0]
        out.append((piece, unicodedata.category(piece) == "Mn"))
    return tuple(out)


def fold_offsets(text: str) -> tuple[str, list[int]]:
    """Casefold, strip Latin accents and write every digit as ASCII; ``offsets[i]`` is the
    source index of folded char ``i``.

    The offsets let a match on folded text quote the person's own words.
    """

    if text.isascii():
        return text.casefold(), list(range(len(text) + 1))
    out: list[str] = []
    offsets: list[int] = []
    for index, char in enumerate(text):
        for piece, mark in _pieces(char):
            if mark and out and _in(ord(out[-1]), _LATIN_LIKE):
                continue  # an accent written as its own character
            out.append(piece)
            offsets.append(index)
    offsets.append(len(text))
    return "".join(out), offsets


@lru_cache(maxsize=20_000)
def _fold_short(text: str) -> str:
    return fold_offsets(text)[0]


def fold(text: str) -> str:
    if text.isascii():
        return text.casefold()
    return _fold_short(text) if len(text) <= 512 else fold_offsets(text)[0]


def _no_space(char: str) -> bool:
    return _in(ord(char), _NO_SPACE)


def words(text: str) -> list[str]:
    """Runs of letters, marks and digits; runs of space-less scripts become bigrams."""

    runs: list[str] = []
    current: list[str] = []
    for char in fold(text):
        if unicodedata.category(char)[0] in "LMN":
            if current and _no_space(current[-1]) != _no_space(char):
                runs.append("".join(current))
                current = []
            current.append(char)
        elif current:
            runs.append("".join(current))
            current = []
    if current:
        runs.append("".join(current))
    out: list[str] = []
    for run in runs:
        if _no_space(run[0]) and len(run) > 2:
            out.extend(run[i:i + 2] for i in range(len(run) - 1))
        else:
            out.append(run)
    return out


def stem(word: str) -> str:
    """Light plural stripping for Latin words, so "flights" meets "flight"."""

    if len(word) <= 3 or not word.isascii():
        return word
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith(("sses", "xes", "ches", "shes")):
        return word[:-2]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


@lru_cache(maxsize=20_000)
def _terms(text: str) -> tuple[str, ...]:
    return tuple(stem(word) for word in words(text))


def terms(text: str) -> list[str]:
    return list(_terms(text))


def content_terms(text: str) -> set[str]:
    """Stemmed words without function words: what a phrase is about."""

    return {term for term in _terms(text) if term not in STOPWORDS}


@lru_cache(maxsize=20_000)
def ngrams(text: str, n: int = 3) -> frozenset[str]:
    joined = " ".join(words(text))
    if not joined:
        return frozenset()
    padded = f" {joined} "
    return frozenset(padded[i:i + n] for i in range(max(1, len(padded) - n + 1)))


def jaccard(left: Iterable[str], right: Iterable[str]) -> float:
    a, b = set(left), set(right)
    return len(a & b) / len(a | b) if a and b else 0.0


def similarity(query: str, text: str) -> float:
    """Lexical similarity in 0..1: word coverage of the query plus character trigrams."""

    wanted = content_terms(query) or set(_terms(query))
    if not wanted:
        return 0.0
    coverage = len(wanted & set(_terms(text))) / len(wanted)
    return 0.7 * coverage + 0.3 * jaccard(ngrams(query), ngrams(text))


def covered(value: str, text: str) -> bool:
    """True when every word of ``value`` appears in ``text`` (order-free, stemmed).

    Used to trace a model-written value to the person's words: "noise cancelling
    headphones" is in "noise-cancelling headphones", "John Doe" is in neither.
    """

    wanted = [term for term in terms(value) if term not in STOPWORDS] or terms(value)
    have = set(terms(text))
    return bool(wanted) and all(term in have for term in wanted)
