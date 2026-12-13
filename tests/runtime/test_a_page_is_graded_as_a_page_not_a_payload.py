"""The better-source recovery refuses almost every real web page it fetches.

MEASURED from OB07's own INFO log at b1911ab:

    better-source: https://www.iana.org/domains/root/db carries nothing the
                   goal seeks -- refused
    better-source: https://www.unicode.org/versions/Unicode15.1.0/ carries
                   nothing the goal seeks -- refused

and confirmed directly against the live pages:

    page              chars     md links   _api_payload_answers
    IANA root db      161,109      1,646   False  <- REFUSED
    Cambridge          36,986        160   False  <- REFUSED

`_better_source_fallback` grades whatever it fetched with
`_api_payload_answers`, which exists for JSON API payloads and rejects any
STRING carrying 3+ markdown links as navigation chrome. Nearly every real page
has 3+ links, so the recovery path throws away almost everything it retrieves --
including the IANA page that holds the answer OB07 needs, and the Cambridge
page that a sibling mechanism exists to protect.

This is the SAME mistake already caught next door: `9cc7205` chose
`_read_carries_no_sought_value` for the same-site rescue precisely because
`_api_payload_answers` would have rejected Cambridge. The identical error
survived here, one function away.

The fix is not to swap the predicate wholesale. `text` comes from EITHER rung --
a structured JSON payload (`fetch_structured`) or a document read
(`_fetch_document_via_ladder`) -- so each is graded by its own owner:
a payload by `_api_payload_answers`, a page by `_read_carries_no_sought_value`.

Both live pages are ACCEPTED by the page predicate (measured False =
"carries something"), and a page carrying none of the sought value kinds is
still refused, so this opens the path without lowering the bar.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from hydra_aci.runtime import orchestrator as orch

COUNT_GOAL = (
    "According to IANA's own site, roughly how many top-level domains are "
    "currently in the official DNS root zone?"
)
PROSE_GOAL = "What does 'serendipity' mean according to the Cambridge Dictionary?"

#: A page shaped like IANA's root database: a linked table, far past 3 links.
LINKED_TABLE = "Root Zone Database\n" + "\n".join(
    f"[.{chr(97 + i % 26)}{i}](https://www.iana.org/domains/root/db/{i}.html) "
    f"generic Registry {i}"
    for i in range(400)
)

#: A prose page that also carries many links, like a dictionary entry.
PROSE_PAGE = (
    "serendipity noun -- the fact of finding interesting or valuable things by "
    "chance.\n"
) + "\n".join(f"[related {i}](https://dictionary.cambridge.org/x{i})" for i in range(200))


def _sdk(*, document_text: str = "", payload: object = None):
    """A stand-in exposing only what the fallback reaches for."""

    async def _fetch_structured(_url, **_kw):
        return SimpleNamespace(data=payload) if payload is not None else None

    async def _fetch_document(_url):
        return SimpleNamespace(markdown=document_text, content=document_text)

    return SimpleNamespace(
        _get_fetch_ladder=lambda: SimpleNamespace(fetch_structured=_fetch_structured),
        _fetch_document_via_ladder=_fetch_document,
    )


def _proposer(url: str):
    async def _propose(_goal, _tried):
        return url

    return _propose


def test_the_predicates_disagree_exactly_where_it_matters():
    """Pins the measurement the fix rests on: the payload predicate rejects
    both real pages, the page predicate accepts both."""
    assert orch._api_payload_answers(LINKED_TABLE, COUNT_GOAL) is False
    assert orch._api_payload_answers(PROSE_PAGE, PROSE_GOAL) is False

    page_entry = {"success": True, "content": LINKED_TABLE, "args": {"url": "https://x"}}
    prose_entry = {"success": True, "content": PROSE_PAGE, "args": {"url": "https://y"}}
    assert orch._read_carries_no_sought_value(page_entry, COUNT_GOAL) is False
    assert orch._read_carries_no_sought_value(prose_entry, PROSE_GOAL) is False


@pytest.mark.asyncio
async def test_a_linked_table_is_not_navigation_chrome():
    """THE DEFECT. 1,646 links on IANA's root database made it 'chrome'."""
    served = await orch._better_source_fallback(
        _sdk(document_text=LINKED_TABLE),
        COUNT_GOAL,
        [],
        propose_source_url=_proposer("https://www.iana.org/domains/root/db"),
    )

    assert served is not None, "the page holding the answer was thrown away"
    assert served["args"]["url"] == "https://www.iana.org/domains/root/db"


@pytest.mark.asyncio
async def test_a_prose_page_with_links_survives_too():
    """The Cambridge shape, which a sibling mechanism already exists to
    protect -- the same predicate would have discarded it here."""
    served = await orch._better_source_fallback(
        _sdk(document_text=PROSE_PAGE),
        PROSE_GOAL,
        [],
        propose_source_url=_proposer("https://dictionary.cambridge.org/x"),
    )

    assert served is not None


@pytest.mark.asyncio
async def test_a_page_without_the_sought_values_is_still_refused():
    """The bar is not lowered: a page carrying none of the goal's value kinds
    is rejected exactly as before, so this cannot hand back any page at all."""
    barren = "About us\n" + "\n".join(
        f"[section {i}](https://example.com/{i}) our mission and values"
        for i in range(400)
    )

    served = await orch._better_source_fallback(
        _sdk(document_text=barren),
        "What was Apple's total net sales in dollars for the fiscal year?",
        [],
        propose_source_url=_proposer("https://example.com/about"),
    )

    assert served is None


@pytest.mark.asyncio
async def test_a_json_payload_is_still_graded_as_a_payload():
    """The structured rung is unchanged -- a JSON body is legitimately dense
    and carries no sentences, which is that predicate's whole case."""
    payload = {"units": {"USD": [{"fy": 2026, "val": 39890263441627.83}]}}

    served = await orch._better_source_fallback(
        _sdk(payload=payload),
        "What is the current total US national debt to the penny?",
        [],
        propose_source_url=_proposer("https://api.fiscaldata.treasury.gov/x"),
    )

    assert served is not None
    assert "39890263441627" in json.dumps(served["content"])


@pytest.mark.asyncio
async def test_nothing_fetched_is_still_nothing():
    served = await orch._better_source_fallback(
        _sdk(document_text=""),
        COUNT_GOAL,
        [],
        propose_source_url=_proposer("https://example.com/empty"),
    )

    assert served is None
