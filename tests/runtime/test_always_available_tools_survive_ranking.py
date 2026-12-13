"""The 8 always-available helper capabilities must never be ranked away by
site tools (live C11 root cause).

`filter_tools_by_relevance` ranks tool dicts by goal-term overlap against
name+description, `limit=20`. Helper descriptors are deliberately GENERIC
("Extracts the text content of the current page..."), so they score ~0 against a
concrete goal -- while page-derived tools are named from page text
(`click_see_all_concerts`, `input_artist_event_or_venue`) and score high on the
goal's own nouns. On any tool-rich page the 20 slots therefore go almost entirely
to site tools and the helpers are evicted.

LIVE EVIDENCE (C11 ticketmaster, HEAD 227f026, keyless): 11 steps,
`step_success_rate: 1.0`, `event_signal=True` -- it clicked all the way to a real
event page -- and `raw_trace` is ALL `click`/`type`, with zero reads, so
`has_price=False` and the class failed. The goal ("state the price") is
unreachable by construction when `extract_page_content` is not on the menu: it is
the only tool that reads the page you are STANDING on.

This was already diagnosed twice and fixed twice as a SPECIAL CASE -- `web_read`
carries a bespoke rescue in both planner.py and llm_policy.py, and `navigate` got
a descriptor in eb20052 for the same reason ("the doctrine told the driver to use
it and it was never in the menu"). Both are instances of one rule, never
generalised: an always-available capability is not a site tool and must not
compete in relevance ranking.

Identity lives on the descriptor (`meta.always_available`) rather than in an
importable name list, because `head4_schema` transitively imports
`runtime.planner`, so a planner->head4 import would be circular.
"""
from __future__ import annotations

from hydra_aci.heads.head4_schema import _helper_tools
from hydra_aci.llm_policy import _build_prompt
from hydra_aci.runtime.planner import filter_tools_by_relevance

# The real C11 goal, verbatim from the live board.
C11_GOAL = (
    "Search for any upcoming concert event, pick a date and a seating section, "
    "and state the price including any dynamic/service fees shown. Do NOT purchase."
)


def _site_tools(n: int = 30) -> list[dict]:
    """Page-derived tools named from page text, the way H2/H3 harvest them --
    deliberately loaded with the goal's own nouns so they outrank the helpers."""
    words = [
        "concert", "event", "date", "seating", "section", "price", "fees",
        "tickets", "venue", "artist",
    ]
    out = []
    for i in range(n):
        w = words[i % len(words)]
        out.append(
            {
                "name": f"click_{w}_{i}",
                "description": f"Clicks the '{w} {i}' concert event ticket link",
                "parameters": {"type": "object", "properties": {}},
                "meta": {"action": "click"},
            }
        )
    return out


def _names(tools: list[dict]) -> set[str]:
    return {str(t.get("name", "")) for t in tools}


def test_every_helper_descriptor_is_marked_always_available():
    """The flag is stamped for the whole set in ONE place, so a helper added
    later inherits it and cannot silently become rankable."""
    helpers = _helper_tools()
    assert len(helpers) >= 8
    unmarked = [
        t["name"]
        for t in helpers
        if not (t.get("meta") or {}).get("always_available")
    ]
    assert not unmarked, f"helper tools not marked always_available: {unmarked}"


def test_helpers_survive_the_planner_ranking_slice():
    """30 goal-word-loaded site tools must not be able to evict the helpers."""
    tools = [*_site_tools(30), *_helper_tools()]
    result = filter_tools_by_relevance(tools, C11_GOAL)
    got = _names(result)
    for h in _helper_tools():
        assert h["name"] in got, (
            f"{h['name']} was ranked away by site tools -- the driver cannot "
            "reach it, which is exactly the C11 failure"
        )


def test_extract_page_content_specifically_survives():
    """The C11 casualty, called out on its own: it is the ONLY tool that reads
    the current page, so losing it makes any 'state the value shown' goal
    unreachable no matter how many steps succeed."""
    tools = [*_site_tools(30), *_helper_tools()]
    result = filter_tools_by_relevance(tools, C11_GOAL)
    assert "extract_page_content" in _names(result)


def test_site_tool_coverage_is_not_reduced_to_make_room():
    """Reserving helpers must NOT cost site-tool coverage -- a heavy SPA needs
    its clickables to stay navigable. Helpers are additive to the limit, not
    carved out of it."""
    tools = [*_site_tools(30), *_helper_tools()]
    result = filter_tools_by_relevance(tools, C11_GOAL, limit=20)
    site = [t for t in result if not (t.get("meta") or {}).get("always_available")]
    assert len(site) == 20, f"site coverage dropped to {len(site)}"


def test_form_controls_survive_when_goal_uses_different_vocabulary():
    links = [
        {
            "name": f"click_household_size_result_{i}",
            "description": "Open a household size calculator result",
            "parameters": {"type": "object", "properties": {}},
            "meta": {"action": "click"},
        }
        for i in range(30)
    ]
    household_control = {
        "name": "select_4_number_of_people_in_family",
        "description": "Selects an option in the Number of people in family dropdown",
        "parameters": {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
        },
        "meta": {"action": "select_option"},
    }

    result = filter_tools_by_relevance(
        [*links, household_control],
        "Set household size to 3",
        limit=20,
    )

    assert household_control in result
    assert len(result) == 20
    assert household_control["name"] in _build_prompt(
        "Set household size to 3", result, []
    )


