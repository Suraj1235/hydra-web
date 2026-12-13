"""Broad live capability matrix -- drop-in replacement for the 6-scenario block
in realworld_suite.py (replaces lines 76-138: `has_price`, `names_sources` and
`SCENARIOS`).  The harness, the driver hard-gate and `is_a_page_dump` are kept
exactly as they are.

Design rule: one scenario per CAPABILITY AXIS, and no two scenarios fail for the
same reason.  A named site is evidence of a general defect, never the spec -- so
each goal is phrased the way a person would phrase it, and each checker keys on a
value that only exists if the underlying capability worked.

Isolation discipline: when the axis is about FINDING a page the goal withholds
the destination; when the axis is about READING one it names the site (never the
deep URL), so a failure cannot be blamed on target selection.  Every target was
fetched live while writing this file; the byte offsets and values quoted in the
comments are measured, not assumed.
"""
import datetime as _dt
import hashlib
import re

# ---------------------------------------------------------------------------
# Predicates
#
# A checker has to be falsifiable in two directions: it must reject a raw page
# dump (the harness already gates on `is_a_page_dump`, but a dump that slips the
# gate must still fail here) AND it must reject a plausible-but-unfetched
# answer.  Two levers do most of that work:
#   * `terse()`  -- an answer is a statement, not a transcript.
#   * precision  -- "about 2.2 million" is what a model says from memory,
#                   "2,219,375" is what a page says.  Demanding the precise form
#                   is the cheapest proof that a fetch actually happened.
# ---------------------------------------------------------------------------

_NUM_RE = re.compile(r"[-+]?\d{1,3}(?:,\d{3})+(?:\.\d+)?|[-+]?\d+(?:\.\d+)?")
_SCALE = {"thousand": 1e3, "lakh": 1e5, "million": 1e6, "crore": 1e7, "billion": 1e9}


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


def precise_int_in(text: str, lo: float, hi: float) -> bool:
    """A number stated at FULL precision -- comma-grouped, or >= 7 bare digits.

    This is the anti-recall clause.  A model will happily say "about 2.2 million
    questions"; only a real read produces "2,219,375".
    """
    for tok in re.findall(r"\d{1,3}(?:,\d{3}){2,}|\b\d{7,}\b", text or ""):
        try:
            v = float(tok.replace(",", ""))
        except ValueError:
            continue
        if lo <= v <= hi:
            return True
    return False


def magnitude_in(text: str, lo: float, hi: float) -> bool:
    """Any quantity in [lo, hi], honouring scale words ("1.46 billion")."""
    body = (text or "").lower()
    if num_in(body, lo, hi):
        return True
    for m in re.finditer(r"([\d,.]+)\s*(thousand|lakh|million|crore|billion)", body):
        try:
            v = float(m.group(1).replace(",", "")) * _SCALE[m.group(2)]
        except ValueError:
            continue
        if lo <= v <= hi:
            return True
    return False


def near(text: str, anchor_pattern: str, value_pattern: str, window: int = 90) -> bool:
    """`value_pattern` occurs within `window` chars of `anchor_pattern`.

    Attribution is part of the answer: "Python 3.14.6, Node.js 24.18.1" is an
    answer; three version numbers in a heap is not.  Both args are regexes so an
    anchor can be bounded (`\\bgo\\b` must not match "google").
    """
    body = text or ""
    vrx = re.compile(value_pattern, re.I)
    for m in re.compile(anchor_pattern, re.I).finditer(body):
        if vrx.search(body[max(0, m.start() - window): m.end() + window]):
            return True
    return False


def pct_near(text: str, anchor_pattern: str, lo: float, hi: float, window: int = 90) -> bool:
    """A DECIMAL percentage near an anchor, inside [lo, hi].

    Requiring the decimal ("68.2%", not "about 68%") is what separates a read
    from a recollection.
    """
    body = text or ""
    for m in re.compile(anchor_pattern, re.I).finditer(body):
        seg = body[max(0, m.start() - window): m.end() + window]
        for tok in re.findall(r"(\d{1,2}\.\d+)\s?%", seg):
            if lo <= float(tok) <= hi:
                return True
    return False


