"""extract() returned the same blob under every requested field name.

MEASURED at HEAD, and the arithmetic is the whole bug:

    head8_archive.rag_query()  ->  no vector model  ->  return [markdown_text[:4000]]
    sdk.extract()              ->  {field: chunks[i % len(chunks)] ...}

`chunks` has length ONE, so `i % 1` is 0 for every i and EVERY requested field receives
the identical first-4000-characters blob -- presented as that field's extracted value.
A caller asking for `ceo` and `revenue` gets the same paragraph twice, under two names,
with no indication anything went wrong.

This is the worst failure mode available under a mission where no human is watching: not
a crash, not an empty answer, but a confident fabrication. Fixing only the
BrowserNavigationError that sits in front of it would have converted a loud crash into a
quiet lie.

Two rules, both asserted here:
  * a value is returned only where the text actually supports it; everything else is None
    and is NAMED in `extraction_incomplete`;
  * `rag_query` never returns a prefix of its input dressed up as "the most relevant
    chunks for a query" -- with no vector support it returns nothing and says why.
"""
from __future__ import annotations

import pytest


def test_rag_query_does_not_return_a_prefix_of_its_input():
    """The docstring promises "the most relevant chunks for a query". A head is not
    relevance -- returning it under that name is a lie in the return value."""
    from hydra_aci.heads.head8_archive import KnowledgeArchive

    archive = KnowledgeArchive(db_path=":memory:")
    archive.vector_store.model = None
    text = "alpha beta gamma " * 500

    chunks = archive.rag_query(text, "gamma")

    assert chunks == [], "a prefix of the document was served as a relevance result"


@pytest.mark.asyncio
async def test_extract_does_not_give_every_field_the_same_value():
    """The reproduction, exactly: two fields, one chunk, `i % 1 == 0` for both."""
    from hydra_aci.sdk import HydraSDK

    sdk = HydraSDK()

    async def _fake_rag(_target, _query):
        return ["The quick brown fox jumped over the lazy dog. " * 40]

    sdk.dom_rag_query = _fake_rag  # type: ignore[method-assign]

    out = await sdk.extract(
        "https://example.com",
        {"type": "object", "properties": {"ceo": {"type": "string"}, "revenue": {"type": "string"}}},
    )

    assert not (out.get("ceo") and out["ceo"] == out.get("revenue")), (
        "both fields received the identical blob -- this is the fabrication"
    )


@pytest.mark.asyncio
async def test_a_field_the_text_does_not_support_is_null_and_named():
    """Silence must be reported, not filled in. A caller cannot tell a real value from a
    manufactured one unless the manufactured ones are absent AND declared."""
    from hydra_aci.sdk import HydraSDK

    sdk = HydraSDK()

    async def _fake_rag(_target, _query):
        return []

    sdk.dom_rag_query = _fake_rag  # type: ignore[method-assign]

    out = await sdk.extract(
        "https://example.com",
        {"type": "object", "properties": {"ceo": {"type": "string"}, "revenue": {"type": "string"}}},
    )

    assert out.get("ceo") is None and out.get("revenue") is None
    assert set(out.get("extraction_incomplete") or []) == {"ceo", "revenue"}
