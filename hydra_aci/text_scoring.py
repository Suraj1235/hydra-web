"""hydra_aci/text_scoring.py -- shared, dependency-free text ranking + typed
value extraction for goal-focused reading.

PURE LEAF MODULE: stdlib ``re``/``math`` only; imports NOTHING from ``hydra_aci``,
so it can never participate in an import cycle (placed at the top level rather
than in ``runtime/`` on purpose -- importing ``runtime`` eagerly pulls in the
whole orchestrator chain, which this must not need).

Consolidates what was duplicated / scattered:
  - the IDF line-scoring core (``orchestrator._focus_text_on_goal`` and
    ``action_executor._search_text_payload`` had two copies with divergent
    stopword lists),
  - the grounding stopword list (was ``orchestrator._GROUNDING_STOPWORDS``),
  - the value-seeking goal test (was ``llm_policy._goal_seeks_a_value`` /
    ``_VALUE_SEEKING_MARKERS``),
  - a NEW typed value-line retention (version / price / date / count) that keeps
    a value-shaped answer line VERBATIM even when it has zero lexical overlap
    with the goal.

CRITICAL: retention returns the original line VERBATIM (never a normalized
value), because ``orchestrator._answer_grounded_in_evidence`` grounds an answer
by digit-substring matching against the retrieved evidence text -- a normalized
value would break that match.
"""
from __future__ import annotations

import math
import re
from typing import List, Optional, Set, Tuple

#: The driver prompt renders only the first ``PROMPT_RENDER_WINDOW`` chars of the
#: latest tool output (``llm_policy._LATEST_OUTPUT_SNIPPET_LIMIT``). Ranking and
#: retention must land the answer WITHIN this window. Single source of truth.
PROMPT_RENDER_WINDOW = 12000


#: Filler words that must NOT count as a "significant" token in ranking/grounding
#: (else a fabricated answer passes just for containing "this"/"page"/"result").
GROUNDING_STOPWORDS = frozenset({
    "this", "that", "these", "those", "with", "from", "have", "has", "had", "been",
    "will", "would", "could", "should", "your", "you", "there", "here", "which",
    "what", "when", "where", "were", "was", "are", "the", "and", "for", "but",
    "not", "they", "them", "their", "about", "into", "over", "under", "then",
    "than", "http", "https", "html", "www", "com", "page", "content", "data",
    "result", "none", "true", "false", "null", "text", "value", "answer",
    "found", "based", "shown", "shows", "show", "using", "used", "per", "via",
})


#: Phrasings that signal the goal wants a concrete value/finding (drives the
#: "answerless done is a hollow success" demotion and value-line retention).
#: Whole words only -- matched against the goal's FIRST token after stripping
#: punctuation, never as a prefix, so `whole`, `whether` and `however` are not
#: swept in by the letters they happen to start with.
_INTERROGATIVE_OPENINGS = frozenset(
    {"who", "whose", "whom", "what", "what's", "which", "when", "where", "why", "how"}
)

_VALUE_SEEKING_MARKERS = (
    "how many", "how much", "what is", "what's", "what are", "which ",
    "state the", "state its", "state a ", "find the", "name the", "name one",
    "record ", "note the", "summarize", "tell me", "report the", "when did",
    "when was", "what year", "what version", "identify the", "how long",
    "give me", "provide ", "list the", "list all", "determine ", "return the",
    "return a", "calculate", "confirm the", "confirm whether", "check if",
    "check whether", "get the", "look up", "where is", "where are", "who is",
    "who are", "count the", "count how", "verify the", "extract the",
    "fetch the", "show me", "display the", "cite ", "locate the", "compare",
)