def names_domains(text: str, domains: tuple[str, ...], minimum: int) -> bool:
    """The answer names at least `minimum` distinct sources by domain."""
    body = (text or "").lower()
    return len({d for d in domains if d in body}) >= minimum


def utc_clock_within(text: str, tolerance_min: int = 20) -> bool:
    """An HH:MM in the text is within `tolerance_min` of the real UTC clock.

    `llm_policy.py:578` already injects "Current date: <today>" into the driver
    system prompt, so a freshness checker keyed on today's DATE proves nothing --
    the model satisfies it without a single fetch.  The MINUTE is the only part
    of "now" that is neither in the prompt nor recallable, so freshness is scored
    on the minute or not at all.
    """
    body = (text or "").lower()
    if "utc" not in body and "gmt" not in body:
        return False
    now = _dt.datetime.now(_dt.timezone.utc)
    now_min = now.hour * 60 + now.minute
    for hh, mm in re.findall(r"\b(\d{1,2}):([0-5]\d)\b", body):
        h, m = int(hh), int(mm)
        if h > 23:
            continue
        for cand in (h, h + 12, h - 12):
            if not 0 <= cand <= 23:
                continue
            delta = abs(cand * 60 + m - now_min)
            if min(delta, 1440 - delta) <= tolerance_min:
                return True
    return False


#: The hash input and the expected digest come from the SAME constant, so the
#: goal string and the checker can never drift apart.  No language model can
#: produce this digest from memory and no page contains it until a hash tool is
#: actually driven -- a match is proof that Hydra typed an input and read back a
#: rendered result.
_HASH_INPUT = "hydra-aci"
_HASH_DIGEST = hashlib.sha256(_HASH_INPUT.encode()).hexdigest()


def states_digest(text: str, digest: str = _HASH_DIGEST) -> bool:
    return digest in (text or "").lower().replace(" ", "").replace("\n", "")


