"""A page control that did not fit the menu must still announce itself.

MEASURED PREMISE. `filter_tools_by_relevance` (runtime/planner.py:473) shows the
driver `limit=20` site tools. A real page compiles far more -- BBC News compiled
105 -- so on a tool-rich page ~85 controls are cut from the menu every turn.

The cut is NOT a capability boundary. `orchestrator.py:6836-6851` says so in its
own words: the name allowlist is checked against the FULL mounted catalog
(`raw_tools_for_policy`), *"not the relevance-narrowed tools_for_policy subset:
filter_tools_by_relevance only exists to shrink what the LLM is SHOWN each turn
... it is not a security allowlist"*.

So a withheld tool is **callable but unadvertised**. The driver can invoke it by
name and the call is accepted -- it simply has no way to learn the name exists.

The only signal today is `recompile_page`'s STATIC description ("this page has
more controls than fit the tool list"). Static is the defect: it reads identically
whether 0 or 85 controls are hidden, so it cannot be acted on. And acting on it
costs a full driver round-trip to recompile -- measured at ~85% of wall -- to
recover names that were already in memory when the menu was built.

THE FIX: the function that does the withholding reports it, on the turn it
happens, naming the controls. The driver can then call one directly, at zero
extra round-trips, because the allowlist already admits it.

⚠ CHANNEL. Evidence that does not reach the driver is not evidence. Verified
against the rendered prompt, not the data structure: `_render_tool_summary_line`
(llm_policy.py:530) renders ONLY `name: description (params: <names>)` -- no
parameter descriptions, no enums, no metadata. A previous fix in this repo
shipped a dropdown enum into a field that channel never renders. So the notice
must live in a TOOL-LEVEL DESCRIPTION and is asserted here through `_build_prompt`.

⚠ THE BOUNDS, and they must not move:
  * a page whose tools ALL fit gains no notice at all (no cost, no noise);
  * the shared module-level helper descriptor is never mutated -- it is reused by
    every subsequent run in the process, so an in-place edit would accumulate one
    page's control names into the next page's menu;
  * the notice is bounded -- naming 85 controls in full would re-spend the prompt
    budget the cut exists to protect;
  * withheld names are page-derived UNTRUSTED text and must stay inside the
    existing untrusted-catalog boundary.
"""

from __future__ import annotations

from hydra_aci.heads.head4_schema import _helper_tools
from hydra_aci.llm_policy import _build_prompt
from hydra_aci.runtime.planner import filter_tools_by_relevance

GOAL = "book a table for two on thursday"


def _site_tools(n: int) -> list[dict]:
    """`n` page-derived controls, none of which share a term with GOAL, so the
    ranking is uniform and the cut is purely positional."""
    return [
        {
            "name": f"press_control_{i:03d}",
            "description": f"Click the page element labelled Widget {i:03d}.",
            "parameters": {"type": "object", "properties": {}},
            "meta": {"action": "click"},
        }
        for i in range(n)
    ]


def _menu(n_site: int) -> str:
    """The prompt the driver actually receives for a page of `n_site` controls."""
    catalog = [*_site_tools(n_site), *_helper_tools()]
    shown = filter_tools_by_relevance(catalog, GOAL)
    return _build_prompt(GOAL, shown, [])


def test_the_driver_is_told_that_controls_were_withheld() -> None:
    """THE DEFECT: 40 controls compiled, 20 shown, and nothing said so."""
    menu = _menu(40)

    assert "withheld" in menu.lower() or "not listed" in menu.lower(), menu[-2500:]


def test_the_notice_states_how_many() -> None:
    """A count is what makes it actionable; 'there may be more' is the static
    sentence that already existed and could not be acted on.

    Asserted on the NOTICE ITSELF, not the whole prompt -- '20' occurs elsewhere
    in the rendered menu, so a whole-prompt search passes vacuously."""
    menu = _menu(40)

    notice = next(
        (ln for ln in menu.splitlines() if "withheld" in ln.lower() or "not listed" in ln.lower()),
        "",
    )
    assert "20" in notice, f"notice={notice!r}"


