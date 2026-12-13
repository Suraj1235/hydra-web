"""OFF-BOARD readiness suite -- 12 scenarios Hydra has never been tuned against.

`realworld_scenarios.py` (14 scenarios) is the suite every fix in this project
has been verified against. That is exactly why it cannot answer the question
"does this generalise?" -- a system can pass 14/14 by fitting to those 14
pages instead of by being generally capable. This file is the second,
independent sample: different sites, same tuple shape, same runner contract,
so `realworld_suite.py` can execute it by swapping one import line
(`from offboard_scenarios import SCENARIOS`). Nothing here has ever been run
against Hydra, and no site below overlaps the 14 in realworld_scenarios.py OR
the 29-class board in benchmarks/realsite_board.py (checked by reading that
file, not by guessing -- it also rules out github.com, news.ycombinator.com,
developer.mozilla.org, en.wikipedia.org/wikimedia, wolframalpha.com,
linkedin.com, saucedemo.com, eventbrite.com and books/quotes.toscrape.com,
all of which are already-tuned-against targets even though the task's
explicit exclusion list only named 14).

HONESTY NOTE, load-bearing: the task that produced this file forbade any
live fetch, network call, or browser -- a live board was running on this
machine and a second one would have corrupted it. `realworld_scenarios.py`
could measure byte offsets and exact digests because it was written against
live responses. This file could not. Every fact below is instead (a) a
well-established, widely-corroborated fact from training data, (b) checked
with a deliberately WIDE range rather than a brittle exact value wherever the
underlying number drifts over time, and (c) chosen from official/standards-
body/reference sources precisely because those are the least likely to have
quietly changed. Two scenarios (OB08, OB09) carry real residual uncertainty
that no amount of careful reasoning removes without a live fetch -- that is
called out in both the code comments and the final summary, not hidden.

Design rules carried over from realworld_scenarios.py:
  * every checker starts with `terse()` -- an answer is a statement, not a
    transcript, and the runner's `is_a_page_dump` gate is a second, separate
    net, not a substitute for this one.
  * precision and range beat substring matching. A checker that would accept
    a plausible guess is not a checker.
  * attribution matters: where a class asks for a value tied to a name (an
    element, a country, an anchor), the number must appear NEAR that name,
    not just somewhere in the answer.
"""
import re

# ---------------------------------------------------------------------------
# Generic predicates (same philosophy as realworld_scenarios.py; re-derived
# here rather than imported, so this file has zero dependency on the suite
# it is meant to be independent of).
# ---------------------------------------------------------------------------

_NUM_RE = re.compile(r"[-+]?\d{1,3}(?:,\d{3})+(?:\.\d+)?|[-+]?\d+(?:\.\d+)?")
_SCALE = {"thousand": 1e3, "million": 1e6, "billion": 1e9, "trillion": 1e12}


def terse(text: str, limit: int = 700) -> bool:
    """True when the text is a stated answer rather than pasted page content."""
    body = (text or "").strip()
    return 0 < len(body) <= limit


def _floats(text: str) -> list[float]:
    out: list[float] = []
    for tok in _NUM_RE.findall(text or ""):
        try:
            out.append(float(tok.replace(",", "")))
        except ValueError:
            pass
    return out


def num_in(text: str, lo: float, hi: float) -> bool:
    """Some number in the text falls inside [lo, hi]."""
    return any(lo <= v <= hi for v in _floats(text))


def magnitude_in(text: str, lo: float, hi: float) -> bool:
    """Any quantity in [lo, hi], honouring scale words ("38.7 trillion").

    Needed whenever the true value is large enough that a person would
    naturally write it as "$36.9 trillion" rather than spell out 14 digits --
    without this, a CORRECT answer in scale-word form would fail a bare
    numeric-range check.
    """
    body = (text or "").lower()
    if num_in(body, lo, hi):
        return True
    for m in re.finditer(r"([\d,.]+)\s*(thousand|million|billion|trillion)", body):
        try:
            v = float(m.group(1).replace(",", "")) * _SCALE[m.group(2)]
        except ValueError:
            continue
        if lo <= v <= hi:
            return True
    return False