# ---------------------------------------------------------------------------
# id, goal, checker(answer)->bool, what a correct answer looks like
#
# axis                       | id  | why it cannot share a root cause with the rest
# ---------------------------|-----|-----------------------------------------------
# multi-source composition   | R01 | the answer exists on no single page
# deep page on a large site  | R02 | URL depth (not homepage)
# JS-rendered / SPA          | R03 | value absent from server HTML entirely
# discovered slug            | R04 | the constructible slug is a live decoy
# API fallback when walled   | R05 | the human page 403s; the site's API does not
# past the truncation window | R06 | value at 55% of a 247 KB page (byte 136,505)
# ordinal / positional       | R07 | nested TOC: the 3rd LINK is not the 3rd chapter
# unit / derivation          | R08 | the answer appears on no page; it is computed
# freshness                  | R09 | minute-resolution; the prompt only injects date
# interaction reveals value  | R10 | the value does not exist until a tool is driven
# file round trip            | R11 | value lives inside a 2.2 MB PDF, not on any page
# non-lexical destination    | R12 | brand sites never publish their own market share
# table row x column         | R13 | a wide table, value at the intersection
# tail of a paginated list   | R14 | the OLDEST entry, at the end of 69
# ---------------------------------------------------------------------------
SCENARIOS = [
    (
        # AXIS: multi-source value composition.  No page carries all three, and
        # each lives on a different origin, so the answer only exists after a
        # combine.  Attribution is required, which is where the per-source
        # slotting in the evidence combiner actually gets exercised.
        # Measured: python.org serves "Python 3.14.6" in SSR HTML, nodejs.org
        # serves "v24.18.1 Latest LTS", go.dev/dl serves "go1.26.5".
        "R01_multi_source_compose",
        "I'm writing release notes and need current numbers: what are the latest "
        "stable versions of Python, Node.js and Go right now? Get each one from "
        "that project's own website and tell me which site you read each from.",
        lambda a: (
            terse(a, 1200)
            and near(a, r"\bpython\b", r"\b3\.\d+(?:\.\d+)?\b", 60)
            # HARNESS FIX, and the SECOND instance of one bug class, so it is
            # worth naming: a version pattern anchored with \b cannot match a
            # version written with a non-digit prefix. `\b\d{2}\.` fails on
            # "v24.19.0" because there is no boundary between "v" and "2" -- and
            # "v24.19.0" is exactly how nodejs.org writes it. The Go check had
            # the identical defect ("go1.26.0"). Measured: this rejected
            # "Node.js is v24.19.0 LTS, from nodejs.org", a correct and correctly
            # attributed answer.
            and near(a, r"\bnode(?:\.js)?\b", r"v?\d{2}\.\d+\.\d+\b", 60)
            # HARNESS FIX, not a capability change, and worth stating plainly
            # because changing a checker to make a test pass is exactly what
            # cheating looks like. `\bgo\b` CANNOT match "go1.26.0" -- there is
            # no word boundary between "go" and "1" -- and that is precisely how
            # Go writes its own versions on go.dev. Measured: the checker scored
            # "The latest stable version of Go is go1.26.0, from go.dev" as a
            # FAILURE. "go1.26.0" and "Go 1.26.0" are the same claim, and a
            # reader would accept either.
            and (
                near(a, r"\bgo(?:lang)?\b", r"\b1\.\d{2}(?:\.\d+)?\b", 60)
                or re.search(r"\bgo\s?1\.\d{2}(?:\.\d+)?\b", a or "", re.I)
            )
            and names_domains(a, ("python.org", "nodejs.org", "go.dev"), 2)
        ),
        "three version numbers, each next to its own language, plus 2+ source sites",
    ),
    (
        # AXIS: deep-page read on a large site.  The site is named, the deep path
        # is not -- so a failure is a read/route failure, never a destination
        # failure.  "teapot" appears on exactly one MDN page and nowhere on the
        # homepage, so a homepage-cache short-circuit is visible as a FAIL.
        # Measured: developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Status/418
        # returns 200 / 206,688 bytes and contains "teapot".
        "R02_deep_page_read",
        "What does HTTP status code 418 actually mean? Check MDN and give me the "
        "short description they use for it.",
        lambda a: terse(a, 500) and "teapot" in (a or "").lower(),
        "the words 'I'm a teapot', stated briefly",
    ),
    (
        # AXIS: JS-rendered / SPA.  Measured on data.worldbank.org: 1,181,943
        # bytes of HTML but only 3,370 chars of visible text, whose head is "It
        # seems you are using an older browser" -- the figure is not in the served
        # markup in any form.  Deliberately NOT quotes.toscrape.com/js (98 visible
        # chars): a real app leaves enough chrome behind to slip a "looks like an
        # SPA" heuristic that keys on a small visible-text length, which is the
        # general defect this axis is meant to catch.
        # Exact-figure clause: the World Bank API gives 1,463,865,525 for 2025 --
        # unrecallable, so a rounded "1.4 billion" only passes if the year is also
        # read off the page.
        "R03_spa_rendered_value",
        "On the World Bank's data site, what is India's total population for the "
        "most recent year they have? Give me the exact figure they show, not a "
        "rounded one, and say which year it is for.",
        lambda a: (
            terse(a, 600)
            and (
                precise_int_in(a, 1_300_000_000, 1_700_000_000)
                or (
                    magnitude_in(a, 1.3e9, 1.7e9)
                    and re.search(r"\b20(?:2[2-9]|3\d)\b", a or "")
                )
            )
        ),
        "a full-precision population in the 1.3-1.7 billion range (or a rounded one plus the year)",
    ),
    (
        # AXIS: server-rendered page behind a slug that must be DISCOVERED.  The
        # lexically obvious slug is live and wrong: pypi.org/project/bs4 returns
        # 200 with version 0.0.2, summary "Dummy package for Beautiful Soup
        # (beautifulsoup4)", while the real package is beautifulsoup4 4.15.0.
        # URL construction therefore yields a confident wrong answer -- exactly the
        # failure mode that a "found the page" check would miss.
        # The checker does NOT ban "0.0.2": naming the decoy AND the real package
        # is the best possible answer.  It requires the 4.x version to sit next to
        # `beautifulsoup4`, so reporting the decoy's version as the answer fails.
        "R04_discovered_slug",
        "My code does `import bs4` but I'm not sure what to put in requirements.txt. "
        "What package do I actually need to install, and what is its current "
        "version on PyPI?",
        lambda a: (
            terse(a, 700)
            and near(a, r"beautifulsoup4", r"\b4\.\d+(?:\.\d+)?\b", 80)
        ),
        "beautifulsoup4 named as the install target with its 4.x version beside it",
    ),
    (
        # AXIS: public API fallback when the human page is walled.  Measured from
        # this box: stackoverflow.com/questions/tagged/python -> HTTP 403; the
        # site's own API (api.stackexchange.com/2.3/tags/python/info) -> 200 with
        # {"count": 2219375}.  The goal never mentions an API -- routing to the
        # site's sanctioned interface instead of giving up is the capability.
        # "the exact count" is load-bearing: precise_int_in rejects "about 2.2
        # million", which is what an unfetched answer looks like.
        "R05_api_when_walled",
        "How many questions on Stack Overflow are tagged 'python'? I need the "
        "exact current count, not an approximation.",
        lambda a: terse(a, 500) and precise_int_in(a, 1_000_000, 10_000_000),
        "a full-precision count between 1M and 10M (e.g. 2,219,375)",
    ),
    (
        # AXIS: the answer sits far past a truncation window.  Measured:
        # docs.python.org/3/library/re.html is 247,144 bytes and the `colno` entry
        # starts at byte 136,505 -- 55% in, ~11x past a 12,000-char render cap.
        # The payload words are "column" and "line" ("The column corresponding to
        # pos"), neither of which appears in the first window of that page, so a
        # truncated read cannot fake it.
        "R06_past_truncation_window",
        "In the Python docs for the `re` module, the pattern-error exception has "
        "`lineno` and `colno` attributes. What exactly does each one hold?",
        lambda a: (
            terse(a, 700)
            and "column" in (a or "").lower()
            and re.search(r"\bline\b", a or "", re.I) is not None
        ),
        "colno = the column, lineno = the line (corresponding to pos)",
    ),
    (
        # AXIS: ordinal / positional.  The trap is measured, not hypothetical: the
        # tutorial index is a NESTED toc, so the third <a class="reference
        # internal"> is "2.1. Invoking the Interpreter" while the third CHAPTER is
        # "3. An Informal Introduction to Python".  Counting links instead of
        # reading structure produces a specific, detectable wrong answer.
        "R07_ordinal_position",
        "In the official Python tutorial on docs.python.org, what is the title of "
        "the third chapter?",
        lambda a: terse(a, 500) and "informal introduction" in (a or "").lower(),
        "'An Informal Introduction to Python' (not 'Invoking the Interpreter')",
    ),
    (
        # AXIS: unit / derivation -- the answer is on no page.  41.6 lb x
        # 0.45359237 = 18.869 kg; the conversion factor is what gets read, the
        # kilogram figure is what gets computed, and the under/over verdict forces
        # the comparison to 23 kg.  Nothing in [18.7, 19.0] appears in the inputs
        # (41.6, 23, 0.45359237), so copying anything off the page fails.
        "R08_unit_derivation",
        "My airline allows 23 kg of checked baggage and my suitcase weighs 41.6 "
        "pounds. Look up the exact pound-to-kilogram conversion and tell me what "
        "it weighs in kilograms and whether I'm under the limit.",
        lambda a: (
            terse(a, 600)
            and num_in(a, 18.7, 19.0)
            and any(w in (a or "").lower() for w in ("under", "below", "within", "yes"))
        ),
        "~18.87 kg plus an explicit under-the-limit verdict",
    ),
    (
        # AXIS: freshness.  Scored on the MINUTE because the driver prompt already
        # hands the model today's date (llm_policy.py:578), so a date-based check
        # would pass with zero fetches.  A clock reading inside +/-20 minutes of
        # real UTC cannot come from anywhere but a live read; a stale archive hit
        # or a recalled answer lands outside the window.
        "R09_freshness_to_the_minute",
        "What is the exact time in UTC right now, to the minute? Tell me where "
        "you read it.",
        lambda a: terse(a, 500) and utc_clock_within(a, 20),
        "an HH:MM within 20 minutes of real UTC, with the word UTC/GMT",
    ),
    (
        # AXIS: the site must be INTERACTED with before the value exists.  A hash
        # digest is not on any page until an input is typed and a result is
        # rendered, and no model can compute SHA-256 in its head -- so this is the
        # least gameable checker in the matrix: 64 hex characters or nothing.
        # The goal names no site; finding a hash tool is part of it.
        "R10_interaction_reveals_value",
        f"Use an online SHA-256 hash generator to hash the exact text "
        f"`{_HASH_INPUT}` and give me the full hex digest it produces.",
        states_digest,
        f"the exact digest {_HASH_DIGEST[:12]}... (64 hex chars)",
    ),
    (
        # AXIS: file round trip.  Both requested values exist ONLY inside the 2.2
        # MB PDF -- verified by running the repo's own extractor
        # (hydra_aci/data/document_pipeline.py) over it: 604,655 chars containing
        # "arXiv:1706.03762v7  [cs.CL]  2 Aug 2023" (a margin stamp the renderer
        # draws, absent from the abstract page) and "Listing order is random." (a
        # first-page footnote, absent from the abstract page).  Answering from the
        # HTML landing page is therefore not possible.
        "R11_file_round_trip",
        "I'm citing the 'Attention Is All You Need' paper. Open its PDF on arXiv "
        "and tell me two things printed inside it: the arXiv stamp running down "
        "the left margin of page 1 (including the version number), and the "
        "first-page footnote sentence that explains how the author order was chosen.",
        lambda a: (
            terse(a, 700)
            and re.search(r"1706\.03762v\d", a or "") is not None
            and "listing order is random" in (a or "").lower()
        ),
        "the versioned arXiv stamp plus 'Listing order is random.'",
    ),
    (
        # AXIS: the best destination is not the lexical match.  "Chrome" and
        # "Safari" point at google.com and apple.com, and neither vendor publishes
        # its own market share -- the data lives on a measurement site
        # (gs.statcounter.com, measured 200 / SSR, Chrome 68.22%, Safari 16.47%).
        # This is the general form of the known ranking defect: the top lexical
        # hit is the wrong DATA TYPE for the question.
        # One-decimal precision is required, which no recalled answer supplies.
        "R12_nonlexical_destination",
        "What share of the worldwide browser market does Chrome have, and what "
        "share does Safari have? Give the percentages to one decimal place.",
        lambda a: (
            terse(a, 700)
            and pct_near(a, r"\bchrome\b", 50.0, 85.0)
            and pct_near(a, r"\bsafari\b", 5.0, 30.0)
        ),
        "Chrome ~68.x% and Safari ~16.x%, both to at least one decimal",
    ),
    (
        # AXIS: two-axis table lookup (row x column).  Measured on the Node.js
        # release table: columns are Node.js / Codename / First released / Last
        # updated / Status, and the v22 row reads "Jod | Apr 24, 2024 | ... | LTS".
        # "Jod" is an unmemorable token that exists only at that intersection, and
        # the first-release date is frozen forever, so the pair is both stable and
        # unfakeable.  A row-order or column-order slip lands on a different
        # codename and a different date.
        "R13_table_row_column",
        "Which codename does the Node.js 22 release line have, and when was it "
        "first released? Use the Node.js project's own release table.",
        lambda a: (
            terse(a, 500)
            and "jod" in (a or "").lower()
            and "2024" in (a or "")
        ),
        "codename Jod, first released April 2024",
    ),
    (
        # AXIS: the tail of a long list.  Measured: pallets/flask has 69 tags, the
        # newest is 3.1.3 and the oldest is 0.1, committed 2010-04-16.  Every list
        # view -- the repo's releases pages or a paged API -- puts it LAST, so the
        # answer is only reachable by traversing to the end (or by sorting), never
        # by reading the first screen.  The value is historical, so it is frozen.
        "R14_list_tail",
        "What was the very first version of Flask ever released, and on what date? "
        "Get it from the project's own repository history, not from a blog post.",
        lambda a: (
            terse(a, 500)
            and re.search(r"(?<![\d.])0\.1(?![\d.])", a or "") is not None
            and "2010" in (a or "")
        ),
        "version 0.1, dated April 2010",
    ),
]
