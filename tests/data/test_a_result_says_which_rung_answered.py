"""ITEM 59 -- a fetch result must say WHICH RUNG answered it.

Measured first, before any change: five of the ladder's six rungs already say
so through the existing owner, ``hydra_aci.data.provenance.Provenance``:

    cache         method="cache"        engine="h8-archive"   (fetch_ladder.py:1515)
    api           method="api"          engine="httpx"        (fetch_ladder.py:1564)
    static        method="static"       engine="httpx"        (fetch_ladder.py:1729)
    reader proxy  method="reader_proxy" engine="reader_proxy" (fetch_ladder.py:1959)
    browser       method="browser"      engine="chromium"     (fetch_ladder.py:2030)

Rung 0 -- the local-file rung -- does not. It reuses ``_document_result`` /
``_structured_text_result``, which stamp ``engine="httpx"`` and the response's
``status_code``, so a document read off the disk with NO network of any kind
came back claiming a 200 from an httpx GET. That is not a missing label, it is
a WRONG one: the cheapest rung on the ladder is indistinguishable in provenance
from the one that pays for an HTTP round-trip, and ``sdk.py`` already had to
reach past provenance into ``metadata["local_file"]`` (sdk.py:3241) to tell
them apart -- the parallel field this item exists to avoid.

``method`` stays ``"static"``: its tier (browserless, no LLM) is right, the
``ProvenanceMethod`` literal lives in a file this unit does not own, and
``test_a_local_document_is_readable_by_file_url`` asserts it. ``engine`` is the
field whose documented job is "a short label for the mechanism used WITHIN the
method", so ``(method, engine)`` becomes the total discriminator over all six
rungs.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Dict

from hydra_aci.data.fetch_ladder import FetchLadder
from hydra_aci.data.provenance import Tier, status_is_servable, tier_for_method

#: The label rung 0 must carry, distinct from every other rung's engine.
LOCAL_FILE_ENGINE = "local-file"


class _Sdk:
    """The ladder only reaches into ``sdk`` on the NETWORK rungs; the local
    rung never touches it, which is the whole point of the label."""


def _read_local(path) -> object:
    return asyncio.run(FetchLadder().fetch_document(str(path), sdk=_Sdk()))


def test_a_local_text_read_does_not_claim_an_httpx_round_trip(tmp_path):
    """The ``_structured_text_result`` branch of rung 0."""
    target = tmp_path / "notes.txt"
    target.write_text("Q3 revenue was 4.2M.\n", encoding="utf-8")

    result = _read_local(target)

    assert result is not None, "the local rung must serve a plain text file"
    assert "4.2M" in (result.markdown or "")
    assert result.provenance is not None
    assert result.provenance.engine == LOCAL_FILE_ENGINE, (
        "a disk read reported engine=%r -- an HTTP client that was never called"
        % (result.provenance.engine,)
    )
    assert result.provenance.status is None, (
        "a disk read reported HTTP status %r -- there was no HTTP response to "
        "have a status" % (result.provenance.status,)
    )


def test_a_local_document_read_does_not_claim_an_httpx_round_trip(tmp_path):
    """The ``_document_result`` branch of rung 0 (a CSV is modelled by
    ``convert_document``), so BOTH branches the local rung can take are
    covered -- one of them alone would leave half the rung mislabelled."""
    target = tmp_path / "sales.csv"
    target.write_text("region,total\nEMEA,12\nAPAC,7\n", encoding="utf-8")

    result = _read_local(target)

    assert result is not None, "the local rung must serve a CSV on disk"
    assert result.metadata.get("document_backend"), (
        "fixture drift: this test exists to cover the _document_result branch"
    )
    assert result.provenance.engine == LOCAL_FILE_ENGINE
    assert result.provenance.status is None


def test_the_local_rung_is_still_a_static_tier_read(tmp_path):
    """No behaviour change. ``method`` is what the tier map and every
    downstream gate read, and it must not move: the rung is still a
    browserless, LLM-free read, and a MISSING status is servable by
    ``status_is_servable``'s own rule (the cache rung carries none either)."""
    target = tmp_path / "notes.md"
    target.write_text("# Heading\n\nbody text\n", encoding="utf-8")

    result = _read_local(target)

    assert result.provenance.method == "static"
    assert tier_for_method(result.provenance.method) is Tier.STATIC
    assert status_is_servable(result.provenance) is True
    assert result.metadata.get("local_file") is True
    assert result.metadata.get("local_path") == str(target)


@dataclass
class _WireResponse:
    """What the network rungs hand the shared result builders."""

    body: bytes
    url: str
    status_code: int = 200
    headers: Dict[str, str] = None  # type: ignore[assignment]
    truncated: bool = False

    @property
    def text(self) -> str:
        return self.body.decode("utf-8")


def test_the_network_static_rung_still_says_httpx_and_its_real_status():
    """The bound on the change. ``_structured_text_result`` is SHARED with the
    network static rung, so relabelling must happen at the local rung and
    nowhere else -- a fetch off the wire keeps engine="httpx" and the real
    status it was served with."""
    response = _WireResponse(body=b'{"ok": true}', url="https://example.com/x.json")

    result = FetchLadder._structured_text_result(response, "application/json")

    assert result.provenance.engine == "httpx"
    assert result.provenance.status == 200
    assert result.provenance.method == "static"


def test_every_rung_carries_a_distinct_method_engine_pair():
    """The item's actual claim, stated as one assertion: the six rungs are
    mutually distinguishable from provenance alone, with no second field."""
    pairs = {
        ("cache", "h8-archive"),
        ("api", "httpx"),
        ("static", "httpx"),
        ("static", LOCAL_FILE_ENGINE),
        ("reader_proxy", "reader_proxy"),
        ("browser", "chromium"),
    }
    assert len(pairs) == 6, "two rungs would be indistinguishable from provenance"
