"""The tool the goal names reaches the driver FIRST, not thirtieth.

MEASURED at `f377abe` on https://www.mojeek.com/preferences with the real C17c
goal ("open the 'Search Results' tab and change two settings ..."), by spying on
the live compile:

    AFTER_RANK  ['click_search_results', 'click_reflect_the_preferences_set', ...]
    FINAL       ['scroll_page', 'click_reflect_the_preferences_set', ...]
    tab final position 30   (of 55)

Head 4 ranks the tool the goal NAMES into position 0. The driver is handed it at
position 30, behind ~35 footer links (`click_careers`, `click_substack`,
`click_press_media`...). The goal-driven ranking is computed on every mount and
then discarded.

FIVE SUSPECTS RULED OUT BY MEASUREMENT -- do not re-check them:

  * the ranker works: `_relevance_score` scores `click_search_results` 25.00
    against 5.00 for footer links and 9.00 for `click_save`;
  * the goal reaches it: 62 calls, 62 non-zero, tokens ['mojeek','s',
    'preferences','page','open','search','results','tab',...];
  * the sort IS applied (`head4_schema.py:780`);
  * budget selection explicitly RESTORES ranked order
    (`selected_tools = [t for t in raw_tools if id(t) in keep]`);
  * helpers are appended LAST (`compile_schema` returns `selected_tools + helpers`).

ROOT CAUSE. `to_jit_tools` (runtime/registry.py:353) rebuilds the menu from
`registry.list_descriptors()` -- registry order, which knows nothing about the
goal -- and `sdk.py` assigns that to `session["jit_tools"]`, the sole write site.
So H4 ranks, the tools are installed in the registry, and the menu is then
REGENERATED from the registry with the ranking thrown away.

WHY THE FIX GOES IN THE PROJECTION, NOT THE REGISTRY. `to_jit_tools`'s own
docstring states the registry is "the sole resolution/execution authority" and
that this function is a read-only compatibility mirror which "must never be used
to seed a registry". Re-ordering the registry would violate that; re-ordering the
projection is exactly what a projection is for. The ranking itself is NOT
reimplemented -- `_ranking_tuple` and `_tokenise_goal` are Head 4's owners and
are reused.

WHY IT MATTERS BEYOND ONE CLASS. C17c's driver clicks `click_settings` and
`click_reflect_the_preferences_set` -- footer links -- while the tab it was told
to open sits at 30. Any page with heavy nav/footer chrome has the same shape.
"""

from __future__ import annotations

from hydra_aci.sdk import HydraSDK


def _tool(name: str, description: str) -> dict:
    return {"name": name, "description": description, "meta": {"action": "click"}}


CHROME = [
    _tool("click_careers", "Clicks the link labeled 'Careers'"),
    _tool("click_substack", "Clicks the link labeled 'Substack'"),
    _tool("click_press_media", "Clicks the link labeled 'Press & Media'"),
]
TAB = _tool("click_search_results", "Clicks the button labeled 'Search Results'")
GOAL = (
    "On Mojeek's Preferences page, open the 'Search Results' tab and set "
    "'Results per page' to 20 results. Click Save."
)


class TestTheRankingSurvives:
    def test_the_named_tool_comes_first(self) -> None:
        ordered = HydraSDK._rank_tools_for_goal(CHROME + [TAB], GOAL)
        assert ordered[0]["name"] == "click_search_results", (
            "the tool the goal names is still behind footer chrome; the driver "
            "picks what it sees first"
        )

    def test_every_tool_is_kept(self) -> None:
        # Re-ordering only. Dropping a tool here would silently shrink the menu.
        ordered = HydraSDK._rank_tools_for_goal(CHROME + [TAB], GOAL)
        assert sorted(t["name"] for t in ordered) == sorted(
            t["name"] for t in CHROME + [TAB]
        )

    def test_it_reuses_head4s_ranker(self) -> None:
        """The property is REUSE; the name it was pinned to has changed.

        This asserted the literal `_ranking_tuple`. THE 100 item 80 published
        Head 4's ranker as `ranking_tuple` -- an ALIAS to the same object -- and
        switched `sdk.py` to the public name, so the old literal no longer
        appears while the coupling it guards is exactly as it was.

        ⚠ STRENGTHENED, NOT RELAXED, because updating a guard's spelling and
        weakening a guard look alike from the diff. A substring match would now
        accept either name and prove little; this binds the actual object: the
        ranker `sdk.py` calls must BE Head 4's, so a second implementation --
        which is what this test exists to forbid -- still fails it.
        """
        import inspect

        from hydra_aci.heads import head4_schema

        src = inspect.getsource(HydraSDK._rank_tools_for_goal)
        assert "ranking_tuple(" in src, (
            "ranking must reuse Head 4's owner, not grow a second implementation"
        )
        assert head4_schema.ranking_tuple is head4_schema._ranking_tuple, (
            "the published ranker has drifted from Head 4's own implementation, "
            "so calling it is no longer reuse"
        )


class TestItIsSafeWhenItCannotRank:
    def test_no_goal_leaves_the_order_alone(self) -> None:
        original = CHROME + [TAB]
        ordered = HydraSDK._rank_tools_for_goal(original, "")
        assert [t["name"] for t in ordered] == [t["name"] for t in original]

    def test_a_stopword_only_goal_leaves_the_order_alone(self) -> None:
        # `_tokenise_goal` drops stop words; a goal that yields none must not
        # reorder anything on a score of zero.
        original = CHROME + [TAB]
        ordered = HydraSDK._rank_tools_for_goal(original, "the and of")
        assert [t["name"] for t in ordered] == [t["name"] for t in original]

    def test_an_empty_menu_is_fine(self) -> None:
        assert HydraSDK._rank_tools_for_goal([], GOAL) == []

    def test_a_non_dict_entry_does_not_crash_it(self) -> None:
        mixed = [TAB, "not-a-tool", None]
        ordered = HydraSDK._rank_tools_for_goal(mixed, GOAL)
        assert len(ordered) == 3

    def test_ties_keep_their_original_order(self) -> None:
        # Stable: two equally irrelevant tools must not swap, or the menu churns
        # between mounts for no reason.
        ordered = HydraSDK._rank_tools_for_goal(CHROME, GOAL)
        assert [t["name"] for t in ordered] == [t["name"] for t in CHROME]
