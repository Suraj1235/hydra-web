"""A file's RENDERED page is not the file; fetch the raw one.

MEASURED on R14 across three baseline passes -- "the very first version of Flask
ever released, and on what date, from the project's own repository history":

    status=completed  steps=27   (all three passes, identical shape)
    answer: "GitHub  GitHub\\n\\n[Skip to content ](https://github.com/pallets/
             flask/blob/main/CHANGES.rst#start-of-content)\\n\\n## Navigation Menu
             Toggle navigation Toggle navigation\\n\\nToggle navigation
             Homepage  [](ht..."

The better-source fallback did its job and named the changelog. It then fetched
`github.com/pallets/flask/blob/main/CHANGES.rst` -- the page that RENDERS the
file, which is a JavaScript shell whose navigation chrome is all that arrives
server-side. The file's actual bytes live at
`raw.githubusercontent.com/pallets/flask/main/CHANGES.rst` (73,507 chars,
carrying both "0.1" and "2010", measured).

Two defects, both fixed here:

1. The proposer is ASKED to prefer a raw url and does not reliably do so. Asking
   is not a mechanism. A blob url has a purely mechanical raw equivalent, so it
   is rewritten rather than requested -- for github, gitlab and bitbucket, whose
   rendered-file url shapes are stable and documented.

2. The payload check accepted the chrome. `_api_payload_answers` asks only
   whether a value of the sought KIND appears anywhere, and 200KB of github
   navigation contains something version-shaped and something year-shaped. The
   same "a page dump is not an answer" rule `_run_came_back_empty` already
   applies to answers now applies here, so the fallback cannot swap one dump for
   another and call it a fix.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime import orchestrator as orch

GOAL = "What was the very first version of Flask ever released, and on what date?"


# -- rewriting the rendered view to the file --------------------------------


@pytest.mark.parametrize(
    "rendered,raw",
    [
        (
            "https://github.com/pallets/flask/blob/main/CHANGES.rst",
            "https://raw.githubusercontent.com/pallets/flask/main/CHANGES.rst",
        ),
        (
            "https://github.com/psf/requests/blob/v2.31.0/HISTORY.md",
            "https://raw.githubusercontent.com/psf/requests/v2.31.0/HISTORY.md",
        ),
        (
            "https://github.com/a/b/blob/main/docs/deep/path/NEWS.txt",
            "https://raw.githubusercontent.com/a/b/main/docs/deep/path/NEWS.txt",
        ),
        (
            "https://gitlab.com/group/proj/-/blob/main/CHANGELOG.md",
            "https://gitlab.com/group/proj/-/raw/main/CHANGELOG.md",
        ),
        (
            "https://bitbucket.org/team/repo/src/main/CHANGES.md",
            "https://bitbucket.org/team/repo/raw/main/CHANGES.md",
        ),
    ],
)
def test_a_rendered_file_view_becomes_its_raw_url(rendered, raw):
    assert orch._raw_file_url(rendered) == raw


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/pallets/flask/releases",
        "https://github.com/pallets/flask",
        "https://raw.githubusercontent.com/pallets/flask/main/CHANGES.rst",
        "https://example.com/blob/main/thing",  # not a known forge
        "https://docs.python.org/3/library/re.html",
    ],
)
def test_everything_else_is_left_exactly_as_it_is(url):
    """A listing page, a repo root, an already-raw url and an unknown host must
    pass through untouched -- rewriting a url that has no raw equivalent would
    invent a 404."""
    assert orch._raw_file_url(url) == url


def test_a_malformed_url_is_not_rewritten():
    for junk in ("", "not a url", "https://", "github.com/blob"):
        assert orch._raw_file_url(junk) == junk


# -- a dump is not a payload either -----------------------------------------


def test_navigation_chrome_is_refused_as_a_payload():
    """MEASURED: 200KB of github navigation contains something version-shaped and
    something year-shaped, so a kind-presence check alone accepts it. The
    fallback must not swap one dump for another and call it an answer."""
    chrome = (
        "GitHub  GitHub\n\n[Skip to content ](https://github.com/pallets/flask/"
        "blob/main/CHANGES.rst#start-of-content)\n\n## Navigation Menu Toggle "
        "navigation\n\nHomepage  Flask 3.1.2  2024\n"
    ) * 30
    assert not orch._api_payload_answers(chrome, GOAL)


def test_the_real_changelog_is_accepted():
    changelog = (
        "Version 0.1\n-----------\n\nReleased 2010-04-16\n\n"
        "First public release of Flask.\n"
    )
    assert orch._api_payload_answers(changelog, GOAL)


def test_a_compact_json_api_payload_is_still_accepted():
    """The wall fallback's case must not be broken by the dump rule -- a JSON
    body is legitimately dense and carries no prose."""
    assert orch._api_payload_answers(
        {"items": [{"count": 2219381, "name": "python"}]},
        "How many questions are tagged python? Exact count.",
    )
