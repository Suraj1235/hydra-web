"""Re-reading a page must not buy it a bigger share of the answer.

LIVE (2026-08-03), capability axis R01 -- goal names THREE projects and asks for
each from its own website. Resolution was correct and all three were fetched:

    proactive multi-source read: fetching https://devguide.python.org/versions/
    proactive multi-source read: fetching https://go.dev/doc/devel/release

...and the URLs actually read were:

    nodejs.org/en/download/current
    devguide.python.org/versions/
    nodejs.org/en/download/current      <- again
    nodejs.org/en/download/current      <- again
    nodejs.org/en/about/partners

The answer covered PYTHON only. Not a retrieval failure -- a composition one.

`_collect_synthesis_evidence` returns one block per successful history entry, and
`_fit_evidence_window` then divides the prompt window fairly BETWEEN BLOCKS. So a
page read three times takes three shares while each other source takes one, and
the sources that actually carry the missing facts get squeezed into a fraction of
the window they would otherwise have had.

This is general: any run where the driver re-reads one page -- which the guards
exist precisely because drivers do -- silently reweights the evidence toward the
page it got stuck on. Fair sharing between SOURCES is the intent; fair sharing
between ENTRIES is what was implemented.
"""
from __future__ import annotations

import importlib

orch = importlib.import_module("hydra_aci.runtime.orchestrator")


def _read(url: str, text: str) -> dict:
    return {
        "tool": "read_web_page",
        "success": True,
        "args": {"url": url},
        "output": {"data": text},
    }


NODE = "https://nodejs.org/en/download/current"
PY = "https://devguide.python.org/versions/"
GO = "https://go.dev/doc/devel/release"


def test_a_repeated_read_contributes_one_block_not_three():
    history = [
        _read(NODE, "Node.js v26.5.1 current"),
        _read(PY, "Python 3.14.6 is the latest"),
        _read(NODE, "Node.js v26.5.1 current"),
        _read(NODE, "Node.js v26.5.1 current"),
        _read(GO, "go1.25.3 is the latest Go release"),
    ]

    parts = orch._collect_synthesis_evidence(history)
    sources = [source for source, _text in parts]

    assert len(parts) == 3, (
        f"one page read three times produced {len(parts)} evidence blocks, so it "
        f"takes {len(parts) - 2} extra shares of the prompt window: {sources}"
    )
    assert len({s for s in sources}) == 3


def test_every_distinct_source_survives():
    history = [
        _read(NODE, "Node.js v26.5.1 current"),
        _read(PY, "Python 3.14.6 is the latest"),
        _read(NODE, "Node.js v26.5.1 current"),
        _read(GO, "go1.25.3 is the latest Go release"),
    ]

    joined = " ".join(text for _s, text in orch._collect_synthesis_evidence(history))
    for needed in ("26.5.1", "3.14.6", "1.25.3"):
        assert needed in joined, f"{needed} was dropped from the evidence"


def test_the_longer_read_of_a_source_is_the_one_kept():
    """A second read may have been made with a better query -- keep the richer one."""
    history = [
        _read(NODE, "Node.js"),
        _read(NODE, "Node.js v26.5.1 current, released 2026-07-30"),
    ]

    parts = orch._collect_synthesis_evidence(history)
    assert len(parts) == 1
    assert "26.5.1" in parts[0][1]


def test_sources_keep_their_first_seen_order():
    history = [_read(PY, "python"), _read(GO, "go"), _read(PY, "python again")]
    sources = [s for s, _t in orch._collect_synthesis_evidence(history)]
    assert sources == [sources[0], sources[1]]
    assert len(sources) == 2


def test_entries_without_a_url_are_not_collapsed_together():
    """Two different tools with no url must stay two blocks, not merge into one."""
    history = [
        {"tool": "direct_fetch_data", "success": True, "output": {"data": "alpha"}},
        {"tool": "static_data_query", "success": True, "output": {"data": "beta"}},
    ]
    parts = orch._collect_synthesis_evidence(history)
    joined = " ".join(t for _s, t in parts)
    assert "alpha" in joined and "beta" in joined