def goal_seeks_a_value(goal: str) -> bool:
    """True when the goal asks for a concrete value/finding (a question mark or a
    value-seeking phrase)."""
    if not isinstance(goal, str):
        return False
    g = goal.lower()
    if "?" in g or any(m in g for m in _VALUE_SEEKING_MARKERS):
        return True
    # AND AN INTERROGATIVE OPENING IS A QUESTION, "?" or not. This gate switches
    # final-answer synthesis off entirely -- when it is False the run retrieves
    # correctly and then declines to state anything -- and it decided on a
    # hand-maintained table of phrasings. MEASURED, the table had a hole exactly
    # where the commonest web question sits:
    #
    #     what is the capital of Peru   True
    #     which company owns Instagram  True
    #     who founded SpaceX            False   <- no answer composed
    #
    # A RULE rather than four more table entries: `who`, `whose`, `whom` and
    # `why` were all missing, and appending them closes this hole while leaving
    # the next one open. A goal whose FIRST word is an interrogative is a
    # question -- a property of English, not a list to remember to extend.
    #
    # FIRST word only, deliberately. "check what happens when you click submit"
    # is an instruction that happens to contain an interrogative, and the table
    # above still handles mid-sentence phrasings ("...tell me the codename")
    # that no opening-word rule can see. The two are complementary.
    first = g.lstrip().split(" ", 1)[0].strip(",;:'\"")
    if first in _INTERROGATIVE_OPENINGS:
        return True
    # AND A CLAUSE THAT ASKS FOR A REPORT IS A QUESTION TOO, however the goal
    # opens. MEASURED 2026-09-02 on two walled pages served from the public
    # archive -- 129,278 and 56,403 chars retrieved -- and the run stated
    # nothing, because neither goal had a "?" or an interrogative first word:
    #
    #     Give the page's title and the names of the first three items ...   False
    #     Open <url> in the browser and give the names of the first three ... False
    #     Name one company hiring ...                                         True
    #
    # The third was True only because "name one" sat in the table. A rule, as
    # above: any CLAUSE whose first word asks for a report makes the goal
    # value-seeking, so an action-then-report goal ("open X and give the names")
    # composes its answer while "click submit", "add it to the cart" and "check
    # what happens when you click" stay instructions. First word of each clause
    # only -- "the given details" and "sends a report" are not requests.
    for clause in _clauses(g):
        head = clause.split(" ", 1)[0].strip(",;:'\"")
        # A clause that OPENS with an interrogative is a question wherever it
        # sits: "According to RFC 9110, ..., what does it mean for ..." (OB06,
        # 2026-09-02) demanded no answer because only the goal's first word was
        # asked. "check what happens when you click" still opens with "check".
        if head in _REPORT_VERBS or head in _INTERROGATIVE_OPENINGS:
            return True
        if clause.startswith("find out"):
            return True
    return False


#: Verbs that open a clause asking Hydra to REPORT something. Deliberately not
#: "find", "get", "show", "open" or "check": those are as often actions.
_REPORT_VERBS = frozenset({
    "give", "name", "list", "tell", "report", "identify", "provide", "return",
    "state", "extract", "summarize", "summarise", "describe", "determine", "count",
})

_CLAUSE_SPLIT = re.compile(r"[,;]|\band\b|\bthen\b")


def _clauses(goal_lower: str) -> list[str]:
    """The goal's clauses: split on commas, semicolons, 'and' and 'then'."""
    return [c.strip() for c in _CLAUSE_SPLIT.split(goal_lower) if c and c.strip()]


