"""An ordinal is bound from the page's own markup, or not claimed at all.

COUNCIL RULING B3, and it may only exist because B2 removed the *unverified*
rank claim first. B2's lesson: position in a sparse capture is not rank, and
inferring one would have recorded four live runs answering a RANK-6 story as
rank-1 matches. B3 puts a rank claim back ONLY where the page itself states it.

THREE GATES, all measured live against news.ycombinator.com:

    /front?day=2026-08-01   30 markers, 1 -> 30    BIND rank 1
    /news?p=2               30 markers, 31 -> 60   ABSTAIN: does not start at 1
    /newest                 30 markers, 1 -> 30    ABSTAIN: binds 1, means RECENCY

The third is why markup alone is insufficient and why the council demanded a
wrong-list guard: `/newest` carries byte-identical `<span class="rank">1.</span>`
markup to a ranked page while meaning something entirely different. A binder
reading only the numbers would confidently report "the #1 story" for the most
RECENTLY SUBMITTED item -- a confident wrong answer, the standing order's worst
outcome, arrived at through correct parsing.

The wrong-list guard is general, not an HN special case: **the ordinal must be
bound from the page the GOAL NAMED**, not from whatever page the run happened to
read. A run that wandered to a different listing has not answered the question
asked, however well-formed that listing's own ordering is.

DEGRADE -> ABSTAIN, never guess. An unbindable ordinal returns None and the
caller must then make no rank claim at all (B2's rule), rather than falling back
to position.
"""

from __future__ import annotations

from benchmarks.realsite_board import bind_stated_ordinal

RANKED = '<span class="rank">1.</span>A<span class="rank">2.</span>B<span class="rank">3.</span>C'
PAGE_TWO = '<span class="rank">31.</span>A<span class="rank">32.</span>B'
NO_MARKUP = "<div>Just some prose with a 1. that is not a rank marker</div>"


class TestItBindsWhenThePageStatesTheRank:
    def test_a_ranked_front_page_binds_one(self) -> None:
        assert bind_stated_ordinal(RANKED, url="https://news.ycombinator.com/", goal_host="news.ycombinator.com") == 1

    def test_the_frozen_archive_binds_one(self) -> None:
        assert bind_stated_ordinal(
            RANKED, url="https://news.ycombinator.com/front?day=2026-08-01",
            goal_host="news.ycombinator.com",
        ) == 1


class TestItAbstains:
    def test_a_second_page_starting_at_31_abstains(self) -> None:
        # MEASURED: /news?p=2 really does start at 31. Binding "1" here would
        # name the 31st story as the first.
        assert bind_stated_ordinal(
            PAGE_TWO, url="https://news.ycombinator.com/news?p=2",
            goal_host="news.ycombinator.com",
        ) is None

    def test_a_recency_listing_abstains_despite_binding_one(self) -> None:
        # THE WRONG-LIST GUARD. /newest carries identical markup and means
        # something else entirely.
        assert bind_stated_ordinal(
            RANKED, url="https://news.ycombinator.com/newest",
            goal_host="news.ycombinator.com",
        ) is None

    def test_a_different_host_than_the_goal_abstains(self) -> None:
        # The run wandered somewhere else; its ordering is not the answer.
        assert bind_stated_ordinal(
            RANKED, url="https://example.com/list", goal_host="news.ycombinator.com"
        ) is None

    def test_a_page_with_no_rank_markup_abstains(self) -> None:
        assert bind_stated_ordinal(
            NO_MARKUP, url="https://news.ycombinator.com/", goal_host="news.ycombinator.com"
        ) is None

    def test_empty_content_abstains(self) -> None:
        assert bind_stated_ordinal("", url="https://news.ycombinator.com/", goal_host="news.ycombinator.com") is None