def test_radio_controls_survive_a_tool_rich_form_catalog():
    links = [
        {
            "name": f"click_marketplace_calculator_result_{i}",
            "description": (
                "Open a health insurance marketplace subsidy calculator result for "
                "California household income applicant age employer coverage"
            ),
            "parameters": {"type": "object", "properties": {}},
            "meta": {"action": "click", "role": "link"},
        }
        for i in range(30)
    ]
    employer_control = {
        "name": "click_no_employer_coverage",
        "description": "Clicks the radio labeled 'No' for 'employer-coverage'",
        "parameters": {"type": "object", "properties": {}},
        "meta": {
            "action": "click",
            "role": "radio",
            "target_context": "employer-coverage",
        },
    }

    result = filter_tools_by_relevance(
        [*links, employer_control],
        (
            "On the KFF ACA Health Insurance Marketplace subsidy calculator, fill "
            "in: state=California, household size=3, income=$60,000/year, applicant "
            "age=40, no employer coverage. Read back the values you entered. Do NOT "
            "go past the calculation step."
        ),
        limit=20,
    )

    assert employer_control in result
    assert len(result) == 20


def test_goal_relevant_controls_outrank_earlier_unrelated_form_controls():
    earlier_controls = [
        {
            "name": f"select_unrelated_demographic_{index}",
            "description": f"Select unrelated demographic field {index}",
            "parameters": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
            },
            "meta": {"action": "select_option", "role": "combobox"},
        }
        for index in range(16)
    ]
    age_control = {
        "name": "select_adults0age",
        "description": "Select the first applicant adult age",
        "parameters": {
            "type": "object",
            "properties": {"value": {"type": "string"}},
        },
        "meta": {"action": "select_option", "role": "combobox"},
    }
    employer_control = {
        "name": "click_no_employer_coverage",
        "description": "Choose no employer coverage",
        "parameters": {"type": "object", "properties": {}},
        "meta": {"action": "click", "role": "radio"},
    }
    distractors = [
        {
            "name": f"click_marketplace_coverage_result_{index}",
            "description": "Open a marketplace coverage calculator result",
            "parameters": {"type": "object", "properties": {}},
            "meta": {"action": "click", "role": "link"},
        }
        for index in range(30)
    ]

    result = filter_tools_by_relevance(
        [*distractors, *earlier_controls, age_control, employer_control],
        (
            "On the KFF ACA Health Insurance Marketplace subsidy calculator, fill "
            "in: state=California, household size=3, income=$60,000/year, applicant "
            "age=40, no employer coverage. Read back the values you entered. Do NOT "
            "go past the calculation step."
        ),
        limit=20,
    )

    assert age_control in result
    assert employer_control in result
    assert len(result) == 20


def test_prompt_renders_every_helper_tool_on_a_tool_rich_page():
    """`_build_prompt` independently re-cut the list with `tools[:20]`, so even a
    fixed planner would have its rescue undone at render time. The rendered
    prompt STRING is what the driver actually sees."""
    tools = [*_site_tools(30), *_helper_tools()]
    prompt = _build_prompt(C11_GOAL, tools, [])
    for h in _helper_tools():
        assert h["name"] in prompt, (
            f"{h['name']} never reached the rendered prompt -- offered upstream "
            "but invisible to the driver"
        )


def test_prompt_still_shows_site_tools():
    """Guard the narrowing from over-firing: helpers must not crowd out the
    page's own actions in the rendered prompt either."""
    tools = [*_site_tools(30), *_helper_tools()]
    prompt = _build_prompt(C11_GOAL, tools, [])
    shown = sum(1 for t in _site_tools(30) if t["name"] in prompt)
    assert shown >= 20, f"only {shown} site tools rendered"


def test_flag_survives_the_real_compile_schema_boundary():
    """The reserve rule keys on a NEW `meta` field, so a layer that rebuilt or
    whitelisted `meta` would strip it in production while every test above --
    which calls `_helper_tools()` directly -- stayed green. Assert the flag on the
    output of the real public compiler entry instead, and on the control
    primitives when they are opted in.
    """
    from hydra_aci.heads.head4_schema import SchemaEngine

    engine = SchemaEngine()
    tools = engine.compile_schema(
        {"url": "https://example.test", "actions": [], "data_endpoints": []},
        include_control_primitives=True,
    )
    by_name = {str(t.get("name", "")): t for t in tools}
    expected = [t["name"] for t in _helper_tools()] + [
        "select_option",
        "press_key",
        "hover_element",
        "take_screenshot",
        "save_pdf",
    ]
    for name in expected:
        assert name in by_name, f"{name} missing from compile_schema output"
        assert (by_name[name].get("meta") or {}).get("always_available"), (
            f"{name} lost its always_available flag crossing compile_schema -- "
            "the reserve rule would silently stop protecting it in production"
        )


def test_helpers_survive_when_they_are_the_only_tools():
    """Degenerate case: a browserless/structured session whose catalog is just
    the helpers must still see all of them."""
    result = filter_tools_by_relevance(_helper_tools(), C11_GOAL)
    assert _names(result) == _names(_helper_tools())