#: Typed value-shape regexes. Each matches the ORIGINAL substring in a line; the
#: whole matching line is retained verbatim (see module docstring).
VALUE_PATTERNS = {
    # 2.7, v3.13.6, 1.0.0
    "version": re.compile(r"\bv?\d+\.\d+(?:\.\d+)*\b", re.IGNORECASE),
    # $19.99, £1,299, €3.50, or a bare 19.99 money amount
    "price": re.compile(r"[$£€]\s?\d[\d,]*(?:\.\d+)?|\b\d[\d,]*\.\d{2}\b"),
    # 1991, 2026-07-24, 24/02/1991, "20 February 1991", "Feb 1991"
    "date": re.compile(
        r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b|"
        r"\b(?:\d{1,2}\s+)?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{4}\b|"
        r"\b(?:19|20)\d{2}\b",
        re.IGNORECASE,
    ),
    # 09:42, 7:30 pm, 06:05:30 -- a CLOCK time, which no other pattern here
    # can see: "09:42" has no year, no month name and no slash-separated
    # triple, so `date` misses it entirely. A 0-23 / 0-59 shape is required so
    # an aspect ratio ("16:9") and a score ("3:1") are not swept in.
    "time": re.compile(
        r"(?<![\d:])(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?![\d:])"
        r"\s*(?:[ap]\.?m\.?)?",
        re.IGNORECASE,
    ),
    # 68.22 %, 16.5%, "68 percent". Checked before `count` because a bare
    # `count` match would swallow the digits and lose the unit -- the share
    # IS the percent sign, and an answer that drops it is a different claim.
    "percent": re.compile(
        r"\b\d{1,3}(?:\.\d+)?\s*(?:%|percent\b|per cent\b)",
        re.IGNORECASE,
    ),
    # A NUMBER NEXT TO A UNIT: "2 hours 45 minutes", "12.4 km", "1.2 GB",
    # "18.87 kg", "155 mph", "23 C". One kind rather than one per unit
    # family -- they are all the same shape, and the next unit (bandwidth,
    # torque) then needs no new mechanism. Checked before `count`, which
    # would otherwise match the digits and lose the unit; a quantity without
    # its unit is a different claim.
    "quantity": re.compile(
        r"\b\d[\d,]*(?:\.\d+)?\s*(?:kilometres|kilometers|kilograms|gigabytes|megabytes|kilobytes|kilogram|minutes|seconds|gallons|minute|second|months|metres|meters|inches|pounds|ounces|tonnes|litres|liters|gallon|hours|weeks|month|years|miles|yards|grams|pound|ounce|bytes|km\/h|litre|liter|hour|mins|secs|days|week|year|mile|feet|foot|inch|yard|gram|tons|hrs|min|sec|day|lbs|mph|kph|hr|km|cm|mm|kg|mg|lb|oz|gb|mb|kb|tb|ml)\b"
        r"|\b\d[\d,]*(?:\.\d+)?\s*(?:°|deg(?:rees)?\b)\s*[cf]?\b",
        re.IGNORECASE,
    ),
    # A HEX IDENTIFIER: a sha256 digest, a git commit sha, a uuid, an md5
    # checksum, a hex colour. Seven hex chars is the shortest form anyone
    # quotes (an abbreviated commit sha), and requiring at least one DIGIT
    # keeps ordinary words out -- 'deadbeef' is hex-shaped but so are
    # 'facade', 'decade' and 'defaced', which are English.
    "hexid": re.compile(
        r"(?<![0-9a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{7,}(?![0-9a-f])"
        r"|#[0-9a-f]{6}\b"
        r"|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
        re.IGNORECASE,
    ),
    # A COUNT: any multi-digit number, an ordinal, but NOT a bare year (least
    # specific -- checked last).
    #
    # This was `\b\d[\d,]{1,}(?:\.\d+)?\b` -- any 2+ digit number -- which was
    # wrong in BOTH directions at once, MEASURED on OB09/OB11 where each run
    # returned page chrome, called itself `verified_success` at ONE step, and
    # `_run_came_back_empty` waved it through:
    #
    #   TOO BROAD: a bare year is a number, so `2023` inside the citation
    #     "OECD (2023) - with minor processing by Our World in Data" and
    #     "for years 2020 to 2025" inside navigation chrome both read as "a
    #     count was found". A year is ALREADY the date kind; letting it double
    #     as count evidence lets two distinct kinds share one piece of
    #     evidence, so a goal seeking both is satisfied by either.
    #
    #   TOO NARROW: the CORRECT answer to a ranking question -- "Florida is the
    #     3rd most populous U.S. state." -- matched NOTHING, because
    #     `\d[\d,]{1,}` needs two digit characters and `3rd` has one. A goal
    #     that asks "which is the third most populous" is answered by an
    #     ORDINAL, and this could not see one. So the right answer was judged
    #     empty-handed and the run would keep hunting after finding it.
    #
    # Fixed here rather than at the one gate that noticed, because a year is not
    # a count anywhere in this system and an ordinal is a count everywhere --
    # `retain_value_lines` and `_compress_dump_to_values` ask this same question
    # and shared the same blind spot.
    #
    # The exclusion is EXACTLY the bare `19xx`/`20xx` the date pattern already
    # recognises, so "1500 employees", "2,020 units" and "84.1" keep their count
    # evidence and an ordinary quantity is untouched.
    "count": re.compile(
        r"\b\d+(?:st|nd|rd|th)\b"
        r"|\b(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)\b"
        r"|\b(?!(?:19|20)\d{2}\b)\d[\d,]{1,}(?:\.\d+)?\b",
        re.IGNORECASE,
    ),
}


