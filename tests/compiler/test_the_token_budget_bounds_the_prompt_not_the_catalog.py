"""A prompt budget must not destroy capability the prompt was never going to show.

MEASURED LIVE (live_guard, travel page), logged twice in one run:

    Head 4: Token budget (4000) reached after 59 dynamic tools
            (~3978 tokens estimated). Dropping 28 tool(s).

Those 28 are not hidden from the driver -- they are DESTROYED. The chain, traced
end to end rather than assumed:

  `compile_schema` drops them at `head4_schema.py:825-837` (the sweep `break`s)
    -> `sdk.py:2207` `session["_registry_seed_tools"] = compile_schema(...)`  <- POST-drop
    -> the registry is seeded from that (`sdk.py:6465`)
    -> `mounted["tools"]` comes from that seed (`orchestrator.py:3788`)
    -> `raw_tools_for_policy = mounted["tools"]` (`orchestrator.py:6354`) is the
       ALLOWLIST, and a name outside it is refused before `call_tool`.

So a control that genuinely exists on the page becomes uncallable, and naming it
costs a full driver round-trip -- ~85% of wall. The refusal site carries its own
live citation: "live Kimi C17d: 12 turns, ~48k tokens, zero tool calls".

⚠ THE POINT: the token budget was never the prompt bound. `filter_tools_by_relevance`
(`planner.py:473`, `limit: int = 20`) narrows the catalog to at most 20 tools BEFORE
the LLM sees anything (`orchestrator.py:6360`), and it is the ONLY caller, with no
override anywhere. The prompt is bounded at 20 whether the catalog holds 59 or 100.
The 4,000-token sweep therefore protected nothing and cost 28 capabilities per page.

That is a layering error, not a tuning problem: a PROMPT budget was applied to the
CAPABILITY catalog. The orchestrator already states the intended split at
`:6551-6561` -- "a tool that is genuinely mounted but scored low relevance this turn
is still a real, previously-verified capability and must remain callable". This
restores that. `MAX_TOOLS_HARD` stays the catalog's bound; `filter_tools_by_relevance`
stays the prompt's.

⚠ NOT touched: the `_MIN_INPUT_TOOLS` floor. It exists because ranking is purely
lexical and a page of 100 matching links can starve every input; with fewer tools
evicted it can only get easier to satisfy, and a test below pins it.
"""

from __future__ import annotations

from hydra_aci.heads.head4_schema import (
    MAX_TOKENS_DEFAULT,
    MAX_TOOLS_HARD,
    SchemaEngine,
)
from hydra_aci.runtime.planner import filter_tools_by_relevance


def _crowded_page(count: int = 90) -> dict:
    """A page with far more real controls than the 4,000-token budget allows.

    Names are deliberately wordy -- that is what a real site's buttons look like,
    and it is what makes the estimated cost per tool nontrivial.
    """
    return {
        "role": "RootWebArea",
        "name": "crowded",
        "children": [
            {
                "role": "button",
                "name": f"Show detailed availability for itinerary option {i}",
                "dom_tag": "button",
                "dom_id": f"opt-{i}",
            }
            for i in range(count)
        ],
    }


def _dynamic(tools: list[dict]) -> list[dict]:
    """Page-derived tools only.

    Helpers are appended after budgeting and carry an `action` too, so filtering on
    `action` alone counts them (90 page controls + 8 helpers = 98). `always_available`
    is the flag that actually separates the two -- it is the same one
    `filter_tools_by_relevance` uses to keep helpers out of its ranked slice.
    """
    return [
        t
        for t in tools
        if (t.get("meta") or {}).get("action")
        and not (t.get("meta") or {}).get("always_available")
    ]


def test_a_control_the_page_really_has_is_not_destroyed_by_a_prompt_budget() -> None:
    """THE DEFECT: 90 real controls compiled, 59 survived, 31 ceased to exist."""
    tools = _dynamic(SchemaEngine().compile_schema(_crowded_page(90)))

    assert len(tools) == 90, (
        f"{90 - len(tools)} real page controls were destroyed by the token budget"
    )


def _site_tools_shown(tools: list[dict], goal: str) -> int:
    """How many SITE tools the LLM policy is handed.

    `limit` bounds site tools only -- always-available helpers are appended
    ADDITIVELY and deliberately (`planner.py:543-546`), so counting the whole
    return value measures the helper roster, not the bound.
    """
    shown = filter_tools_by_relevance(tools, goal)
    return sum(1 for t in shown if not (t.get("meta") or {}).get("always_available"))


def test_the_prompt_does_not_grow_when_the_catalog_does() -> None:
    """THE SAFETY CLAIM, and the reason this is not a regression.

    `filter_tools_by_relevance` (`orchestrator.py:6360`) is the ONLY thing the LLM
    policy sees, and it bounds SITE tools at `limit` (20). Recovering destroyed
    capability therefore cannot enlarge the prompt -- which is the entire argument
    for moving the budget rather than raising it.
    """
    goal = "show availability for itinerary option 7"
    small = _dynamic(SchemaEngine().compile_schema(_crowded_page(10)))
    large = _dynamic(SchemaEngine().compile_schema(_crowded_page(300)))

    assert len(large) > len(small), "the catalog must actually differ for this to prove anything"
    assert _site_tools_shown(large, goal) <= 20
    assert _site_tools_shown(large, goal) <= max(_site_tools_shown(small, goal), 20)


def test_the_hard_ceiling_is_still_the_catalog_bound() -> None:
    """THE BOUND. Removing a bound is not the change; MOVING it is."""
    tools = SchemaEngine().compile_schema(_crowded_page(400))

    assert len(tools) <= MAX_TOOLS_HARD, len(tools)


def test_an_explicit_max_tools_is_still_honoured() -> None:
    tools = SchemaEngine().compile_schema(_crowded_page(90), max_tools=12)
    assert len(tools) <= 12, len(tools)


def test_the_form_input_floor_still_holds() -> None:
    """`_MIN_INPUT_TOOLS` exists because ranking is lexical and a page of matching
    links can starve every input. Evicting less can only help, but pin it."""
    page = _crowded_page(90)
    page["children"].append(
        {"role": "textbox", "name": "Passenger surname", "dom_tag": "input", "dom_id": "surname"}
    )

    tools = SchemaEngine().compile_schema(page, goal="click itinerary option 3")
    actions = {(t.get("meta") or {}).get("action") for t in tools}

    assert "type" in actions, sorted(a for a in actions if a)


def test_the_token_budget_constant_is_untouched() -> None:
    """This change does not retune the budget -- it stops the budget being applied
    to the wrong layer. A future prompt-side consumer can still read it."""
    assert MAX_TOKENS_DEFAULT == 4000