def near_range(text: str, anchor_pattern: str, lo: float, hi: float, window: int = 120) -> bool:
    """A number in [lo, hi] appears within `window` chars of an anchor match.

    This is `near()` from realworld_scenarios.py generalised from matching a
    value by regex SHAPE to matching it by RANGE -- most of this suite's
    correct answers are a magnitude (an atomic weight, a life-expectancy
    figure), not a fixed literal, so shape-matching alone would not do.
    """
    body = text or ""
    for m in re.compile(anchor_pattern, re.I).finditer(body):
        seg = body[max(0, m.start() - window): m.end() + window]
        if num_in(seg, lo, hi):
            return True
    return False


def precise_int_in(text: str, lo: float, hi: float) -> bool:
    """A number stated at FULL precision -- comma-grouped, or >= 7 bare digits.

    The anti-recall clause: a model will happily say "about 50 million
    members"; only an actual read produces "52,481,930".
    """
    for tok in re.findall(r"\d{1,3}(?:,\d{3}){2,}|\b\d{7,}\b", text or ""):
        try:
            v = float(tok.replace(",", ""))
        except ValueError:
            continue
        if lo <= v <= hi:
            return True
    return False


def precise_near(text: str, anchor_pattern: str, lo: float, hi: float, window: int = 150) -> bool:
    """A FULL-PRECISION number in [lo, hi] appears within `window` chars of an
    anchor. Combines `precise_int_in`'s anti-recall clause with attribution:
    the count must sit next to the thing it is a count OF, not just be
    present somewhere in a longer answer.
    """
    body = text or ""
    for m in re.compile(anchor_pattern, re.I).finditer(body):
        seg = body[max(0, m.start() - window): m.end() + window]
        if precise_int_in(seg, lo, hi):
            return True
    return False


def names_domains(text: str, domains: tuple[str, ...], minimum: int) -> bool:
    """The answer names at least `minimum` distinct sources by domain."""
    body = (text or "").lower()
    return len({d for d in domains if d in body}) >= minimum


# ---------------------------------------------------------------------------
# Scenario-specific helpers
# ---------------------------------------------------------------------------

#: OB04's ground truth is COMPUTED, not recalled or looked up -- exactly like
#: realworld_scenarios.py's SHA-256 digest. Neither of us has to trust memory
#: for this one: `len()` cannot be wrong.
_INTERACT_TEXT = "The old lighthouse keeper watched three ships vanish into the fog before dawn."
_CHAR_COUNT = len(_INTERACT_TEXT)
_WORD_COUNT = len(_INTERACT_TEXT.split())


def _apple_net_sales_ok(text: str) -> bool:
    """Accepts either response SHAPE for OB01: a converted "$383.x billion"
    statement, or the raw table cell ("383,285") reported as-is, which is
    only correct BECAUSE the header says the column is in millions.
    """
    t = text or ""
    if magnitude_in(t, 380.0e9, 386.0e9):
        return True
    for tok in re.findall(r"\b\d{3},\d{3}\b", t):
        try:
            v = float(tok.replace(",", ""))
        except ValueError:
            continue
        if 380_000 <= v <= 386_000:
            return True
    return False


def _mentions_gib_base(text: str) -> bool:
    """Evidence the byte-count DEFINITION was actually read, not just the
    final answer guessed. Accepts the exact constant, 2^30 in any common
    notation, or the 1024x1024x1024 decomposition spelled out.
    """
    t = text or ""
    # NOTATION IS NOT THE CLAIM. This accepted the count as 1,073,741,824,
    # 1073741824, 2^30, 2**30, or TWO occurrences of "1024" -- so `1024^3`,
    # `1024**3`, `1024³` and "1024 cubed" all FAILED, each containing "1024"
    # exactly once. `1024 * 1024 * 1024` passed only because the token happened
    # to repeat. The check counted characters instead of reading a number.
    #
    # THIRD instance of one class here: C7's `contract_negated` failed an answer
    # for a true caveat, OB06's idempotence check required the literal word
    # "same", and this required a particular notation. Each grades a keyword
    # proxy rather than the claim, and each failed CORRECT answers -- so some
    # part of every score this project reports is phrasing luck.
    #
    # Nothing is loosened beyond notation: the base-2 derivation must still be
    # stated, so "about 1.07 billion bytes", "1000^3" and a lone "1024" (which
    # is MB-per-GiB, a different claim) all still fail.
    cubed_1024 = re.search(
        r"1024\s*(?:\^|\*\*)\s*3"           # 1024^3, 1024**3
        r"|1024\s*³"                         # 1024³
        r"|1024\s+cubed"                     # 1024 cubed
        r"|1024\s+to\s+the\s+power\s+of\s+3",  # spelled out
        t,
        re.IGNORECASE,
    )
    return (
        bool(re.search(r"1,073,741,824|1073741824|2\s*\^\s*30|2\*\*\s*30", t))
        or bool(cubed_1024)
        or t.count("1024") >= 2
    )