#: The dimensions a measurement question asks about, each in BOTH the forms
#: English gives it: the adjective a "how ..." question uses, and the noun a
#: "what is the ... of" question uses. One table, because the same question asked
#: the other way is the same question.
#:
#: MEASURED at e710593 on 29 ordinary web questions whose answer IS a typed
#: value: 16 named no kind at all, and the largest single class was this one --
#: the adjective half was listed and not one of its noun twins was, so
#:
#:     "How tall is the Burj Khalifa?"        -> ['quantity']
#:     "What is the height of Mount Everest?" -> []
#:
#: An empty kind list is not a small loss. `target_resolver._data_kind_fit`
#: (weight 250_000) returns 0.0 for EVERY candidate before it looks at one, and
#: `_primary_source_fit` (100_000) is gated on this function too -- so 350_000 of
#: the ranking signal, more than a full trust level, switched off silently and
#: the destination was picked on title words alone. `retain_value_lines` below
#: iterates the same list, so the measurement line was not kept either.
#:
#: Both regexes are GENERATED from this table rather than written twice, so the
#: two halves cannot drift apart again -- which is exactly how they got here.
_DIMENSION_ADJECTIVE_TO_NOUN = {
    "long": "length",
    "far": "distance",
    "big": "size",
    "heavy": "weight",
    "fast": "speed",
    "tall": "height",
    "deep": "depth",
    "wide": "width",
}

#: Word-bounded on BOTH sides, with only a plural `s` allowed after -- NOT
#: `_keyword_pattern`'s three-letter inflection, which would let `speed` match
#: `speedrunner` and `size` match `sizeable`. This is the substring trap that
#: version/conversion, count/discount and time/times each cost a live failure
#: for, and a dimension noun sits inside ordinary words (`lightweight`,
#: `resize`) often enough that the tighter bound is the only safe form.
_DIMENSION_NOUN_RE = re.compile(
    r"\b(?:%s)s?\b" % "|".join(_DIMENSION_ADJECTIVE_TO_NOUN.values()),
    re.IGNORECASE,
)
_DIMENSION_ADJECTIVE_RE = re.compile(
    r"\bhow (?:%s)\b" % "|".join(_DIMENSION_ADJECTIVE_TO_NOUN),
    re.IGNORECASE,
)


