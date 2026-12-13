"""A site NAMED for the subject is the subject's own site, and outranks pages about it.

MEASURED on the three-project version goal, after per-subject discovery started
surfacing aggregators that a single query never reached:

    387146.0761  https://versionlog.com/python/            Python Latest Version
    387146.0761  https://releasebytes.com/python           Latest Python Releases
    387146.0761  https://versionlog.com/nodejs/            Node.js Latest Version
    387146.0761  https://www.python.org/downloads/latest/  Python Release 3.14.6
    387146.0761  https://devguide.python.org/versions/     Status of Python versions

Five candidates, ONE score, identical to four decimals -- `python.org` and a
third-party version tracker are indistinguishable to the ranker. The tie is
broken by `candidate_id`, a hash, so which source Hydra reads is effectively
arbitrary, and the aggregator won all three slots.

The goal said "Get each one from that project's own website". Hydra had no way
to honour that, and neither would "check the vendor's own docs", "according to
the manufacturer" or "what does the official site say" -- the whole class.

The signal is already in the goal and costs nothing to read: a host whose
registrable name carries one of the goal's OWN entities is that entity's site.
`python.org` for `python`, `nodejs.org` for `node.js`, `go.dev` for `go` --
whereas `versionlog.com` and `releasebytes.com` are named for what they do, not
for what the goal asked about.

Deliberately a TIE-BREAK, not an override: weighted below fit, data-kind and
trust, so a better-fitting or more trusted page still wins, and a goal naming no
entity that appears in any host leaves ranking exactly as it was.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime.target_resolver import (
    DestinationCandidate,
    _candidate_score,
    _rank,
    parse_goal,
)

R01 = (
    "what are the latest stable versions of Python, Node.js and Go right now? "
    "Get each one from that project's own website and tell me which site you "
    "read each from."
)


def _c(url: str, title: str = "", **over) -> DestinationCandidate:
    from hydra_aci.capabilities import TrustLevel
    from hydra_aci.side_effects import SideEffect

    base = dict(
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
    base.update(over)
    return DestinationCandidate(**base)


# -- the measured tie -------------------------------------------------------

OFFICIAL = _c("https://www.python.org/downloads/latest/", "Python Release Python 3.14.6")
AGGREGATOR = _c("https://versionlog.com/python/", "Python Latest Version - Support Life")


def test_the_projects_own_site_scores_higher_than_a_tracker():
    goal = parse_goal(R01)
    assert _candidate_score(OFFICIAL, goal) > _candidate_score(AGGREGATOR, goal), (
        "python.org and a third-party version tracker score identically, so "
        "which one Hydra reads is decided by a hash"
    )


def test_the_official_site_wins_the_rank():
    ranked = _rank((AGGREGATOR, OFFICIAL), parse_goal(R01))
    assert ranked[0].url == OFFICIAL.url


@pytest.mark.parametrize(
    "official,other",
    [
        ("https://nodejs.org/en/download", "https://versionlog.com/nodejs/"),
        ("https://go.dev/doc/devel/release", "https://versionlog.com/golang/"),
    ],
)
def test_it_holds_for_every_subject_of_the_goal(official, other):
    goal = parse_goal(R01)
    assert _candidate_score(_c(official), goal) > _candidate_score(_c(other), goal)


def test_it_generalises_beyond_software_projects():
    """The same rule serves "according to the manufacturer" and "what does the
    vendor's own site say" -- the entity is in the goal either way."""
    goal = parse_goal("what warranty does Bosch offer on this dishwasher")
    assert _candidate_score(_c("https://www.bosch-home.com/warranty"), goal) > (
        _candidate_score(_c("https://appliance-reviews.com/bosch-warranty"), goal)
    )


# -- it must not override a real signal -------------------------------------


def test_a_better_fitting_page_still_wins():
    """A tie-break must never outrank fit. `_fit_score` is weighted 1,000,000;
    this signal has to sit below it or it would drag an off-topic page off the
    subject's own domain to the top."""
    goal = parse_goal(R01)
    on_topic = _c(
        "https://versionlog.com/python/",
        "Python latest stable version releases and download",
    )
    off_topic_official = _c("https://www.python.org/jobs/", "Python Job Board")
    assert _candidate_score(on_topic, goal) > _candidate_score(off_topic_official, goal)


def test_a_more_trusted_candidate_still_wins():
    """Pinned as a WEIGHT ordering, because no pair of candidates can isolate it.

    Measured attempt, same title on both so only host and trust differ:

        356595.56  fit 0.0556  own False  versionlog.com/python/
        407151.11  fit 0.1111  own True   www.python.org/downloads/latest/

    `_fit_score` already reads the host, so a subject's own site scores higher
    fit *by construction* -- 55,556 apart here, which swamps a 25,000 trust step
    on its own. A constructed pair therefore tests fit, not this signal. What
    actually has to hold is the ordering of the weights, so that is what is
    asserted."""
    from hydra_aci.runtime.target_resolver import _OWN_SITE_WEIGHT, _TRUST_SCORE

    steps = sorted(_TRUST_SCORE.values())
    smallest_trust_step = 100_000.0 * min(
        b - a for a, b in zip(steps, steps[1:]) if b > a
    )
    assert _OWN_SITE_WEIGHT < smallest_trust_step, (
        f"being a subject's own site ({_OWN_SITE_WEIGHT}) outweighs a whole "
        f"trust level ({smallest_trust_step}), so it stops being a tie-break"
    )


def test_it_still_outweighs_the_signals_it_should():
    from hydra_aci.runtime.target_resolver import _OWN_SITE_WEIGHT

    assert _OWN_SITE_WEIGHT > 10_000.0, "must still decide between equal candidates"


def test_a_goal_naming_no_host_entity_is_unchanged():
    """No entity appears in any host, so every candidate gets the same nothing
    and the ranking is exactly what it was before this signal existed."""
    goal = parse_goal("what is the weather forecast for tomorrow")
    a, b = _c("https://example.com/a"), _c("https://other.example/b")
    assert _candidate_score(a, goal) == _candidate_score(b, goal)


def test_a_substring_host_is_not_the_subjects_site():
    """`django` contains `go`, `pythonista-blog` contains `python`. Same
    substring class as the keyword-table bugs already fixed -- matching loosely
    here would promote an unrelated site to "official"."""
    goal = parse_goal(R01)
    baseline = _candidate_score(_c("https://example.com/x"), goal)
    for host in ("https://djangoproject.com/x", "https://pythonista-blog.com/x"):
        assert _candidate_score(_c(host), goal) == baseline, host