def test_the_withheld_controls_are_named() -> None:
    """Naming them is the whole point -- the allowlist already accepts the call,
    so a named control costs zero extra round-trips."""
    menu = _menu(40)

    named = [f"press_control_{i:03d}" for i in range(40) if f"press_control_{i:03d}" in menu]
    withheld_named = [n for n in named if int(n.split("_")[-1]) >= 20]
    assert withheld_named, f"no withheld control was named\n{menu[-2500:]}"


def test_a_page_that_fits_gains_no_notice() -> None:
    """THE BOUND: no cut, no cost, no noise."""
    menu = _menu(5)

    assert "withheld" not in menu.lower(), menu[-2000:]


def test_the_catalog_is_never_mutated_across_turns() -> None:
    """THE BOUND THAT MATTERS MOST, tested on the path that actually reuses it.

    The catalog is compiled ONCE at mount and handed to `filter_tools_by_relevance`
    again every turn. An in-place stamp would accumulate turn 1's control names
    into turn 2's menu -- silent wrongness, and worse than the gap it closes.

    Asserted against ONE catalog object called repeatedly. (Reading
    `_helper_tools()` twice would prove nothing: it builds fresh dicts per call.)
    """
    catalog = [*_site_tools(40), *_helper_tools()]
    snapshot = [dict(t) for t in catalog]

    for _ in range(3):
        filter_tools_by_relevance(catalog, GOAL)

    assert [dict(t) for t in catalog] == snapshot


def test_a_second_turn_is_not_longer_than_the_first() -> None:
    """The same leak, observed from the driver's side: two identical turns must
    produce byte-identical menus."""
    catalog = [*_site_tools(40), *_helper_tools()]

    first = _build_prompt(GOAL, filter_tools_by_relevance(catalog, GOAL), [])
    second = _build_prompt(GOAL, filter_tools_by_relevance(catalog, GOAL), [])

    assert first == second


def test_every_selected_site_control_comes_back_untouched() -> None:
    """THE BOUND a first attempt broke. Callers compare selected controls BY
    VALUE (`assert employer_control in result`), so the notice must not be
    stamped onto a site tool: the caller's own dict would no longer be equal to
    the one returned, and a control that WAS selected reads as missing.

    Regression guard for tests/runtime/test_always_available_tools_survive_
    ranking.py::test_goal_relevant_controls_outrank_earlier_unrelated_form_controls.
    """
    site = _site_tools(40)
    result = filter_tools_by_relevance([*site, *_helper_tools()], GOAL)

    returned_site = [t for t in result if not (t.get("meta") or {}).get("always_available")]
    assert returned_site, "no site control survived at all"
    for control in returned_site:
        assert control in site, f"{control['name']} came back modified"


def test_the_notice_is_bounded() -> None:
    """THE BOUND: naming 200 controls would re-spend the budget the cut protects."""
    small = len(_menu(25))
    huge = len(_menu(300))

    assert huge - small < 1500, (small, huge)


def test_the_names_stay_inside_the_untrusted_boundary() -> None:
    """Withheld names are page-derived text -- an aria-label or button caption a
    hostile page chose. The notice sits in the TRUSTED instructions block, so the
    names it carries must still be wrapped, or listing a control would launder
    page text into privileged prompt space.

    Asserted on the notice line itself, not merely somewhere earlier in the
    prompt (the tool menu is wrapped already, so that would pass vacuously)."""
    from hydra_aci.llm_policy import (
        UNTRUSTED_CATALOG_CLOSE_TAG,
        UNTRUSTED_CATALOG_OPEN_TAG,
    )

    menu = _menu(40)
    notice = next(ln for ln in menu.splitlines() if "withheld" in ln.lower())

    assert UNTRUSTED_CATALOG_OPEN_TAG in notice, notice
    assert UNTRUSTED_CATALOG_CLOSE_TAG in notice, notice
    wrapped = notice.split(UNTRUSTED_CATALOG_OPEN_TAG)[1].split(
        UNTRUSTED_CATALOG_CLOSE_TAG
    )[0]
    assert "press_control_020" in wrapped, wrapped
