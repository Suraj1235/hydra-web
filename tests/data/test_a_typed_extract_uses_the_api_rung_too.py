"""A typed extract deserves the API rung as much as an untyped one does.

MEASURED LIVE on `https://api.github.com/repos/python/cpython` with a two-field
Pydantic model -- the call RAISED:

    full_name        Field required [type=missing, input_value={}]
    stargazers_count Field required [type=missing, input_value={}]

`input_value={}` is the tell. The trace:

  `extract(target, schema)` dispatches a BaseModel subclass to
  `export_to_pydantic` at `sdk.py:4249` and **returns** -- so the structured-
  first fast path at `sdk.py:4266` (`_extract_via_fetch_ladder`, cache/api
  rungs, no LLM, no browser) is in the dict-only branch BELOW it and is
  unreachable for a typed schema. `export_to_pydantic` then asks the ladder for
  a DOCUMENT; `_is_document_result` is true only for a BINARY document
  (`metadata["document_backend"]`, `sdk.py:2719-2733`), and a JSON API response
  is not one -- so it falls through to Chromium, navigates at a raw JSON URL and
  runs the DOM text matcher, which returns `{"full_name": "Not found", ...}`.

So the SAME URL and the SAME fields resolve for free through the api rung when
the caller passes a dict, and launch a browser to fail when the caller passes
the typed, documented, better API. That asymmetry is the defect.

`_extract_via_fetch_ladder` (`sdk.py:2678`) is the NAMED OWNER of "answer this
from cache/api without a browser": it already maps (`map_json_to_schema`),
validates, coerces once, restricts itself to `cache`/`api` provenance and
returns `None` rather than raising. Reused, not re-implemented -- this wires the
typed path into the owner the untyped path already uses.

⚠ THE BOUND IS THE POINT. The owner returns `None` unless the payload VALIDATES
against the whole schema, required fields included, so an ordinary HTML page
(no api rung, no data) still falls through to the browser exactly as today. The
last two tests pin that, because hijacking a working DOM extraction with worse
API data would be a far bigger regression than the bug being fixed.
"""

from __future__ import annotations

from typing import Any, Optional

import pytest
from pydantic import BaseModel

from hydra_aci.data.fetch_ladder import FetchResult
from hydra_aci.data.provenance import Provenance


class Repo(BaseModel):
    full_name: str
    stargazers_count: int


#: What api.github.com actually returns, trimmed. The extra keys matter: a real
#: API payload carries ~100 fields the model never declared.
GITHUB_PAYLOAD = {
    "full_name": "python/cpython",
    "stargazers_count": 62000,
    "id": 81598961,
    "description": "The Python programming language",
}


class _FakeLadder:
    """Stands in for the real ladder at the seam `export_to_pydantic` uses."""

    def __init__(self, structured: Optional[FetchResult]) -> None:
        self._structured = structured
        self.document_calls = 0

    async def fetch_structured(self, target: str, **kwargs: Any) -> Optional[FetchResult]:
        return self._structured

    async def fetch_document(self, target: str, **kwargs: Any) -> None:
        self.document_calls += 1
        return None


def _api_result(payload: Any) -> FetchResult:
    return FetchResult(
        data=payload,
        provenance=Provenance(
            method="api",
            source_url="https://api.github.com/repos/python/cpython",
            fetched_at=0.0,
            status=200,
        ),
    )


def _sdk_with(ladder: _FakeLadder):
    """A real HydraSDK with the ladder seam and the browser seam replaced.

    `_with_page` is replaced by something that FAILS, so "no browser was
    launched" is proven by the test passing rather than asserted about a log.
    """
    from hydra_aci import HydraSDK

    sdk = HydraSDK()
    sdk._get_fetch_ladder = lambda: ladder  # type: ignore[method-assign]

    def _no_browser(*args: Any, **kwargs: Any):
        raise AssertionError("a browser was launched for a JSON API response")

    sdk._with_page = _no_browser  # type: ignore[method-assign]
    return sdk


@pytest.mark.asyncio
async def test_a_typed_extract_is_answered_by_the_api_rung() -> None:
    """THE DEFECT: this raised `Field required ... input_value={}` after a
    browser navigated at a JSON URL."""
    ladder = _FakeLadder(_api_result(GITHUB_PAYLOAD))
    sdk = _sdk_with(ladder)

    out = await sdk.export_to_pydantic("https://api.github.com/repos/python/cpython", Repo)

    assert isinstance(out, Repo)
    assert out.full_name == "python/cpython"
    assert out.stargazers_count == 62000


@pytest.mark.asyncio
async def test_the_api_payloads_extra_fields_do_not_break_the_model() -> None:
    """A real API response carries far more than the model declares."""
    sdk = _sdk_with(_FakeLadder(_api_result(GITHUB_PAYLOAD)))
    out = await sdk.export_to_pydantic("https://api.github.com/repos/python/cpython", Repo)
    assert out.full_name == "python/cpython"


@pytest.mark.asyncio
async def test_the_bookkeeping_keys_never_reach_the_model() -> None:
    """`_extract_via_fetch_ladder` attaches `browser_launched` and provenance to
    its dict. Splatting those into a model is how a reuse becomes a bug."""
    sdk = _sdk_with(_FakeLadder(_api_result(GITHUB_PAYLOAD)))
    out = await sdk.export_to_pydantic("https://api.github.com/repos/python/cpython", Repo)
    assert not hasattr(out, "browser_launched")
    assert set(out.model_dump()) == {"full_name", "stargazers_count"}


@pytest.mark.asyncio
async def test_a_payload_missing_a_required_field_still_falls_through() -> None:
    """THE BOUND. A partial API payload must NOT be rescued into a half-built
    model -- it must fall through to the browser path exactly as today. The
    browser seam raises, so reaching it is what proves the fall-through."""
    partial = _api_result({"full_name": "python/cpython"})  # no stargazers_count
    sdk = _sdk_with(_FakeLadder(partial))

    with pytest.raises(AssertionError, match="a browser was launched"):
        await sdk.export_to_pydantic("https://api.github.com/repos/python/cpython", Repo)


@pytest.mark.asyncio
async def test_an_ordinary_page_still_goes_to_the_browser() -> None:
    """THE BOUND that matters most: no api rung result means nothing changes."""
    sdk = _sdk_with(_FakeLadder(None))

    with pytest.raises(AssertionError, match="a browser was launched"):
        await sdk.export_to_pydantic("https://example.com", Repo)
