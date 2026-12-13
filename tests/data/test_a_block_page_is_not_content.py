"""A 200 that says "Access Denied" is served as the page.

`status_is_servable` (`data/provenance.py:164`) is the ladder's one owner for
"may this body be served?", and it asks ONLY about the HTTP status. Its own
docstring records the sibling case it was built for:

    "g2.com answers 403 with 1,704 bytes and 43 visible chars, which is enough
     that the SPA check says 'real page', so the static rung serves it and
     `read_web_page` used to return the interstitial as success."

That fix covered a 403. A **200** carrying the same refusal has no check at all:
on a 2xx the static rung's only content-quality gate is `_looks_like_spa`, which
measures visible-text SIZE (`_SPA_TEXT_THRESHOLD = 25`) and nothing else -- and a
block page has more than 25 visible characters, so it passes as a real page and
is served as content.

Soft blocks are 200s by design: "Access Denied", "You have been blocked",
"Attention Required!", "Please verify you are human", "unusual traffic from your
computer network". Serving one as the page is the worst outcome available -- the
run does not fail, it answers from the blocker's words.

⚠ THE FALSE WALL IS THE BIGGER RISK AND SHAPES THE RULE. A page ABOUT access
control legitimately contains "access denied"; refusing it would turn a working
read into a wall, which this project rates worse than the defect being fixed. So
the rule is the module's OWN existing idiom, not a new invention -- rule 3 of
`_looks_like_spa` already pairs a signal with a content-light bound:

    if ("data-reactroot" in lowered or ...) and len(visible) < 400:

A refusal PHRASE plus a content-light page is a block. A refusal phrase in a page
with real content is an article.
"""

from __future__ import annotations

from hydra_aci.data.fetch_ladder import FetchLadder

_BLOCK = (
    "<html><head><title>Access Denied</title></head><body>"
    "<h1>Access Denied</h1>"
    "<p>You do not have permission to access this page on this server.</p>"
    "</body></html>"
)

_CLOUDFLARE = (
    "<html><body><h1>Attention Required!</h1>"
    "<p>Please verify you are human by completing the action below.</p>"
    "</body></html>"
)

_ARTICLE = (
    "<html><body><h1>How HTTP status codes work</h1>"
    + "".join(
        f"<p>Paragraph {i} explaining status codes, when a server returns "
        "access denied, and what a client should do about it in practice.</p>"
        for i in range(40)
    )
    + "</body></html>"
)


def _ladder() -> FetchLadder:
    return FetchLadder.__new__(FetchLadder)


def test_a_short_access_denied_page_is_not_content() -> None:
    """THE DEFECT: a 200 whose whole body is a refusal."""
    assert _ladder()._looks_like_soft_block(_BLOCK) is True


def test_a_challenge_page_is_not_content() -> None:
    assert _ladder()._looks_like_soft_block(_CLOUDFLARE) is True


def test_an_article_about_access_denial_is_content() -> None:
    """THE BOUND THAT MATTERS MOST. A page ABOUT the phrase is a real page, and
    refusing it would be a false wall -- worse than the bug."""
    assert _ladder()._looks_like_soft_block(_ARTICLE) is False


def test_a_short_page_without_a_refusal_is_content() -> None:
    """Short is not itself suspicious: a stub page, a redirect notice, a tiny
    API doc are all legitimate."""
    short = "<html><body><h1>Welcome</h1><p>This site is under construction.</p></body></html>"

    assert _ladder()._looks_like_soft_block(short) is False


def test_empty_and_unparsable_input_are_not_blocks() -> None:
    """Absence of evidence is not evidence of a block -- fail OPEN here, because
    the failure mode of a false positive is a wall."""
    for html in (None, "", "<<<not really html", "   "):
        assert _ladder()._looks_like_soft_block(html) is False, repr(html)


def test_the_phrase_must_be_in_the_visible_text() -> None:
    """A phrase buried in a script or a comment is not what the page SAYS. A real
    page that merely mentions the words in markup must not be refused."""
    hidden = (
        "<html><body><h1>Dashboard</h1>"
        "<script>var msg = 'access denied';</script>"
        "<p>Your report is ready to download from the panel below.</p>"
        "</body></html>"
    )

    assert _ladder()._looks_like_soft_block(hidden) is False
