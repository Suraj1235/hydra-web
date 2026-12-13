"""A wall that answers 200 is served as content, and nothing on the read path asks.

THE STATUS DIMENSION IS ALREADY OWNED. `status_is_servable` (data/provenance.py:164)
refuses a non-2xx body, `_from_static` calls it, `_from_api` calls it, and
`ActionExecutor._web_read` calls it again on the result. Every one of them asks
the same question: *what number did the server put on this?*

A soft block puts 200 on it.

MEASURED, and recorded in this repo at runtime/orchestrator.py:332-337 --

    #: Body text that means "a wall answered, not the site". The reader proxy
    #: stamps its OWN 200 on these, so status alone cannot see them: measured,
    #: the walled Stack Overflow page came back 200 with 158 bytes reading
    #: "Just a moment...".

-- and again at runtime/orchestrator.py:561-566:

    #: A browserless read shorter than this is another wall, not the page. The
    #: Cloudflare interstitial that prompted this is 824 chars; the real
    #: Cambridge entry behind it is 36,739.

Both of those observations were made ON THE LADDER'S OUTPUT, and both fixes were
built one layer up, in the walled-MOUNT recovery. `_looks_walled` is reachable
from exactly two places: `_should_escalate_to_profile` (a run result) and the
navigation-failure branch at :5294. A *successful* `read_web_page` never passes
through it. So the ladder hands "Just a moment..." back as
`success: True, content: ...`, `status_is_servable` says 200 is fine, and the
driver answers the user's question from the interstitial. That is the worst
outcome the product has: silent wrongness, served as content.

THIS IS THE FIFTH INSTANCE OF ONE CLASS in fetch_ladder.py, and the file names
the other four itself:

    607901d    `_from_static` served a 403 block page as content
    (existing) `_from_reader_proxy` served a rendering of an unrendered SPA shell
    (existing) `_from_reader_proxy` served the proxy's own "I got nothing" envelope
    (existing) `_from_reader_proxy` served a render the proxy called incomplete
    (this)     every rung may serve a 200 challenge interstitial as the page

Every one of them hides the need for the next rung, because non-empty content
looks like success to every downstream check.

THE FIX IS AT THE SEAM, NOT IN A RUNG. The four fixes above each live inside one
rung, which is why there are four of them. `fetch()`/`fetch_document()`/
`fetch_structured()` all walk rungs and return the first non-`None` result --
that loop is the ladder's serving boundary, and a wall is not content whichever
rung produced it. Declining there means the loop escalates, which is what every
later rung was built for.

BOUNDED BY TWO SIGNALS, BOTH ALREADY OWNED AND BOTH REUSED RATHER THAN REWRITTEN:

  * `_CHALLENGE_MARKERS` -- the prose a wall says. Rendered TEXT, never a script
    path: `/cdn-cgi/challenge-platform/` ships on ordinary 200 pages all over
    Cloudflare's customer base, and matching it would decline the real web.
  * `_BROWSERLESS_RESCUE_MIN_CHARS` (1200) -- the length below which a
    browserless read is another wall rather than the page, with the 824-vs-36,739
    measurement behind it.

CONJOINED, so the common path cannot move: a page long enough to be a page is
served however much it discusses blocking (a Wikipedia article on Cloudflare, a
dictionary entry for "blocked"), and a short page is served unless it also
speaks in a wall's voice. Absence of evidence is never a decline -- a result
with no markdown at all (the api rung's `data` payload) is untouched.
"""
from __future__ import annotations

import asyncio

import pytest

from hydra_aci.data.fetch_ladder import FetchLadder, FetchResult
from hydra_aci.data.provenance import Provenance

# The measured Stack Overflow interstitial, in the envelope the reader proxy
# wraps it in. 158 bytes of body, HTTP 200, and every status check in the
# codebase says "serve it".
STACK_OVERFLOW_WALL = (
    "Title: Just a moment...\n\n"
    "URL Source: https://stackoverflow.com/questions\n\n"
    "Markdown Content:\n\n"
    "stackoverflow.com\n\n"
    "Verifying you are human. This may take a few seconds.\n\n"
    "Enable JavaScript and cookies to continue\n"
)

# The Cloudflare interstitial measured at 824 chars, as the static rung would
# render it: HTML, 200, enough visible text that `_looks_like_spa` says False.
CAMBRIDGE_WALL = (
    "Attention Required! | Cloudflare\n\n"
    "Sorry, you have been blocked\n\n"
    "You are unable to access dictionary.cambridge.org\n\n"
    "Why have I been blocked?\n\n"
    "This website is using a security service to protect itself from online "
    "attacks. The action you just performed triggered the security solution. "
    "There are several actions that could trigger this block including "
    "submitting a certain word or phrase, a SQL command or malformed data.\n"
)

# The page behind the wall. Long, and it is what every one of these rungs exists
# to serve.
REAL_PAGE = (
    "Title: serendipity\n\nMarkdown Content:\n\n"
    "serendipity noun [U] the fact of finding interesting or valuable things "
    "by chance. " * 40
)

# A real page that TALKS about walls. Longer than the floor, so it is served --
# this is the capability the length conjunction protects.
ARTICLE_ABOUT_WALLS = (
    "Cloudflare's interstitial reads 'Checking your browser before accessing'. "
    "Users often see 'Just a moment...' while the challenge runs, and operators "
    "debate whether 'Verifying you are human' should be shown at all. " * 20
)