#: Goal keyword -> value type it implies. Order = retention priority.
_TYPE_KEYWORDS = {
    # "release"/"released" is deliberately NOT a version signal -- it is a
    # substring of the date signal "released" and collides ("what year was it
    # released" wants a date, not a version). Require the explicit word "version".
    "version": ("version",),
    # A goal names a value kind with the word its domain uses -- a "fare", the
    # "cheapest" one -- not the dictionary word "price". Without those, a whole
    # class of value goals reports NO kind at all, which silently switches off
    # every kind-aware behaviour downstream (destination ranking below, and this
    # module's own typed value-line retention).
    # MONEY, by any of the words its domain uses. "revenue", "sales", "income",
    # "profit" and "turnover" were missing, so a financial figure implied no kind
    # at all and every kind-aware mechanism went quiet for it -- measured, an SEC
    # filing question classified as ['date'] only and its dump could not be
    # compressed toward the number it contained. Financial and investor pages are
    # one of the largest categories on the web.
    "price": ("price", "cost", "how much", "fee", "amount", "salary", "fare",
              "cheap", "revenue", "sales", "income", "profit", "turnover",
              "earnings", "valuation", "market cap", "$", "£", "€"),
    "date": ("date", "when ", "when did", "when was", "year", "released",
             "founded", "born", "published", "launched"),
    # A CLOCK time. Word-bounded and deliberately narrow: "time" inside
    # "sometimes"/"timeline"/"timezone" would classify half of all goals as
    # time goals -- the substring trap that `version` inside `conversion` and
    # `order` inside `author order` each cost a live failure for. "times" is
    # excluded on purpose: it reads as a count ("how many times").
    "time": (re.compile(r"\btime\b(?!s)", re.IGNORECASE),
             "hh:mm", "o'clock", "oclock", "opening hours", "what hour"),
    # A PERCENTAGE. "share" alone is not enough -- `_keyword_pattern` allows a
    # short inflection, so it would match "shared" and "shares" and classify a
    # file-sharing question as a percentage goal. The phrases below can only
    # mean a proportion.
    "percent": ("percent", "percentage", "%", "market share", "share of",
                "what share", "proportion"),
    # The goal NAMES a unit, or asks a how-<dimension> question. Generated
    # from the same unit list as the pattern above so the two cannot drift.
    "quantity": (
        # UNAMBIGUOUS unit tokens only. The text pattern above requires a
        # NUMBER before the unit, so it is safe with "min"; a goal mentions a
        # bare unit word anywhere, and "the min and max of the range" is not a
        # question about minutes. Dropped every unit that is also an ordinary
        # word or collides with `date` (year, month, day).
        re.compile(r"\b(?:kilometres|kilometers|fahrenheit|kilograms|gigabytes|megabytes|kilobytes|gallons|minutes|seconds|celsius|metres|meters|pounds|ounces|tonnes|litres|liters|miles|grams|km\/h|hours|lbs|mph|kph|km|cm|mm|kg|mg|oz|gb|mb|kb|tb|ml)\b", re.IGNORECASE),
        # A how-<dimension> question names its unit implicitly -- and so does
        # the SAME question asked with the dimension's noun ("what is the
        # height of"). Both generated from `_DIMENSION_ADJECTIVE_TO_NOUN`.
        _DIMENSION_ADJECTIVE_RE,
        _DIMENSION_NOUN_RE,
        "temperature", "degrees",
    ),
    # Words that can only mean a hex identifier. 'hash' alone is excluded --
    # '#hashtag' and 'hash out a plan' are ordinary English, and the trap of
    # a too-eager keyword has cost live failures for compare/comparison,
    # order/author order, version/conversion and time/times.
    "hexid": ("digest", "checksum", "sha256", "sha-256", "sha1", "sha-1",
              "md5", "commit sha", "uuid", "guid", "hex string", "hex value",
              "hash value", "hash of", "etag", "fingerprint"),
    "count": ("how many", "count", "number of", "total", "quantity",
              "population", "rating", "score"),
}


def _keyword_pattern(keyword: "str | re.Pattern[str]") -> str:
    """A keyword must match a WORD, not any substring that happens to contain it.

    Plain containment classified "conversion" as a version goal, "update" as a
    date goal and "discount"/"account" as count goals. Currency symbols have no
    word boundary, so they keep matching literally.

    The LEADING boundary is what kills the false positives -- in "conversion",
    "version" is preceded by a word character, so it no longer matches; likewise
    "count" inside "discount"/"account" and "date" inside "update". A short
    inflection is still allowed after it, because goals say "cheaper", "prices",
    "versions"; the bound keeps that from re-opening the hole ("fee" must not
    match "feedback").
    """
    # A compiled pattern is used VERBATIM. The inflection allowance below is
    # right for stems ("versions", "prices", "cheaper") and wrong for a word
    # whose plural means something else -- "times" is a count, not a clock -- so
    # a kind that needs an exact word can now say so instead of enumerating
    # every phrasing that might contain it.
    if isinstance(keyword, re.Pattern):
        return keyword.pattern
    text = keyword.strip()
    if not text[:1].isalnum():
        return re.escape(text)
    return rf"\b{re.escape(text)}[a-z]{{0,3}}\b"


_TYPE_PATTERNS = {
    value_type: re.compile("|".join(_keyword_pattern(k) for k in keywords))
    for value_type, keywords in _TYPE_KEYWORDS.items()
}


def goal_value_types(goal: str) -> List[str]:
    """Return the value TYPE(s) the goal implies (subset of VALUE_PATTERNS keys),
    in retention-priority order. Empty when the goal implies no typed value."""
    g = (goal or "").lower()
    return [vt for vt, pattern in _TYPE_PATTERNS.items() if pattern.search(g)]


def tokenize_goal(goal: str) -> Set[str]:
    """Significant goal tokens for ranking: alphanumeric runs of length >= 3 that
    are not grounding stopwords. Shared by both read call sites (they used to
    diverge -- one dropped len<3, the other len<2 with a different stoplist)."""
    return {
        t for t in re.findall(r"[a-z0-9.]+", (goal or "").lower())
        if len(t) >= 3 and t not in GROUNDING_STOPWORDS
    }


