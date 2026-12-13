"""``extract(<pdf url>, ...)`` routed a binary document to a browser.

MEASURED at HEAD (census.gov p60-280.pdf, real network):

    sdk.py:3631  chunks = await self.dom_rag_query(target, query)
    sdk.py:2714  async with self._with_page(...)
    -> hydra_aci.action_executor.BrowserNavigationError: {'code': 'execution_failed'}

A PDF is not a page. Chromium cannot render one into a DOM, so every keyless
``extract()`` against a document ends at a navigation failure -- while the fetch
ladder, one call away, already parses that same PDF into text.

The strategy has to be chosen by CONTENT TYPE, before the browser is committed to.
``_fetch_document_via_ladder`` is the seam (its own docstring calls itself the one
seam every non-authenticated document fetch flows through), and a document result
is identifiable by ``metadata["document_backend"]``.

Both surfaces are asserted, because both reach a browser unconditionally today:
the dict/JSON-Schema path through ``dom_rag_query``/``agentql_query``, and the
Pydantic path through ``export_to_pydantic``'s unconditional ``_with_page``.

The negative is the load-bearing half: an ordinary HTML page is NOT a document
and must keep its existing browser strategy, so this is routing by content type
and not "the ladder answered, stop thinking".
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

import pytest


class _StubResult:
    """The shape ``FetchLadder.fetch_document`` returns."""

    def __init__(self, markdown: str, metadata: Dict[str, Any]):
        self.content_html = None
        self.markdown = markdown
        self.links: List[str] = []
        self.metadata = metadata
        self.data = None
        self.provenance = None


_PDF_TEXT = (
    "Income in the United States: 2022\n"
    "Current Population Reports\n"
    "Median household income was $74,580 in 2022, a 2.3 percent decline.\n"
    "The official poverty rate in 2022 was 11.5 percent.\n"
)


def _sdk_with_no_browser(monkeypatch):
    """An SDK whose every browser entry point is a tripwire."""
    from hydra_aci.sdk import HydraSDK

    sdk = HydraSDK()

    @asynccontextmanager
    async def _forbidden(*_args, **_kwargs):
        raise AssertionError("reached the browser for a binary document")
        yield  # pragma: no cover

    monkeypatch.setattr(sdk, "_with_page", _forbidden)
    return sdk


def _serve_document(sdk, monkeypatch, *, markdown: str = _PDF_TEXT, document: bool = True):
    captured: Dict[str, Any] = {}

    async def _fake_document(target: str, *, authenticated: bool = False) -> Optional[Any]:
        captured["target"] = target
        metadata = {"content_type": "application/pdf", "document_backend": "builtin"} if document else {"content_type": "text/html"}
        return _StubResult(markdown, metadata)

    monkeypatch.setattr(sdk, "_fetch_document_via_ladder", _fake_document)
    return captured


@pytest.mark.asyncio
async def test_dict_schema_extract_of_a_pdf_never_reaches_the_browser(monkeypatch):
    sdk = _sdk_with_no_browser(monkeypatch)
    _serve_document(sdk, monkeypatch)

    out = await sdk.extract(
        "https://www.census.gov/library/publications/2023/demo/p60-280.pdf",
        {
            "type": "object",
            "properties": {
                "median household income": {"type": "string"},
                "poverty rate": {"type": "string"},
            },
        },
    )

    assert isinstance(out, dict)
    assert out.get("browser_launched") is False
    assert "74,580" in (out.get("median household income") or "")
    assert "11.5" in (out.get("poverty rate") or "")


@pytest.mark.asyncio
async def test_a_field_the_document_does_not_support_is_null_and_named(monkeypatch):
    """dece2b9's honesty rule must survive the new route, not be re-fabricated on it."""
    sdk = _sdk_with_no_browser(monkeypatch)
    _serve_document(sdk, monkeypatch)

    out = await sdk.extract(
        "https://www.census.gov/library/publications/2023/demo/p60-280.pdf",
        {"type": "object", "properties": {"poverty rate": {"type": "string"}, "unicorn colour": {"type": "string"}}},
    )

    assert out.get("unicorn colour") is None
    assert "unicorn colour" in (out.get("extraction_incomplete") or [])
    assert "poverty rate" not in (out.get("extraction_incomplete") or [])


@pytest.mark.asyncio
async def test_pydantic_extract_of_a_pdf_never_reaches_the_browser(monkeypatch):
    pydantic = pytest.importorskip("pydantic")

    class Report(pydantic.BaseModel):
        median_household_income: Optional[str] = None
        unicorn_colour: Optional[str] = None

    sdk = _sdk_with_no_browser(monkeypatch)
    _serve_document(sdk, monkeypatch)

    out = await sdk.extract(
        "https://www.census.gov/library/publications/2023/demo/p60-280.pdf",
        Report,
    )

    assert isinstance(out, Report)
    assert "74,580" in (out.median_household_income or "")
    assert out.unicorn_colour is None


@pytest.mark.asyncio
async def test_an_html_page_is_not_a_document_and_keeps_the_browser_strategy(monkeypatch):
    """Routing is by CONTENT TYPE. A ladder hit on an ordinary HTML page must not
    silently replace the existing browser extraction strategy."""
    sdk = _sdk_with_no_browser(monkeypatch)
    _serve_document(sdk, monkeypatch, markdown="<h1>hello</h1>", document=False)

    with pytest.raises(AssertionError, match="reached the browser"):
        await sdk.extract(
            "https://example.com",
            {"type": "object", "properties": {"ceo": {"type": "string"}}},
        )
