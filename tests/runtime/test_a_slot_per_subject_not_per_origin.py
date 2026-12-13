"""When a goal names several subjects, each slot must buy a different SUBJECT.

The last link in the chain that kept the three-project version goal answering for
two projects. Three fixes had already landed above it:

  1. `Go` is two characters and the entity tokenizer required three, so it was
     invisible to discovery  -- fixed;
  2. ONE query built from the whole goal returns what the goal is mostly about,
     so the minority subject won nothing -- fixed by searching per subject;
  3. the fan-out allocated one slot per SITE, so two hosts of python.org took
     two of three slots -- fixed.

And the answer still covered two projects. MEASURED, after all three:

    discovered 10:  versionlog.com/python, versionlog.com/nodejs,
                    versionlog.com/golang, releasebytes.com/python,
                    nodejs.org/en/blog/release, python.org/downloads/latest, ...
    _select_multi:  devguide.python.org | nodejs.org | www.python.org

The per-subject results are pooled, then re-ranked GLOBALLY and deduped by
ORIGIN -- and both steps are subject-blind, so the crowding the per-subject
split had just removed was put straight back one function later. Two Python, one
Node, no Go: the same three destinations as before any of this work.

Origin is the wrong key for a multi-subject goal in both directions:

  * `devguide.python.org` and `www.python.org` are different ORIGINS and the
    same subject -- they should share one slot, and today take two;
  * `versionlog.com/python` and `versionlog.com/golang` are the same ORIGIN and
    different subjects -- they should take two, and today share one.

Only the subject separates those cases. Ranking still decides WHICH page wins a
subject's slot, so the project's own site keeps beating an aggregator; the
subject decides only how many slots each subject may hold. A goal naming one
subject has no subjects to spread across and keeps the origin rule exactly.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime.target_resolver import (
    DestinationCandidate,
    _candidate_subject,
    _select_multi,
)

R01_SUBJECTS = ("Python", "Node.js", "Go")


def _c(url: str, title: str = "") -> DestinationCandidate:
    from hydra_aci.capabilities import TrustLevel
    from hydra_aci.side_effects import SideEffect

    return DestinationCandidate(
        schema_version="1",
        candidate_id=url,
        url=url,
        origin="https://" + url.split("//", 1)[-1].split("/", 1)[0],
        title=title or url,
        snippet="",
        source="public_discovery",
        trust=TrustLevel.DISCOVERED,
        side_effect=SideEffect.READ_ONLY,
        auth_available=False,
        capability_confidence=0.4,
        verifier_available=False,
        latency_estimate_ms=0.0,
        cost_estimate=None,
        retrieved_at=1.0,
        provenance_digest="sha256:test",
    )


# -- the measured live pool -------------------------------------------------

MEASURED = (
    _c("https://devguide.python.org/versions/", "Status of Python versions"),
    _c("https://nodejs.org/en/download", "Node.js downloads"),
    _c("https://www.python.org/downloads/", "Python downloads"),
    _c("https://versionlog.com/golang/", "Go release history"),
)


def test_two_hosts_of_one_subject_do_not_take_two_slots():
    urls = [c.url for c in _select_multi(MEASURED, subjects=R01_SUBJECTS)]
    pythons = [u for u in urls if "python.org" in u]
    assert len(pythons) == 1, (
        f"two of three slots went to Python, so Go never ran: {urls}"
    )


def test_the_minority_subject_gets_a_slot():
    urls = [c.url for c in _select_multi(MEASURED, subjects=R01_SUBJECTS)]
    assert any("golang" in u or "go.dev" in u for u in urls), (
        f"no destination resolved for Go, so it could never be answered: {urls}"
    )


def test_every_named_subject_is_represented():
    urls = " ".join(c.url for c in _select_multi(MEASURED, subjects=R01_SUBJECTS))
    assert "python" in urls and "nodejs" in urls
    assert "golang" in urls or "go.dev" in urls


def test_rank_still_picks_which_page_wins_a_subjects_slot():
    """The goal asks for "that project's own website". Subject allocation must
    not promote an aggregator over the better-ranked official page -- it decides
    HOW MANY slots a subject holds, never WHICH page fills one."""
    pool = (
        _c("https://www.python.org/downloads/", "Python downloads"),
        _c("https://versionlog.com/python/", "Python versions"),
        _c("https://nodejs.org/en/download", "Node.js downloads"),
    )
    urls = [c.url for c in _select_multi(pool, subjects=R01_SUBJECTS)]
    assert urls[0] == "https://www.python.org/downloads/", (
        f"the aggregator took the official page's slot: {urls}"
    )


def test_same_origin_different_subjects_take_two_slots():
    """The other direction: one aggregator covering three subjects is three
    useful sources, and origin-dedup calls it one."""
    pool = (
        _c("https://versionlog.com/python/", "Python versions"),
        _c("https://versionlog.com/golang/", "Go versions"),
    )
    urls = [c.url for c in _select_multi(pool, subjects=R01_SUBJECTS)]
    assert len(urls) == 2, f"two subjects on one host collapsed to one slot: {urls}"


# -- the single-subject path is untouched -----------------------------------


def test_no_subjects_means_the_origin_rule_exactly():
    pool = (
        _c("https://a.example.com/x"),
        _c("https://a.example.com/y"),
        _c("https://b.example.com/z"),
    )
    assert [c.url for c in _select_multi(pool)] == [
        "https://a.example.com/x",
        "https://b.example.com/z",
    ]


def test_the_cap_still_holds():
    pool = tuple(_c(f"https://s{i}.example.com/p") for i in range(6))
    assert len(_select_multi(pool, subjects=R01_SUBJECTS)) == 3


def test_a_candidate_matching_no_subject_still_gets_a_slot():
    """A general source (a news page, a comparison table) belongs to no single
    subject and must not be dropped -- it falls back to the origin rule."""
    pool = (
        _c("https://www.python.org/downloads/"),
        _c("https://example.com/all-language-releases"),
    )
    urls = [c.url for c in _select_multi(pool, subjects=R01_SUBJECTS)]
    assert "https://example.com/all-language-releases" in urls


# -- subject attribution ----------------------------------------------------


@pytest.mark.parametrize(
    "url,title,expected",
    [
        ("https://www.python.org/downloads/", "", "python"),
        ("https://devguide.python.org/versions/", "", "python"),
        ("https://versionlog.com/golang/", "", "go"),
        ("https://go.dev/doc/devel/release", "", "go"),
        ("https://nodejs.org/en/download", "", "node.js"),
        ("https://example.com/x", "Go release history", "go"),
    ],
)
def test_a_candidate_is_attributed_to_its_subject(url, title, expected):
    assert _candidate_subject(_c(url, title), R01_SUBJECTS) == expected


def test_an_unrelated_candidate_is_attributed_to_nothing():
    assert _candidate_subject(_c("https://example.com/news"), R01_SUBJECTS) is None


def test_a_two_letter_subject_does_not_match_any_substring():
    """`go` inside `google`, `django` or `logo` would attribute half the web to
    Go. The same substring class as the three keyword-table bugs already fixed:
    `compare` not matching `comparison`, `order` inside `author order`,
    `version` inside `conversion`."""
    for url in (
        "https://google.com/search",
        "https://djangoproject.com/download/",
        "https://example.com/logo.png",
    ):
        assert _candidate_subject(_c(url), R01_SUBJECTS) != "go", url
