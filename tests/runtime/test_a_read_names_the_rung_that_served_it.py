"""A browserless read says which ladder rung served it -- as data, not prose.

`_web_read` knew the rung all along: `details` reads "Read <url> browserlessly
(via static)". But a sentence is not a field. Nothing downstream could tell a
cache hit from a live static GET from the reader proxy without parsing English,
so the economics of a run -- WHICH rung is serving -- were invisible to every
consumer of the trace, including the `hydra run` panel this exists for.

`sdk.scrape`/`extract` already attach the ladder's own `Provenance.as_dict()`
under `provenance`; the read tool now does the same, purely additively. The
driver never sees it: `_snippet_text` reads a fixed key list that does not
include `provenance`, so the prompt is byte-identical.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.data.provenance import Provenance

URL = "https://example.com/page"


def _executor(provenance):
    class _Ladder:
        async def fetch_document(self, url, **_kw):
            return SimpleNamespace(
                markdown="# A page\n\nwith enough prose to be content.",
                links=[], tables=[], metadata={"title": "A page"},
                provenance=provenance,
            )

    sdk = MagicMock()
    sdk._get_fetch_ladder = lambda: _Ladder()
    sdk.kernel.sessions.get.return_value = None
    return ActionExecutor(sdk)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["cache", "api", "static", "reader_proxy"])
async def test_the_rung_is_a_field_on_the_read(method):
    prov = Provenance(method=method, source_url=URL, fetched_at=0.0, status=200, engine="x")
    out = await _executor(prov)._web_read({"url": URL}, None)
    assert out["success"] is True
    assert out["provenance"]["method"] == method
    assert out["provenance"]["source_url"] == URL


@pytest.mark.asyncio
async def test_the_field_is_the_ladders_own_record_shape():
    prov = Provenance(method="static", source_url=URL, fetched_at=0.0, status=200, engine="httpx")
    out = await _executor(prov)._web_read({"url": URL}, None)
    assert out["provenance"] == prov.as_dict()


@pytest.mark.asyncio
async def test_the_driver_prompt_is_unchanged_by_the_field():
    from hydra_aci.llm_policy import _snippet_text

    prov = Provenance(method="static", source_url=URL, fetched_at=0.0, status=200, engine="httpx")
    out = await _executor(prov)._web_read({"url": URL}, None)
    without = {k: v for k, v in out.items() if k != "provenance"}
    assert _snippet_text(out) == _snippet_text(without)
