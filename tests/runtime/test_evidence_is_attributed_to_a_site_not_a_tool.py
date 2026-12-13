"""Evidence from a mounted tool belongs to the SITE, not to the tool that read it.

MEASURED live on the three-project version goal, whose last clause is "tell me
which site you read each from":

    Python:   Python 3.14.6 from www.python.org
    Node.js:  v26.6.0 (Current) from nodejs.org
    Go:       go1.26.0 from direct_fetch_data

`direct_fetch_data` is a tool name. It tells a reader nothing about where the
number came from, cannot be checked, and is not a site -- so the one part of the
goal that asked for attribution is unanswerable for that source.

The cause: `_evidence_source_label` reads the host out of `args["url"]`, and a
MOUNTED tool has no url argument -- the url is the mount's, established once when
the session was opened, not repeated on each call. Every read_web_page call
carries its url and is labelled correctly; every direct_fetch_data call falls
through to `str(entry["tool"])`.

The run always knows the site -- it is the page the sub-run mounted -- so the
sub-run STAMPS it on every entry that has no url of its own, at its own boundary,
where the answer is certain.

The first attempt inferred it instead, from the nearest url-bearing entry in the
history, and that is recorded here because it failed live in a way worth keeping:

    Python:   "Python 3.14.6"       from www.python.org
    Node.js:  "v24.19.0 Latest LTS" from www.python.org
    Go:       "go1.26.0"            from www.python.org

A fan-out CONCATENATES its sub-runs into one history, so "the entry before this
one" routinely belongs to a different sub-run and a different site. Adjacency
carries no meaning across that boundary, and inferring across it attributed all
three sources to whichever ran first -- worse than the tool name it replaced,
because it is confidently wrong rather than merely unhelpful.

The tool name remains the last resort, for an entry that was never stamped.

Host only, never the full url: `_answer_grounded_in_evidence` rebuilds the
evidence text without these labels and rejects an answer asserting any >=2-digit
number absent from it, so a label carrying `:8080` or `/p/12345` would make a
correct, properly-cited answer ungroundable. That constraint is why this returns
a host and not something more informative.
"""
from __future__ import annotations

from hydra_aci.runtime.orchestrator import (
    _collect_synthesis_evidence,
    _evidence_source_label,
    _stamp_source_host,
)


def _read(url: str, content: str) -> dict:
    return {
        "tool": "read_web_page",
        "args": {"url": url},
        "status": "success",
        "content": content,
    }


def _mounted(content: str) -> dict:
    """A mounted-tool read: no url argument, because the mount holds it."""
    return {
        "tool": "direct_fetch_data",
        "args": {"query": "latest stable version"},
        "status": "success",
        "content": content,
    }


# -- the label itself -------------------------------------------------------


def test_a_url_bearing_entry_is_unchanged():
    assert _evidence_source_label(_read("https://go.dev/dl/", "x")) == "go.dev"


def test_a_mounted_read_takes_the_runs_host():
    entry = _mounted("go1.26.5")
    _stamp_source_host({"results": [entry]}, "https://go.dev/doc/devel/release")
    assert _evidence_source_label(entry) == "go.dev"


def test_the_tool_name_is_the_last_resort():
    """A run that genuinely never touched a url has nothing better to say."""
    assert _evidence_source_label(_mounted("x")) == "direct_fetch_data"


def test_a_full_url_is_never_used_as_a_label():
    label = _evidence_source_label(_read("https://go.dev:8443/dl/?v=1#x", "x"))
    assert label == "go.dev", (
        "a label carrying a port or path puts digits in front of the composer "
        "that the grounding check can never match"
    )


# -- through the collector, which is what synthesis actually sees ------------


def test_the_live_shape_attributes_to_the_site():
    """The measured Go sub-run: a mounted read first, then explicit reads."""
    result = {
        "results": [
            _mounted("go1.26.0 (released 2026-02-10)"),
            _read("https://go.dev/", "The Go Programming Language"),
            _read("https://go.dev/dl/", "go1.26.5"),
        ]
    }
    _stamp_source_host(result, "https://go.dev/doc/devel/release")
    labels = [label for label, _ in _collect_synthesis_evidence(result["results"])]
    assert "direct_fetch_data" not in labels, (
        f"a tool name reached the composer as a source: {labels}"
    )
    assert labels and all(label == "go.dev" for label in labels), labels


def test_a_sub_runs_stamp_never_crosses_into_another():
    """THE live regression. A fan-out concatenates its sub-runs, so inferring a
    host from the preceding entry attributed all three sources to whichever ran
    first. Each sub-run stamps its own entries before the merge, so the merged
    history carries three different sites."""
    python_run = {"results": [_read("https://www.python.org/downloads/", "Python 3.14.6")]}
    node_run = {"results": [_mounted("v24.19.0 Latest LTS")]}
    go_run = {"results": [_mounted("go1.26.5")]}
    _stamp_source_host(python_run, "https://www.python.org/downloads/")
    _stamp_source_host(node_run, "https://nodejs.org/en/download")
    _stamp_source_host(go_run, "https://go.dev/doc/devel/release")

    merged = python_run["results"] + node_run["results"] + go_run["results"]
    labels = [label for label, _ in _collect_synthesis_evidence(merged)]
    assert labels == ["www.python.org", "nodejs.org", "go.dev"], (
        f"a sub-run's site leaked onto another sub-run's evidence: {labels}"
    )


def test_a_read_that_names_its_own_url_is_not_overwritten():
    """A sub-run may navigate away from its mount; that read keeps its own site."""
    result = {"results": [_read("https://example.com/elsewhere", "x")]}
    _stamp_source_host(result, "https://go.dev/doc/devel/release")
    assert result["results"][0].get("source_host") is None
    assert _evidence_source_label(result["results"][0]) == "example.com"


def test_a_history_with_no_urls_at_all_still_composes():
    history = [_mounted("go1.26.5")]
    parts = _collect_synthesis_evidence(history)
    assert parts, "evidence must never be dropped for want of a label"
