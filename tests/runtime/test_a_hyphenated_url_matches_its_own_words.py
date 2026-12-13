"""A slug-shaped URL never matched the words inside it.

`_TOKEN_RE` is ``[a-z0-9][a-z0-9._-]{2,}`` -- dots and hyphens are INSIDE a
token, not separators -- so tokenizing a real data-file URL gives::

    https://data.iana.org/TLD/tlds-alpha-by-domain.txt
      -> ['https', 'data.iana.org', 'tld', 'tlds-alpha-by-domain.txt']

The word "tlds" is never produced. So a goal asking "how many TLDs are there?"
scored `fit=0.000` against the one file that answers it -- and so did every
other candidate, leaving ranking with no signal at all.

This is not one site's problem. Slug-style paths are how the web names things,
so the same silence applies to `/debt-to-the-penny`, `/national-debt`,
`/world-population-by-country` and anything else built from hyphens. MEASURED on
the IANA set at HEAD:

    428571  fit=0.429  https://www.iana.org/domains/root/db
    428571  fit=0.429  https://www.iana.org/domains/root
         0  fit=0.000  https://data.iana.org/TLD/tlds-alpha-by-domain.txt   <- the data

The compound token is KEPT as well as split, so an exact match on a full
filename still scores; splitting only ever ADDS candidates' matches, and can
never remove one that used to be found.
"""
from __future__ import annotations

import time
from urllib.parse import urlsplit

from hydra_aci.runtime import target_resolver as tr


def _candidate(url: str, title: str = "") -> tr.DestinationCandidate:
    origin = "{0.scheme}://{0.netloc}".format(urlsplit(url))
    return tr.DestinationCandidate(
        schema_version="1",
        candidate_id=url,
        url=url,
        origin=origin,
        title=title,
        snippet="",
        source="public_discovery",
        trust=tr.TrustLevel.DISCOVERED,
        side_effect=tr.SideEffect.READ_ONLY,
        auth_available=False,
        capability_confidence=0.5,
        verifier_available=False,
        latency_estimate_ms=0.0,
        cost_estimate=None,
        retrieved_at=time.time(),
        provenance_digest="test",
        intent_tags=(),
    )


DATA_FILE = _candidate("https://data.iana.org/TLD/tlds-alpha-by-domain.txt")
LANDING = _candidate("https://www.iana.org/domains/root", "Root Zone Management")


def test_a_hyphenated_filename_matches_a_word_inside_it():
    parse = tr.parse_goal("How many TLDs are there?")

    assert tr._fit_score(DATA_FILE, parse) > 0.0, (
        "the file named tlds-alpha-by-domain.txt did not match the word 'tlds'"
    )


def test_the_data_file_outranks_a_page_that_shares_none_of_the_goals_words():
    parse = tr.parse_goal("How many TLDs are there?")

    assert tr._candidate_score(DATA_FILE, parse) > tr._candidate_score(LANDING, parse)


def test_a_dotted_hostname_still_matches_its_parts():
    """`data.iana.org` was one token, so a goal naming "iana" never matched the
    host that carries it."""
    parse = tr.parse_goal("Which iana file lists the root zone?")

    assert "iana" in tr._candidate_haystack(DATA_FILE)
    assert tr._fit_score(DATA_FILE, parse) > 0.0


def test_the_whole_compound_token_is_still_matchable():
    """Splitting must ADD, never replace: a goal quoting the full filename must
    still match it."""
    haystack = tr._candidate_haystack(DATA_FILE)

    assert "tlds-alpha-by-domain.txt" in haystack
    assert "tlds" in haystack


def test_the_authority_boost_fires_for_a_goal_naming_ONE_thing():
    """`_is_entitys_own_site` asked "what does this goal name?" through
    `_goal_subjects`, which answers a different question -- "does this goal need
    more than one search?" -- and so returns [] when exactly one thing is named.
    The boost was therefore inert on the common case, and only survived its own
    test because a parasite's hyphenated slug was invisible to the tokenizer.
    """
    goal = tr.parse_goal("what warranty does Bosch offer on this dishwasher")
    official = _candidate("https://www.bosch-home.com/warranty")
    parasite = _candidate("https://appliance-reviews.com/bosch-warranty")

    assert tr._is_entitys_own_site(official, goal) is True
    assert tr._is_entitys_own_site(parasite, goal) is False
    assert tr._candidate_score(official, goal) > tr._candidate_score(parasite, goal)


def test_a_multi_subject_goal_still_gets_its_separate_searches():
    """`_goal_subjects` keeps its own contract exactly -- it is now `_goal_names`
    plus the >1 rule, not a different list."""
    from hydra_aci.runtime.search_backends import _goal_names, _goal_subjects

    multi = tr.parse_goal("the latest stable versions of Python, Node.js and Go")
    single = tr.parse_goal("what warranty does Bosch offer on this dishwasher")

    assert _goal_subjects(multi) == _goal_names(multi)
    assert len(_goal_subjects(multi)) > 1
    assert _goal_subjects(single) == []
    assert _goal_names(single) == ["Bosch"]


def test_a_data_host_is_recognised_as_a_primary_source():
    """`/data/` and `/api/` were listed as PATHS but their host forms were not,
    so `data.iana.org/...` -- a publisher pointing at its own machine-readable
    copy -- carried no evidence of carrying data."""
    parse = tr.parse_goal("How many TLDs are there?")

    assert tr._primary_source_fit(DATA_FILE, parse) == 1.0


def test_a_data_host_is_matched_as_a_label_not_a_substring():
    """`data.` as plain text also matches `fiscaldata.treasury.gov`, which would
    make every explainer on that host "data-bearing" and inverts the exact case
    `_primary_source_fit` was built for. MEASURED: the OB10 explainer flipped
    from -1.0 to +1.0 and beat its own dataset."""
    parse = tr.parse_goal(
        "What is the current total U.S. national debt, according to the "
        "U.S. Treasury's own official published figure?"
    )
    explainer = _candidate(
        "https://fiscaldata.treasury.gov/americas-finance-guide/national-debt/",
        "Understanding the National Debt | U.S. Treasury Fiscal Data",
    )

    assert tr._primary_source_fit(explainer, parse) == -1.0


def test_short_fragments_are_not_admitted():
    """`_TOKEN_RE`'s three-character floor exists to keep "of"/"in"/"is" out of
    the entity set; splitting must not smuggle two-letter noise back in."""
    haystack = tr._candidate_haystack(_candidate("https://x.example/a-b-cd-eee"))

    assert "eee" in haystack
    assert "cd" not in haystack
    assert "b" not in haystack
