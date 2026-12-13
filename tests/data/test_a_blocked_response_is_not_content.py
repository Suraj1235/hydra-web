"""A 403 block page was accepted as a successful static fetch.

MEASURED on dictionary.cambridge.org, chasing a WebVoyager failure:

    FetchLadder().fetch('https://dictionary.cambridge.org/dictionary/english/serendipity')
    -> md_len 824
       provenance: method='static', status=403, engine='httpx'
       content: "Please enable cookies. Sorry, you have been blocked.
                 You are unable to access dictionary.cambridge.org"

The static rung returned Cloudflare's block page as the answer, with the 403
RIGHT THERE in its own provenance, and the ladder never escalated to the browser
rung that exists precisely for walled pages. Downstream, the run then fell back
to a different site entirely and answered from `api.dictionaryapi.dev` -- a
correct, attributed answer to a question the user had asked about Cambridge.

`_from_static` checked exactly two things: the content-type is HTML, and the body
is not a JS shell. It never looked at the status code. So any wall that returns
HTML -- 403 Forbidden, 401, 429 Too Many Requests, 503 -- became "content".

This is the SAME CLASS as 8050446 ("stop accepting a JS-only SPA shell as a
successful static fetch"): a rung accepting a non-answer and starving the rungs
behind it. A shell was the symptom then; a block page is the symptom now.

Deliberately narrow: only 2xx is content. A non-2xx response returns None so the
ladder escalates, which is the behaviour every later rung was built for. Whether
the browser rung then defeats a given wall is a separate question -- this fix
guarantees it is asked, which today it never was.
"""
from __future__ import annotations

import asyncio

import pytest

from hydra_aci.data.fetch_ladder import FetchLadder

BLOCK_HTML = (
    "<html><head><title>Attention Required!</title></head><body>"
    "<h1>Sorry, you have been blocked</h1>"
    "<p>You are unable to access dictionary.cambridge.org</p>"
    "<p>This website is using a security service to protect itself.</p>"
    "</body></html>"
)
REAL_HTML = (
    "<html><head><title>SERENDIPITY | meaning</title></head><body>"
    "<h1>serendipity</h1><p>the fact of finding interesting or valuable things "
    "by chance</p></body></html>"
)


class _Resp:
    def __init__(self, status: int, text: str):
        self.status_code = status
        self.text = text
        self.url = "https://dictionary.cambridge.org/dictionary/english/serendipity"
        self.headers = {"content-type": "text/html; charset=utf-8"}


def _static(monkeypatch, status: int, body: str):
    ladder = FetchLadder()

    async def _fake_get_raw(url, sdk, shared):
        return _Resp(status, body)

    monkeypatch.setattr(ladder, "_get_raw", _fake_get_raw)
    return asyncio.run(
        ladder._from_static(
            "https://dictionary.cambridge.org/dictionary/english/serendipity",
            sdk=None,
            session_id=None,
            want="markdown",
            schema=None,
            authenticated=False,
            _shared={},
        )
    )


def test_a_403_block_page_is_not_accepted_as_content(monkeypatch):
    """THE REGRESSION -- measured live on Cambridge Dictionary."""
    assert _static(monkeypatch, 403, BLOCK_HTML) is None, (
        "the static rung returned a 403 block page as a successful fetch, so the "
        "browser rung behind it was never tried"
    )


@pytest.mark.parametrize("status", [401, 429, 500, 503])
def test_other_wall_statuses_are_not_content_either(monkeypatch, status):
    """Fix the class, not the case: every wall that answers in HTML."""
    assert _static(monkeypatch, status, BLOCK_HTML) is None


def test_a_200_page_is_still_served(monkeypatch):
    """The rung must keep doing its job -- this is the common path."""
    result = _static(monkeypatch, 200, REAL_HTML)
    assert result is not None, "a healthy 200 page stopped being served"
    assert "serendipity" in (result.markdown or "").lower()


def test_a_200_that_happens_to_look_like_a_wall_is_still_served(monkeypatch):
    """Status is the signal, NOT the words. A dictionary entry for the word
    'blocked' must not be discarded for containing it."""
    body = (
        "<html><body><h1>blocked</h1><p>past simple of block: to prevent "
        "movement through something</p></body></html>"
    )
    result = _static(monkeypatch, 200, body)
    assert result is not None
    assert "prevent movement" in (result.markdown or "")
