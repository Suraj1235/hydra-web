"""The reader proxy said "I was blocked" and the ladder called it content.

MEASURED live 2026-08-08 against the CURRENT ladder, for the two classes this
project had written off as anti-bot terminals. Both come back HTTP 200:

    C17b github.com/signup            179 chars
    C18  wine.com/list/wine/7155      187 chars

and the 179 chars are, verbatim:

    Title: github.com
    URL Source: https://github.com/signup
    Warning: This page maybe requiring CAPTCHA, please make sure you are
             authorized to access this page.
    Markdown Content:

`Markdown Content:` is EMPTY. The proxy is reporting that it got nothing. The
rung checked only `status_code != 200` and `not text.strip()`, and this body is
200 and non-empty -- it is a header plus a warning -- so it was returned as the
page, the ladder stopped, and `_from_browser` (which sits immediately after)
never ran.

THIS IS THE THIRD INSTANCE OF ONE CLASS in this file:

    607901d  `_from_static` returned a 403 block page as content
    (existing) `_from_reader_proxy` served a rendering of an unrendered SPA shell
    (this)     `_from_reader_proxy` serves the proxy's own "I got nothing" envelope

Every one hides the need for the next rung, because non-empty content looks like
success to every downstream check. That is why C17b/C18 were recorded as "403 at
the HTTP edge, IP reputation, only CDP attach can help" -- a conclusion drawn
from a rung that had swallowed the refusal. The browser rung was never reached.

Judged on the ENVELOPE, not on the warning text: the proxy always emits
`Markdown Content:` followed by the page, so an empty body after that marker
means the fetch produced nothing, whatever the reason. A keyword match on
"CAPTCHA" would only catch today's message.

Bounded: a proxy response carrying real content after the marker is untouched,
and a response with no marker at all is untouched, so every page this rung
exists to serve keeps being served.
"""
from __future__ import annotations

import pytest

from hydra_aci.data.fetch_ladder import FetchLadder

# VERBATIM from the live measurement.
GITHUB_BODY = (
    "Title: github.com\n\n"
    "URL Source: https://github.com/signup\n\n"
    "Warning: This page maybe requiring CAPTCHA, please make sure you are "
    "authorized to access this page.\n\n"
    "Markdown Content:\n\n"
)
WINE_BODY = (
    "Title: wine.com\n\n"
    "URL Source: https://www.wine.com/list/wine/7155\n\n"
    "Warning: This page maybe requiring CAPTCHA, please make sure you are "
    "authorized to access this page.\n\n"
    "Markdown Content:\n\n"
)
REAL_BODY = (
    "Title: serendipity\n\n"
    "URL Source: https://dictionary.cambridge.org/dictionary/english/serendipity\n\n"
    "Markdown Content:\n\n"
    "serendipity noun [U] the fact of finding interesting or valuable things "
    "by chance.\n\nMore examples follow in the entry.\n"
)


@pytest.mark.parametrize("body", [GITHUB_BODY, WINE_BODY])
def test_an_empty_render_is_not_content(body):
    """THE REGRESSION -- measured verbatim, both classes."""
    assert FetchLadder()._proxy_returned_nothing(body) is True


def test_a_real_render_is_content():
    """The common path must not move."""
    assert FetchLadder()._proxy_returned_nothing(REAL_BODY) is False


def test_a_body_with_no_envelope_marker_is_left_alone():
    """Not every proxy emits this envelope; absence of evidence must not
    decline."""
    assert FetchLadder()._proxy_returned_nothing(
        "Some plain markdown a different proxy returned.\n\nWith a second line."
    ) is False


def test_a_warning_is_not_itself_disqualifying():
    """Judged on the envelope, not the warning: a proxy that warns AND returns
    the page has still returned the page."""
    body = (
        "Title: example\n\nURL Source: https://example.org/x\n\n"
        "Warning: This page maybe requiring CAPTCHA, please make sure you are "
        "authorized to access this page.\n\n"
        "Markdown Content:\n\nThe actual article text is here and is useful.\n"
    )
    assert FetchLadder()._proxy_returned_nothing(body) is False


@pytest.mark.parametrize("body", ["", "   \n\n  ", None])
def test_nothing_at_all_is_handled(body):
    assert FetchLadder()._proxy_returned_nothing(body) is True


def test_a_marker_followed_only_by_whitespace_counts_as_empty():
    assert FetchLadder()._proxy_returned_nothing(
        "Title: x\n\nMarkdown Content:\n\n   \n\t\n"
    ) is True