def split_lines(text: str) -> List[str]:
    """Stripped, non-empty lines in reading order -- the shared indexing basis for
    ranking and retention."""
    return [ln.strip() for ln in re.split(r"[\r\n]+", text or "") if ln.strip()]


def rank_lines(lines: List[str], tokens: Set[str]) -> List[Tuple[float, int, str]]:
    """IDF-weighted ranking of *lines* against goal *tokens*.

    Returns ``(score, original_index, line)`` for score>0 lines, sorted by
    ``(-score, index)``. A token present on a large fraction of lines gets ~0
    weight, so a ubiquitous goal token cannot crowd the one distinctive answer
    line out of the top-N cut (the C6 failure of raw token-hit counting)."""
    if not lines or not tokens:
        return []
    lows = [ln.lower() for ln in lines]
    n_lines = len(lines)
    df = {t: 0 for t in tokens}
    for low in lows:
        for t in tokens:
            if t in low:
                df[t] += 1
    weight = {t: math.log(1.0 + n_lines / (1.0 + df[t])) for t in tokens}
    scored: List[Tuple[float, int, str]] = []
    for i, (ln, low) in enumerate(zip(lines, lows)):
        s = sum(weight[t] for t in tokens if t in low)
        if s > 0.0:
            scored.append((s, i, ln))
    scored.sort(key=lambda r: (-r[0], r[1]))
    return scored


def retain_value_line(lines: List[str], goal: str) -> Optional[Tuple[int, str]]:
    """Return ``(index, line)`` of the best line carrying a value of a TYPE the
    goal implies (version/price/date/count), scanning ALL *lines* -- not just
    token-matched ones -- so a value with zero lexical overlap with the goal
    still survives the top-N cut. The line is returned VERBATIM. Returns None
    when the goal implies no value type or no line matches.

    Types are tried in priority order; within a type the first match in reading
    order wins (deterministic, and the head of a page is the likeliest answer
    location for a value read)."""
    kept = retain_value_lines(lines, goal)
    return kept[0] if kept else None


#: A line carrying this delimiter came from a real <table> row -- `_HTMLToMarkdown`
#: emits it between `td`/`th` cells and nowhere else, so prose can never be
#: mistaken for a row.
_ROW_DELIMITER = "|"

#: Rows kept for one lookup. A lookup names ONE key; a handful of neighbours
#: costs little and a 500-row table must never become the answer.
_MAX_KEY_ROWS = 5

#: Tokens a goal uses that are never a row key.
_KEY_STOPWORDS = frozenset({
    "the", "what", "which", "is", "of", "for", "and", "a", "an", "in", "on",
    "release", "line", "version", "row", "column", "value", "price", "rate",
    "codename", "name", "model", "give", "me", "tell", "about", "does", "do",
    "has", "have", "was", "were", "its", "it", "this", "that", "page",
})


#: A kept line this short with no sentence-ending punctuation is a TERM or a
#: heading, not an answer. Only such a line pulls its neighbour, so an excerpt
#: cannot silently double in size.
_TERM_LABEL_MAX_CHARS = 40

#: Lines of definition body a term may pull. Two covers a wrapped sentence
#: without dragging in the next unrelated entry.
_DEFINITION_LINES = 2


#: Scale headers as published: "(in thousands)", "US$ millions", "(000s)",
#: "figures in crore". Anchored to CAPTION shape -- a parenthetical or a short
#: line -- never to bare prose, so "millions of users visited" cannot scale an
#: unrelated number nearby.
_SCALE_WORDS = {
    "thousand": "thousands", "thousands": "thousands", "000s": "thousands",
    "000": "thousands", "k": "thousands",
    "million": "millions", "millions": "millions", "mn": "millions",
    "m": "millions",
    "billion": "billions", "billions": "billions", "bn": "billions",
    "crore": "crore", "crores": "crore", "lakh": "lakhs", "lakhs": "lakhs",
}

_SCALE_RE = re.compile(
    r"(?:\bin\s+|\bus\$\s*|\bamounts?\s+in\s+|\bfigures?\s+in\s+|\()\s*"
    r"(thousands?|millions?|billions?|crores?|lakhs?|000s?|mn|bn)\b",
    re.IGNORECASE,
)