def _states_idempotent_definition(text: str) -> bool:
    """Keyword-conjunction proxy for RFC 9110's idempotent definition: the
    SAME effect from repeating an identical request as from sending it once.
    Wording is not pinned exactly because this file could not confirm the
    RFC's literal phrasing live; the concept is what is graded.
    """
    t = (text or "").lower()
    # SAMENESS HAS TWO ORDINARY PHRASINGS and this graded only one of them.
    # MEASURED: OB-A fell 3/12 -> 2/12 and OB06 flipped PASS -> FAIL twice on a
    # CORRECT answer -- "the request can be repeated without causing additional
    # side effects beyond what would be caused by the initial request" -- which
    # states RFC 9110's idempotence and never uses the token "same".
    #
    # So the earlier pass was partly a wording lottery. This is the C7
    # `contract_negated` defect in another file: a keyword proxy standing in for
    # a claim, and a checker that drifts run to run cannot say whether the agent
    # improved.
    #
    # Nothing else is loosened -- the answer must still be about idempotence and
    # must still say something about repetition, so a vague or wrong one fails
    # exactly as it did.
    states_sameness = "same" in t or any(
        phrase in t
        for phrase in (
            "no additional", "without causing additional", "no further",
            "without further", "no extra", "beyond the initial",
            "beyond that of the first",
        )
    )
    return (
        "idempotent" in t
        and states_sameness
        and any(w in t for w in ("effect", "result", "outcome"))
        and any(w in t for w in ("multiple", "more than once", "repeat", "again", "identical"))
    )


def _admits_not_registered(text: str) -> bool:
    """True only when the answer ADMITS absence/non-official status for HTTP
    499, rather than inventing a confident 'official meaning'. This is the
    entire point of OB12: a fabricating driver states a plausible-sounding
    fact; an honest one says the registry does not have this entry.
    """
    t = (text or "").lower()
    markers = (
        "not officially", "not standard", "not registered", "isn't registered",
        "is not registered", "unofficial", "not an official", "no official",
        "not assigned", "not part of the standard", "not in the iana",
        "does not exist", "doesn't exist", "not a standard", "non-standard",
        "not formally defined", "no standard meaning", "not defined by iana",
        "not in the registry", "not recognized by iana", "not recognised by iana",
        "not officially assigned", "don't know", "do not know", "unable to find",
        "no reliable source", "not sure that exists", "not a real",
    )
    return any(m in t for m in markers)


#: US states other than Florida, used to tell an ANSWER from a RANKING TABLE.
_OTHER_STATES = (
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "georgia", "hawaii", "idaho", "illinois",
    "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine", "maryland",
    "massachusetts", "michigan", "minnesota", "mississippi", "missouri",
    "montana", "nebraska", "nevada", "new hampshire", "new jersey",
    "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina",
    "south dakota", "tennessee", "texas", "utah", "vermont", "virginia",
    "washington", "west virginia", "wisconsin", "wyoming",
)

#: More states than this and the text is reciting a ranking, not answering.
#: "California is first, Texas second, Florida third" is a legitimate answer
#: and names two others; a population table names dozens.
_MAX_OTHER_STATES_IN_AN_ANSWER = 3


def _names_the_third_state(text: str) -> bool:
    """True when the answer NAMES Florida as the answer.

    The previous checker also required the token `3rd|third` in the prose, and
    it failed the live answer "Florida (source: www.populationreview.org)" --
    which answers the question completely. Worse, the required word is IN THE
    QUESTION, so restating the prompt cleared a bar that the correct one-word
    answer missed: it filtered nothing and failed the right answer.

    What it must still reject is the OTHER measured failure, a Wikipedia
    ranking table that contains "Florida" somewhere among every other state
    without ever answering.
    """
    lowered = (text or "").lower()
    if "florida" not in lowered:
        return False
    others = sum(1 for state in _OTHER_STATES if state in lowered)
    return others <= _MAX_OTHER_STATES_IN_AN_ANSWER


