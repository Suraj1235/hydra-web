"""The hard ceiling was cutting 70% of a real page's controls, for nothing.

`MAX_TOOLS_HARD` bounds the CATALOG -- which is also the orchestrator's
allowlist, so a control cut here stops EXISTING and naming it costs a full
driver round-trip (~85% of wall).

MEASURED LIVE, off-board suite at HEAD, cold with `HYDRA_ARCHIVE_DB` pinned --
four different real task pages in one run:

    Head 4: Hard ceiling hit -- truncating dynamic tools from 301 to 92
                                                            364 to 92
                                                            176 to 92
                                                            117 to 92

209, 272, 84 and 25 controls removed. This is now the cut that LANDS: the token
sweep above it was made inert by `74d1893`, whose own test says "`MAX_TOOLS_HARD`
stays the catalog's bound" -- a decision taken when the sweep cut first and this
ceiling rarely bit. It bites on every busy page now.

AND IT BUYS NOTHING. Measured directly, ceiling 100 vs raised, same page:

    controls  ceiling  catalog  compile_s  peak_MB  prompt
         800      100      100      0.180      1.6       28
         800   raised      808      0.171      1.6       28

Compile time and peak memory are IDENTICAL, because the truncation happens AFTER
schema generation -- the work is already paid for and the ceiling simply discards
it. And the prompt is unchanged at 28 either way, because
`filter_tools_by_relevance` bounds what the LLM sees, not this.

That is the same layering error `74d1893` fixed one level up: a bound justified
by prompt cost, applied to the CAPABILITY catalog, where it has no prompt cost to
justify it.

WHAT THE CEILING IS FOR, restated: a safety stop against a pathological page, not
a capability bound. It is raised to sit above every real page measured (max 364)
with headroom, and kept, because an unbounded catalog on a hostile page is a real
risk -- a RAM collapse has voided a board in this project before.
"""

from __future__ import annotations

from hydra_aci.heads.head4_schema import MAX_TOOLS_HARD, SchemaEngine
from hydra_aci.runtime.planner import filter_tools_by_relevance

GOAL = "open the technology section"


def _busy_page(n: int) -> dict:
    return {
        "role": "WebArea",
        "name": "Busy page",
        "children": [
            {"role": "button", "name": f"Action {i}", "nodeId": str(i)}
            for i in range(n)
        ],
    }


def test_a_real_pages_worth_of_controls_survives_compilation() -> None:
    """THE MEASURED CASE: 364 controls on a live page, 92 admitted."""
    tools = SchemaEngine().compile_schema(_busy_page(364))

    site = [t for t in tools if not (t.get("meta") or {}).get("always_available")]
    assert len(site) >= 300, (
        f"only {len(site)} of 364 real controls are callable; the rest stopped "
        "existing, and naming one costs a full driver round-trip"
    )


def test_the_ceiling_still_stops_a_pathological_page() -> None:
    """THE BOUND. It is a SAFETY stop, not a capability bound, and it stays --
    an unbounded catalog on a hostile page is a real risk in this project."""
    tools = SchemaEngine().compile_schema(_busy_page(5_000))

    assert len(tools) <= MAX_TOOLS_HARD, len(tools)
    assert MAX_TOOLS_HARD < 5_000, "the ceiling has stopped bounding anything"


def test_the_prompt_is_unchanged_by_a_bigger_catalog() -> None:
    """The whole justification. If the prompt grew with the catalog, the ceiling
    would be doing real work and raising it would be a regression."""
    small = filter_tools_by_relevance(
        SchemaEngine().compile_schema(_busy_page(50)), GOAL
    )
    large = filter_tools_by_relevance(
        SchemaEngine().compile_schema(_busy_page(400)), GOAL
    )

    assert len(large) <= len(small) + 2, (
        f"the prompt grew from {len(small)} to {len(large)} tools with the "
        "catalog -- the catalog bound IS a prompt bound after all"
    )


def test_an_ordinary_page_is_completely_unaffected() -> None:
    """THE CONTROL: pages under the old ceiling must compile exactly as before."""
    tools = SchemaEngine().compile_schema(_busy_page(12))

    site = [t for t in tools if not (t.get("meta") or {}).get("always_available")]
    assert len(site) == 12, len(site)
    assert not [
        t for t in tools
        if isinstance(t.get("meta"), dict) and t["meta"].get("ceiling_withheld")
    ], "an ordinary page was marked as truncated"