#: How far above a value its caption may sit. A header twenty rows up belongs to
#: a different block.
_SCALE_LOOKBACK = 6


def scale_near_value(lines: List[str], index: int) -> Optional[str]:
    """The scale multiplier that governs the value on line *index*, or None.

    MEASURED on a World Bank indicator page: the population cell reads
    "1,463,865.52" under an "in thousands" caption, i.e. 1.4638 BILLION. Reported
    bare it is wrong by a factor of 1000, and wrong CONFIDENTLY -- a reader
    cannot see the omission. Scale captions are boilerplate on essentially every
    financial statement, national-statistics page and investor deck.

    ATTACHED, NEVER MULTIPLIED IN PLACE. `_answer_grounded_in_evidence` grounds
    an answer by digit-substring matching against the retrieved text, so
    rewriting the cell to 1,463,865,520 would make a now-CORRECT answer fail as a
    fabrication. Returning the scale lets the composer write
    "1,463,865.52 thousand = 1.46 billion", where both operands stay grounded and
    the existing shown-calculation allowance accepts the result.
    """
    if not lines or not (0 <= index < len(lines)):
        return None
    for offset in range(0, _SCALE_LOOKBACK + 1):
        i = index - offset
        if i < 0:
            break
        text = str(lines[i]).strip()
        # A caption is short, or parenthesised. A sentence is neither, which is
        # what keeps "millions of users visited last year" out.
        if len(text) > 60 and not text.startswith("("):
            continue
        match = _SCALE_RE.search(text)
        if match:
            return _SCALE_WORDS.get(match.group(1).lower().rstrip("s"), None) or \
                _SCALE_WORDS.get(match.group(1).lower())
    return None


def stitch_definition_neighbours(
    lines: List[str], kept: List[int]
) -> List[int]:
    """Kept line indices, plus the definition body that follows a TERM label.

    `rank_lines` scores every line independently, so a reference doc's shape

        colno
        The column corresponding to pos (may be None).

    keeps the term (rare token, high IDF) and drops the answer beside it: the
    definition line shares no token with the question -- it contains none of
    "colno", "attribute" or "hold" -- so it scores exactly 0 and never enters the
    top-N. MEASURED on R06, where the run reported that `colno` "is not
    explicitly mentioned in the provided documentation" while sitting one line
    above its own definition.

    The class is every glossary, API reference, FAQ, dt/dd pair and spec: the
    term is findable, the sentence beside it is not, and no value-kind retention
    can help because a prose definition has no typed shape.

    Only a LABEL-shaped kept line pulls anything -- short, no sentence-ending
    punctuation. A kept line that is already a sentence is its own answer, so an
    ordinary prose excerpt is untouched and nothing doubles.
    """
    if not lines or not kept:
        return []
    out = set()
    for index in kept:
        if not (0 <= index < len(lines)):
            continue
        out.add(index)
        text = str(lines[index]).strip()
        if len(text) > _TERM_LABEL_MAX_CHARS or text.endswith((".", "!", "?", ":")):
            continue  # a sentence is its own answer
        for offset in range(1, _DEFINITION_LINES + 1):
            nxt = index + offset
            if nxt >= len(lines):
                break
            body = str(lines[nxt]).strip()
            if not body:
                break
            out.add(nxt)
            if body.endswith((".", "!", "?")):
                break  # the definition finished
    return sorted(out)