def _result(markdown, *, method="reader_proxy", status=200, data=None):
    return FetchResult(
        markdown=markdown,
        data=data,
        provenance=Provenance(
            method=method,
            source_url="https://stackoverflow.com/questions",
            fetched_at=0.0,
            status=status,
            engine=method,
        ),
    )


# ---------------------------------------------------------------------------
# The predicate
# ---------------------------------------------------------------------------


def test_the_measured_stack_overflow_interstitial_is_a_wall():
    """THE REGRESSION, verbatim from the measurement orchestrator.py records."""
    assert FetchLadder()._result_is_a_wall(_result(STACK_OVERFLOW_WALL)) is True


def test_the_measured_cambridge_interstitial_is_a_wall():
    """Fix the class, not the case: the same shape from the static rung."""
    assert (
        FetchLadder()._result_is_a_wall(_result(CAMBRIDGE_WALL, method="static"))
        is True
    )


def test_a_long_page_that_discusses_blocking_is_still_content():
    """THE CAPABILITY BOUND. A page long enough to be a page is served however
    much it quotes a wall -- otherwise every article about Cloudflare, and every
    dictionary entry for 'blocked', becomes unreadable."""
    assert FetchLadder()._result_is_a_wall(_result(ARTICLE_ABOUT_WALLS)) is False


def test_a_short_page_with_no_wall_voice_is_still_content():
    """A short page is not a wall. Length alone must never decline."""
    assert (
        FetchLadder()._result_is_a_wall(
            _result("Q3 revenue was 4.1 billion, up 12 percent year on year.")
        )
        is False
    )


def test_a_result_with_no_markdown_is_left_alone():
    """Absence of evidence is never a decline: the api rung serves `data` and
    carries no markdown at all."""
    assert (
        FetchLadder()._result_is_a_wall(
            _result(None, method="api", data={"count": 2219381})
        )
        is False
    )


# ---------------------------------------------------------------------------
# The seam -- which is the whole point
# ---------------------------------------------------------------------------


def _ladder_with(rungs):
    """A ladder whose named rungs return canned results, everything else None."""
    ladder = FetchLadder()

    def _stub(value):
        async def _rung(url, **_kw):
            return value

        return _rung

    for name in (
        "_from_local_file",
        "_from_cache",
        "_from_api",
        "_from_static",
        "_from_reader_proxy",
        "_from_browser",
    ):
        setattr(ladder, name, _stub(rungs.get(name)))
    return ladder


def test_fetch_document_escalates_past_a_two_hundred_wall():
    """THE REGRESSION AT THE SEAM: the proxy stamped 200 on an interstitial and
    the document fetch returned it. `read_web_page` then reported success."""
    ladder = _ladder_with({"_from_reader_proxy": _result(STACK_OVERFLOW_WALL)})
    assert (
        asyncio.run(ladder.fetch_document("https://stackoverflow.com/questions", sdk=None))
        is None
    ), "fetch_document served a 200 challenge interstitial as the page"


def test_a_wall_from_the_static_rung_lets_the_proxy_try():
    """Declining ESCALATES -- it does not strand. The static rung's 200 wall is
    refused and the rung behind it serves the real page."""
    ladder = _ladder_with(
        {
            "_from_static": _result(CAMBRIDGE_WALL, method="static"),
            "_from_reader_proxy": _result(REAL_PAGE),
        }
    )
    result = asyncio.run(
        ladder.fetch_document(
            "https://dictionary.cambridge.org/dictionary/english/serendipity", sdk=None
        )
    )
    assert result is not None and result.provenance.method == "reader_proxy", (
        "the wall from the static rung ended the ladder instead of escalating"
    )


def test_fetch_escalates_a_wall_to_the_browser_rung():
    """The rendering ladder has a rung behind the proxy, and a wall must reach it."""
    ladder = _ladder_with(
        {
            "_from_reader_proxy": _result(STACK_OVERFLOW_WALL),
            "_from_browser": _result(REAL_PAGE, method="browser"),
        }
    )
    result = asyncio.run(
        ladder.fetch("https://stackoverflow.com/questions", sdk=None)
    )
    assert result.provenance.method == "browser", (
        "fetch() served the proxy's interstitial and never reached the browser"
    )


def test_the_common_path_does_not_move():
    """A real page still ends the ladder at the first rung that has it."""
    ladder = _ladder_with({"_from_static": _result(REAL_PAGE, method="static")})
    result = asyncio.run(ladder.fetch_document("https://example.org/x", sdk=None))
    assert result is not None and result.provenance.method == "static"


def test_fetch_structured_is_covered_too():
    """One rule at one seam: the structured entrypoint walks the same loop."""
    ladder = _ladder_with({"_from_cache": _result(STACK_OVERFLOW_WALL, method="cache")})
    assert (
        asyncio.run(ladder.fetch_structured("https://stackoverflow.com/questions", sdk=None))
        is None
    )


def test_every_rung_declining_a_wall_is_not_reported_as_a_bug():
    """`fetch()`'s exhaustion error says a fall-through 'indicates a bug'. When
    every rung answered with a wall, that is the WEB refusing us, not a bug --
    and the message a run records must say which it was."""
    ladder = _ladder_with(
        {
            "_from_static": _result(CAMBRIDGE_WALL, method="static"),
            "_from_reader_proxy": _result(STACK_OVERFLOW_WALL),
            "_from_browser": _result(STACK_OVERFLOW_WALL, method="browser"),
        }
    )
    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(ladder.fetch("https://stackoverflow.com/questions", sdk=None))
    assert "challenge" in str(excinfo.value).lower(), str(excinfo.value)