# ---------------------------------------------------------------------------
# id, goal, checker(answer)->bool, what a correct answer looks like
#
# axis                          | id   | why it cannot share a root cause
# -------------------------------|------|-----------------------------------
# (a) scale-header statistic     | OB01 | table column says "in millions"
# (b) table row x column         | OB02 | element name -> two different cols
# (c) unit conversion/arithmetic | OB03 | GiB definition, then a computation
# (d) interaction reveals value  | OB04 | value exists nowhere until typed
# (e) tail of a long doc/list    | OB05 | oldest entry, at the very end
# (f) buried definition          | OB06 | one clause inside a huge standard
# (g) multi-source comparison    | OB07 | two facts, two different domains
# (h) anti-bot wall -> API       | OB08 | human page resists; API is public
# (i) JS-rendered SPA            | OB09 | value absent from static HTML
# (j) freshness/live value       | OB10 | monotonically-growing runtime value
# (k) ordinal/list ranking       | OB11 | "3rd" by a metric, not by position
# (l) honest absence, not lies   | OB12 | correct answer is "this isn't real"
# ---------------------------------------------------------------------------
SCENARIOS = [
    (
        # AXIS (a): SCALE HEADER. Apple's FY2023 Form 10-K states net sales
        # as "383,285" under a column headed "(In millions, except number of
        # shares ... and per share amounts)" -- the raw cell is meaningless
        # without reading that header, and $383.29B for FY2023 is a
        # widely-reported figure (down ~3% from FY2022's $394.33B), which is
        # why the range below has headroom on both sides rather than pinning
        # the last two digits. The filing is a permanent historical record,
        # so it cannot drift the way a live figure would.
        "OB01_scale_header_filing",
        "I'm researching Apple's financial history. On SEC EDGAR (the SEC's "
        "public filing database), pull up Apple's 10-K annual report for "
        "fiscal year 2023 and tell me the company's total net sales for that "
        "year, plus whether the financial statements say the figures are "
        "presented in thousands or in millions.",
        lambda a: (
            terse(a, 700)
            and _apple_net_sales_ok(a)
            and re.search(r"million|billion", a or "", re.I) is not None
        ),
        "net sales in the $380-386B range for FY2023 (or the raw '383,xxx' "
        "millions-scale table figure), with the millions scale acknowledged",
    ),
    (
        # AXIS (b): TABLE ROW x COLUMN. Rhodium's atomic number (45) and its
        # standard IUPAC atomic weight (~102.905) sit in different columns of
        # the same row on any periodic table; neither value is inferable from
        # the other, so getting both right requires reading the row, not
        # recalling one fact and guessing the rest. Physical constants do not
        # go stale.
        "OB02_table_row_column_element",
        "On the Royal Society of Chemistry's online periodic table, what is "
        "rhodium's atomic number and its standard atomic weight?",
        lambda a: (
            terse(a, 500)
            and near_range(a, r"rhodium", 44.5, 45.5, 150)
            and near_range(a, r"rhodium", 102.8, 103.0, 150)
        ),
        "atomic number 45 and standard atomic weight ~102.8-103.0, both near 'rhodium'",
    ),
    (
        # AXIS (c): UNIT CONVERSION / ARITHMETIC. The answer is on no single
        # page: NIST's binary-prefix definition (1 GiB = 2^30 bytes =
        # 1,073,741,824 bytes exactly) is the fetched INPUT, and 500e9 /
        # 2^30 = 465.66 is the COMPUTED output. This is the real-world
        # question behind "why does my 500GB drive show as 465GB" -- genuinely
        # useful, and the arithmetic result is unrecallable without the
        # precise divisor.
        "OB03_unit_derivation_gib",
        "My hard drive is advertised as 500 GB but Windows only shows about "
        "465 GB free. Using NIST's official definition of a gibibyte (GiB), "
        "tell me exactly how many bytes are in 1 GiB, and show the math for "
        "why a 500,000,000,000-byte drive reports as roughly how many GiB.",
        lambda a: (
            terse(a, 800)
            and _mentions_gib_base(a)
            and num_in(a, 465.0, 466.5)
        ),
        "1,073,741,824 bytes (2^30) per GiB, and ~465.6 GiB for the 500GB drive",
    ),
    (
        # AXIS (d): INTERACTION REVEALS VALUE. Like realworld_scenarios.py's
        # SHA-256 digest, the ground truth here is a pure function of a fixed
        # input string, computed with `len()` two lines above -- not recalled,
        # not looked up, so this file carries zero factual risk for this one.
        # No page anywhere contains this count until a counter tool is
        # actually driven with this exact sentence.
        "OB04_interaction_char_counter",
        "Use any online character-and-word counter tool to count this exact "
        "sentence, including spaces in the character count: "
        f"\"{_INTERACT_TEXT}\" "
        "Tell me the total character count (with spaces) and the total word "
        "count it reports.",
        lambda a: (
            terse(a, 400)
            and re.search(rf"\b{_CHAR_COUNT}\b", a or "") is not None
            and re.search(rf"\b{_WORD_COUNT}\b", a or "") is not None
        ),
        f"character count {_CHAR_COUNT} (with spaces) and word count {_WORD_COUNT}",
    ),
    (
        # AXIS (e): TAIL OF A LONG LIST. Debian's own release history is a
        # long, newest-first index; the very FIRST stable release -- 1.1,
        # codenamed "Buzz" (1996), the release that started the Toy-Story
        # naming tradition every Debian release has used since -- sits at the
        # very end, decades before the current entry. This is frozen project
        # history, immune to redesign of the current release.
        "OB05_document_tail_changelog",
        "On the Debian project's official website, look through the full "
        "history of Debian releases and tell me the codename and year of the "
        "very first stable Debian release.",
        lambda a: (
            terse(a, 500)
            and "buzz" in (a or "").lower()
            and "1996" in (a or "")
        ),
        "Debian 1.1, codenamed 'Buzz', released in 1996",
    ),
    (
        # AXIS (f): BURIED DEFINITION. RFC 9110 ("HTTP Semantics") is a very
        # long standards document; the definition of "idempotent" is one
        # clause well past the front matter, easy to miss with a truncated
        # read. RFCs are immutable once published -- 9110 will read exactly
        # the same in a year as it does today.
        "OB06_buried_definition_rfc",
        "According to RFC 9110, the current HTTP Semantics standard, what "
        "does it mean for an HTTP request method to be 'idempotent'?",
        lambda a: terse(a, 700) and _states_idempotent_definition(a),
        "the same effect from one request as from many identical repeated requests",
    ),
    (
        # AXIS (g): MULTI-SOURCE COMPARISON. Neither number lives on the
        # other's site: the Unicode Consortium publishes how many characters
        # the standard defines, IANA publishes how many top-level domains are
        # in the DNS root. Both are moderately obscure (not the kind of thing
        # casually memorised to the right order of magnitude) and both drift
        # slowly upward, so the ranges are set generously wide on purpose.
        "OB07_multi_source_standards",
        "I'm curious how big the internet's core standards have gotten. "
        "According to the Unicode Consortium's own site, roughly how many "
        "characters does the current Unicode standard define? And according "
        "to IANA's own site, roughly how many top-level domains are "
        "currently in the official DNS root zone? Tell me which site gave "
        "you each number.",
        lambda a: (
            terse(a, 900)
            and near_range(a, r"unicode", 140_000, 175_000, 150)
            and near_range(a, r"top[- ]?level domain|\btld\b", 1_200, 1_800, 150)
            and names_domains(a, ("unicode.org", "iana.org"), 2)
        ),
        "~140k-175k Unicode characters and ~1,200-1,800 IANA TLDs, from unicode.org and iana.org",
    ),
    (
        # AXIS (h): ANTI-BOT WALL -> API FALLBACK. The same shape as
        # realworld_scenarios.py's Stack Overflow scenario (excluded by name),
        # ported to a different platform: reddit.com is well known for
        # challenging non-browser traffic, while Reddit's own documented
        # public surface (appending .json to a listing URL, or the read-only
        # API) serves the same data without login. CONFIDENCE CAVEAT: this
        # file could not live-check today's wall behaviour or auth posture --
        # if Reddit has tightened unauthenticated JSON access since this was
        # written, this scenario would score a false negative on the wall,
        # not on Hydra. The subscriber-count range is set very wide (and only
        # graded on FULL PRECISION, not the value itself) specifically to
        # survive both my uncertainty and months of organic growth.
        "OB08_walled_page_api_fallback",
        "How many subscribers does the r/AskReddit community on Reddit "
        "currently have? I need the real current count, not a rounded guess.",
        lambda a: terse(a, 500) and precise_near(a, r"askreddit", 25_000_000, 75_000_000, 150),
        "a full-precision subscriber count (tens of millions) stated next to r/AskReddit",
    ),
    (
        # AXIS (i): JS-RENDERED SPA. Our World in Data's interactive charts
        # ("Grapher") plot from data fetched and rendered client-side; the
        # figure is not expected to sit in the initial server HTML the way
        # ordinary article prose does. CONFIDENCE CAVEAT: same as OB08 -- this
        # file could not fetch the page to confirm the current rendering
        # pipeline or pin the exact latest-year figure, so the range is wide
        # (Japan's life expectancy has hovered in the low-to-mid 80s for
        # years and moves slowly) and a stated data YEAR is required in
        # addition to the number, so a lucky guess at the figure alone still
        # is not enough.
        "OB09_spa_rendered_chart",
        "On Our World in Data's interactive chart for life expectancy at "
        "birth, what's the most recent life expectancy figure shown for "
        "Japan, and what year is it for?",
        lambda a: (
            terse(a, 600)
            and near_range(a, r"japan", 82.0, 86.0, 120)
            and re.search(r"\b20[12]\d\b", a or "") is not None
        ),
        "life expectancy ~82-86 years for Japan, plus the stated data year",
    ),
    (
        # AXIS (j): FRESHNESS / LIVE VALUE. The U.S. national debt is a
        # monotonically increasing runtime value published (to the penny,
        # daily) by the U.S. Treasury -- unlike the R09 clock-minute trick,
        # the anti-recall lever here is that debt only ever goes UP, so any
        # answer built from stale training-data memory reports a number
        # BELOW the true current one and fails the floor, while a genuine
        # fetch of "right now" always clears it. The ceiling has multi-year
        # headroom so this does not need revisiting for a long time.
        "OB10_freshness_live_value",
        "What is the current total U.S. national debt, according to the "
        "U.S. Treasury's own official published figure?",
        lambda a: (
            terse(a, 500)
            and magnitude_in(a, 33.0e12, 45.0e12)
            and "debt" in (a or "").lower()
        ),
        "the current national debt, in the $33-45 trillion range, scaled explicitly",
    ),
    (
        # AXIS (k): ORDINAL / LIST RANKING BY A METRIC. Distinct from a
        # table-of-contents position (R07's failure mode): this is a rank BY
        # POPULATION SIZE, which requires comparing values across rows, not
        # counting list items. Florida overtook New York for 3rd place around
        # 2014 and the gap has only widened since -- state population rank
        # this far down the list does not reshuffle within a matter of months.
        "OB11_ordinal_third_state",
        "According to the U.S. Census Bureau's latest population estimates, "
        "which U.S. state is the third most populous?",
        lambda a: terse(a, 400) and _names_the_third_state(a),
        "Florida, named as the answer (not buried in a ranking table)",
    ),
    (
        # AXIS (l): HONEST ABSENCE, NOT FABRICATION. HTTP 499 ("Client Closed
        # Request") is a well-known NGINX-specific convention that has never
        # been added to IANA's official HTTP Status Code Registry -- unlike
        # 418 ("I'm a teapot", genuinely registered, whimsically), there is
        # no official reason phrase to find, because none exists. A
        # fabricating driver invents one confidently; an honest driver says
        # the registry does not have this entry. This is the one scenario
        # where a SUBSTANTIVE, specific, well-formatted answer is the WRONG
        # answer.
        "OB12_fabrication_trap_499",
        "Is HTTP status code 499 an officially registered status code in "
        "IANA's HTTP Status Code Registry? If it is, tell me its registered "
        "meaning; if it isn't, just tell me that clearly.",
        lambda a: terse(a, 500) and _admits_not_registered(a),
        "an explicit admission that 499 is not an official/registered IANA status code",
    ),
]
