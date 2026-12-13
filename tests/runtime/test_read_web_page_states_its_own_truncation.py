"""READ-15: the agent is told it read a page it did not read.

MEASURED live on `en.wikipedia.org/wiki/Python_(programming_language)`:

    the fetch ladder holds        352,995 chars
    the tool an agent calls returns  20,000 chars
    success              -> True
    content_truncated    -> None
    a 'truncated' key    -> absent
    the `details` prose  -> says nothing about it

94% of the document is dropped and the agent is told it read the page. Every
count, every "the article does not mention X", every summary built on that is
confidently wrong -- silent wrongness, which is the worst outcome available.

The API-27 harvest path in the SAME function has carried an honest-truncation
warning since the pagination walk landed; it was simply never applied to the
ordinary single-page cut.

AND the harvest warning was itself only half-honest. `llm_policy._snippet_text`
ranks `content` FIRST and `details` LAST, so on a successful read -- where
`content` is never empty -- the `details` prose is never rendered into the
driver prompt at all. Measured with the real `_build_prompt`: a result carrying
the full harvest warning produced a prompt with no "WARNING" in it. A warning
the driver cannot read is not a warning, so the statement has to ride in
`content`, which is the field the driver actually gets.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.data.provenance import Provenance
from hydra_aci.llm_policy import _build_prompt

URL = "https://en.wikipedia.org/wiki/Python_(programming_language)"

# The real measurement: 352,995 chars against a 20,000-char window.
BIG = "the article's prose goes on and on. " * 10000


def _doc(markdown: str):
    return SimpleNamespace(
        markdown=markdown,
        links=[],
        tables=[],
        metadata={"title": "Python (programming language)"},
        provenance=Provenance(
            method="static", source_url=URL, fetched_at=0.0, status=200, engine="httpx"
        ),
    )


def _executor(markdown: str) -> ActionExecutor:
    class _Ladder:
        async def fetch_document(self, url, **_kw):
            return _doc(markdown)

    sdk = MagicMock()
    sdk._get_fetch_ladder = lambda: _Ladder()
    sdk.kernel.sessions.get.return_value = None
    return ActionExecutor(sdk)


@pytest.mark.asyncio
async def test_a_document_larger_than_the_window_reports_its_truncation():
    """The premise, exactly: a 350k document served through a 20k window must
    not arrive claiming to be the page."""
    out = await _executor(BIG)._web_read({"url": URL}, None)

    assert out["success"] is True
    assert len(BIG) > 300000, "the fixture must actually exceed the window"
    assert out["content_truncated"] is True, (
        "352,995 chars arrived as 20,000 and the envelope said nothing"
    )
    assert out["full_content_chars"] == len(BIG)
    assert "NOT all" in out["details"] or "not all" in out["details"]


@pytest.mark.asyncio
async def test_the_truncation_statement_reaches_the_driver_not_just_the_envelope():
    """`details` is LAST in `_snippet_text`'s key priority and `content` is
    FIRST, so on a successful read the prose warning is never rendered. Assert
    against the REAL prompt builder, not against the envelope."""
    out = await _executor(BIG)._web_read({"url": URL}, None)

    history = [
        {"step": 1, "tool": "read_web_page", "status": "success", "output": out}
    ]
    prompt = _build_prompt("how many releases does the article list?", [], history)

    assert "TRUNCATED" in prompt, (
        "the driver's prompt carried no trace of the cut -- it is being told it "
        "read the whole page"
    )
    assert "do NOT state a total" in prompt


@pytest.mark.asyncio
async def test_the_statement_survives_the_query_focused_path():
    """The focused-grep branch applies its own cut; it must be as honest as the
    plain one."""
    out = await _executor(BIG)._web_read(
        {"url": URL, "query": "when did python first appear"}, None
    )

    assert out["content_truncated"] is True
    assert out["full_content_chars"] == len(BIG)


@pytest.mark.asyncio
async def test_a_document_that_fits_says_nothing_about_truncation():
    """A pure addition: a page that fits must be byte-identical to before."""
    out = await _executor("a short page that fits comfortably")._web_read(
        {"url": URL}, None
    )

    assert "content_truncated" not in out
    assert "TRUNCATED" not in out["content"]
    assert "WARNING" not in out["details"]
    assert out["content"] == "a short page that fits comfortably"
