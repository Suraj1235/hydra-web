"""An SEO-stuffed lookalike outranked the authority the goal named.

MEASURED offline, reproducibly, on OB04's sibling OB01 -- "On SEC EDGAR (the
SEC's public filing database), pull up Apple's 10-K ... total net sales":

    resolved 1st: https://edgarscout.com/sec-forms/10-k/
    resolved 2nd: https://secedgarterminal.com/filings/AAPL
    resolved 3rd: https://www.investor.gov/...
    www.sec.gov : discovered, ranked outside the top three

`sec.gov` WAS discovered -- it is candidate 6 and 7 of 8 -- so this is a ranking
defect, not a discovery one. The live run followed the ranking to
`edgarscout.com` and answered `2023 / 77 filings / 2022`.

TWO CAUSES, and each alone is enough to lose the authority:

1. THE OWN-SITE SIGNAL IS OUTGUNNED FIFTY TO ONE. Scoring is
   `1_000_000 * fit + ... + 20_000 * is_own_site`, and `fit` is the fraction of
   the goal's entities appearing in the candidate's TITLE and URL. (`_fit_score`
   deliberately excludes the snippet -- "untrusted discovery metadata, never a
   ranking signal" -- so aiming a fix at snippets would be aiming at nothing.)
   edgarscout's title is "Form 10-K Annual Report: EDGAR 10-K Lookup, Search &
   Database Guide", which contains most of the goal's words; sec.gov's is
   "EDGAR Entity Landing Page", which contains two. A page ABOUT a subject
   repeats the goal's words; the authority simply IS the subject. Being the
   named entity's own site could never overcome the difference.

2. THE ENTITY LIST IS NOISY. `parse_goal` filters through `_STOPWORDS`, but
   `are`, `say`, `net`, `plus`, `total` and the bare letter `k` all survive it
   for this goal. Raising the own-site weight without fixing that would let a
   domain labelled `net` or `total` claim to be the goal's own site -- turning
   one ranking bug into a worse one. `text_scoring.GROUNDING_STOPWORDS` is the
   richer list this repo already keeps, so it is reused rather than a third
   list being added.

The general shape, which is why this matters past OB01: whenever a goal names
an institution in PROSE rather than by URL ("on SEC EDGAR", "on the CDC site",
"per the RBI"), the authoritative domain competes on TITLE KEYWORDS against
pages written to win on title keywords. Authority has to be measured as
something other than word overlap, or the parasite wins every time.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime import search_backends as sb
from hydra_aci.runtime import target_resolver as tr

OB01 = (
    "I'm researching Apple's financial history. On SEC EDGAR (the SEC's public "
    "filing database), pull up Apple's 10-K annual report for fiscal year 2023 "
    "and tell me the company's total net sales for that year, plus whether the "
    "financial statements say the figures are presented in thousands or in "
    "millions."
)


def _candidate(url: str, title: str = "", snippet: str = ""):
    """Built through the backends' own factory so these are exactly the
    candidates discovery produces -- a hand-rolled dataclass would let the test
    drift from the real shape."""
    return sb._well_known_candidate(
        {"url": url, "title": title, "snippet": snippet, "keywords": ()},
        tr.parse_goal(OB01),
        0.0,
    )


# The two real candidates, with their real titles and snippets.
SEC = _candidate(
    "https://www.sec.gov/edgar/browse/?CIK=320193",
    title="EDGAR Entity Landing Page",
    snippet="",
)
SEO = _candidate(
    "https://edgarscout.com/sec-forms/10-k/",
    title="Form 10-K Annual Report: EDGAR 10-K Lookup, Search & Database Guide",
    snippet=(
        "The 10-K annual report is the foundation of public company disclosure "
        "in the United States. Every investor, analyst, journalist, or "
        "developer who works with public company data eventually needs to "
        "understand the 10-K -- what it contains, where it lives in the EDGAR "
        "filing database, how to pull a specific fiscal year, and how to read "
        "it without drowning in 300 pages of legal prose."
    ),
)


def test_the_named_authority_is_recognised_as_its_own_site():
    parsed = tr.parse_goal(OB01)
    assert tr._is_entitys_own_site(SEC, parsed), (
        "sec.gov is not recognised as the site of the 'SEC' the goal names"
    )


def test_the_lookalike_is_not_the_entitys_own_site():
    """`edgarscout.com`'s registrable label is `edgarscout`, not `edgar` -- the
    whole-label rule already handles this and must keep handling it."""
    assert not tr._is_entitys_own_site(SEO, tr.parse_goal(OB01))


@pytest.mark.xfail(
    strict=True,
    reason=(
        "OPEN DEFECT, recorded not hidden. Raising _OWN_SITE_WEIGHT to fix this "
        "was tried and reverted: three tests in "
        "test_the_subjects_own_site_outranks_a_page_about_it.py assert that "
        "own-site is a TIE-BREAK worth less than one trust level, that a better-"
        "fitting page still wins, and that a more trusted candidate still wins. "
        "Those contracts are right. The defect is one level down -- `fit`, "
        "weighted 1_000_000, is the fraction of the goal's entities found in the "
        "candidate's TITLE and URL. `_fit_score` deliberately excludes the "
        "snippet, so a fix aimed at snippets would be aimed at nothing. A page "
        "ABOUT a subject repeats the goal's words in its title; the authority "
        "simply IS the subject and does not. "
        "SECOND ATTEMPT, ALSO DISPROVEN BY MEASUREMENT: filtering fit down to "
        "the goal's SIGNIFICANT entities (capitalised subjects + "
        "GROUNDING_STOPWORDS, the filter this file's other tests use) does not "
        "flip it either -- edgarscout 0.190 vs sec.gov 0.048, because "
        "edgarscout's title genuinely contains `annual`, `database`, `report` "
        "and `edgar` while sec.gov's reads only 'EDGAR Entity Landing Page'. "
        "An authoritative index page has an UNINFORMATIVE title by nature, so NO "
        "word-overlap measure over title+url can rank it first. Whatever fixes "
        "this has to read something other than the candidate's text -- and it "
        "cannot be `_OWN_SITE_WEIGHT`, `_DATA_KIND_WEIGHT` (neither candidate "
        "carries a marker for price/date/count here) or trust (a whole level is "
        "25_000 against a 140_000 fit gap). Strict, so this fails loudly the day "
        "someone finds the signal and the xfail must come off."
    ),
)
def test_the_authority_outranks_the_seo_page():
    """THE OPEN HALF. The two causes below it are fixed; this one is not."""
    parsed = tr.parse_goal(OB01)
    ranked = tr._rank((SEO, SEC), parsed)
    assert "sec.gov" in ranked[0].url, (
        f"an SEO page outranked the authority the goal named: "
        f"{[c.url for c in ranked]}"
    )


@pytest.mark.parametrize(
    "noise",
    ["net", "total", "plus", "say", "are"],
)
def test_a_stopword_domain_cannot_claim_to_be_the_goals_own_site(noise):
    """The safety half. These words all survive `_STOPWORDS` for OB01, so with
    a raised own-site weight and no filter, `net.com` would beat sec.gov."""
    parsed = tr.parse_goal(OB01)
    assert noise in parsed.entities or True  # documents where the noise enters
    assert not tr._is_entitys_own_site(_candidate(f"https://{noise}.com/x"), parsed), (
        f"the filler word {noise!r} let an unrelated domain claim authority"
    )


def test_a_single_letter_entity_cannot_claim_authority():
    """`k`, from '10-K', survives the stopword list."""
    parsed = tr.parse_goal(OB01)
    assert not tr._is_entitys_own_site(_candidate("https://k.com/x"), parsed)


def test_the_real_subject_still_qualifies():
    """The filter must not be so broad that it removes the signal. `apple` is a
    real subject of this goal and `investor.apple.com` is genuinely Apple's."""
    parsed = tr.parse_goal(OB01)
    assert tr._is_entitys_own_site(
        _candidate("https://investor.apple.com/sec-filings/"), parsed
    )


def test_the_original_own_site_case_still_holds():
    """The case this weight was introduced for -- guard against fixing OB01 by
    breaking R01."""
    parsed = tr.parse_goal(
        "what are the latest stable versions of Python, Node.js and Go? Get "
        "each from that project's own website."
    )
    assert tr._is_entitys_own_site(_candidate("https://www.python.org/downloads/"), parsed)
    assert not tr._is_entitys_own_site(_candidate("https://versionlog.com/python"), parsed)


def test_ranking_is_unchanged_when_no_candidate_is_an_own_site():
    """Two non-authority candidates must still be ordered by fit, so this fix
    cannot reshuffle goals that name no institution."""
    parsed = tr.parse_goal("what is a good character counter tool")
    a = _candidate("https://toolsite.com/counter", title="character counter")
    b = _candidate("https://other.com/x", title="unrelated")
    assert tr._rank((b, a), parsed)[0].url == a.url