def key_anchored_rows(lines: List[str], goal: str) -> List[str]:
    """Table rows whose cells contain a KEY the goal names, in reading order.

    A lookup is a join: "the codename of Node.js 22" means "the row whose
    version cell is 22". Neither existing mechanism can express that. Value
    retention is shape-driven -- it keeps a line for containing something
    date-shaped -- and cannot say WHICH row. Ranking cannot either: every row of
    a release table shares nearly all its tokens with every other row, so IDF
    flattens them to near-identical scores.

    MEASURED on R13 after cell delimiters landed: every row survived, delimited,
    and the answer was a table dump -- the one row the question was about had no
    better claim on the budget than the twenty it was not.

    Bounded so this cannot become a second ranking system: only delimiter-bearing
    lines are eligible, the key must match as a WHOLE token (so `22` never
    matches `2022` or `v2.2.1` -- the substring trap that has cost live failures
    for compare/comparison, order/author order and version/conversion), and the
    result is capped.
    """
    if not lines or not goal:
        return []
    keys = [
        tok for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9.\-]*", str(goal).lower())
        if tok not in _KEY_STOPWORDS and tok not in GROUNDING_STOPWORDS
    ]
    if not keys:
        return []
    def _hit(text: str) -> bool:
        low = text.lower()
        return any(
            re.search(rf"(?<![a-z0-9.]){re.escape(k)}(?![a-z0-9.])", low) for k in keys
        )

    # THE KEY COLUMN FIRST. A lookup key lives in the row's first cell; matching
    # anywhere in the row lets an unrelated cell answer for it. Measured: the key
    # "22" matched "Apr 22, 2025" in the v24 row, so the wrong release was kept
    # alongside the right one. Only when no first-cell match exists anywhere does
    # a whole-row match count, which keeps a table whose key is not leftmost
    # reachable instead of unreadable.
    rows = [ln for ln in lines if _ROW_DELIMITER in ln]
    keyed = [ln for ln in rows if _hit(ln.split(_ROW_DELIMITER, 1)[0])]
    out = keyed or [ln for ln in rows if _hit(ln)]
    return out[:_MAX_KEY_ROWS]


#: Words that mean "the earliest one". Word-bounded: `first` inside `firstly`
#: and `original` inside `original-equipment` are the substring trap that has
#: cost live failures for compare/comparison, order/author order and
#: version/conversion.
_OLDEST_GOAL_RE = re.compile(
    r"(?<![a-z])(?:very\s+)?(?:first|earliest|oldest|original|initial)(?![a-z-])",
    re.IGNORECASE,
)


def goal_wants_the_oldest(goal: str) -> bool:
    """True when the goal asks for the EARLIEST entry rather than the latest."""
    return bool(_OLDEST_GOAL_RE.search(str(goal or "")))


def retain_value_lines(lines: List[str], goal: str) -> List[Tuple[int, str]]:
    """One ``(index, line)`` per value TYPE the goal implies, each VERBATIM.

    ``retain_value_line`` (singular) returns only the FIRST type's match, and types
    are tried in priority order version -> price -> date -> count. So for a goal
    needing BOTH a version and a date, the version scan completes over the whole
    document before ``date`` is tried -- and since every language article carries a
    "Stable release" line, the "First appeared ... 1991" line could never be
    retained. Live C6 proof: the proactive Wikipedia read genuinely retrieves 1991
    (present at results[N].content), yet the ranked extract handed to the model kept
    only the version line, so the answer could not state both facts.

    A line already claimed by an earlier type is skipped, so a combined line like
    "Stable release 3.13.5 / 11 June 2025" (which matches version AND date) does not
    absorb the date slot and starve the real first-appeared line.
    """
    if not lines:
        return []
    kept: List[Tuple[int, str]] = []
    claimed: set = set()
    # A goal asking for the EARLIEST entry needs the other end of the document
    # too. This walks ascending and takes the first match per type -- right for
    # most pages ("the head is the likeliest answer location") and exactly
    # backwards for a reverse-chronological one. MEASURED on a changelog fetched
    # in full: the first version- and date-shaped lines were the NEWEST release,
    # and the first-ever release sat at the end of the file.
    #
    # WIDENS, never flips. Preferring the tail outright breaks a
    # forward-chronological source (a timeline written oldest-first, a numbered
    # list whose item 1 already is earliest) and can land on a trailing footer
    # line instead of content. Both ends are retained and the composer chooses.
    wants_oldest = goal_wants_the_oldest(goal)
    for vt in goal_value_types(goal):
        pat = VALUE_PATTERNS[vt]
        for i, ln in enumerate(lines):
            if i in claimed:
                continue
            if pat.search(ln):
                kept.append((i, ln))
                claimed.add(i)
                break
        if not wants_oldest:
            continue
        for i in range(len(lines) - 1, -1, -1):
            if i in claimed:
                continue
            if pat.search(lines[i]):
                kept.append((i, lines[i]))
                claimed.add(i)
                break
    return sorted(kept, key=lambda row: row[0])
