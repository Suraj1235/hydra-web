"""A stuck run had no url to go to, and no way to stop reading.

MEASURED on board 12 (C24, `max_steps_reached` at 22 steps) and off-board
(`corrective_turn_budget_exhausted` on SEVEN of eight OB-A failures):

    C24: ... six recompile_page calls ...
         19. mark_visual_elements   success
         20. click_marked_element   success

It logged in, added to cart, opened the cart, filled the fields -- then spent its
remaining budget re-reading the page. It found the visual-marking path at step 19
of 22. **The capability was present; the sequencing was wrong.**

The repeated-read guard already steers, but every branch it has is ADDRESS-BASED:
another resolved source, a browser escalation, a goal-named url, the next
paginated page -- and then a refusal. Measured at the moment the guard fires, the
mount holds no url but the page already read:

    MOUNT KEYS: browser_launched, capabilities, catalog, catalog_id,
                execution_context, resources, route_plan, session_id, status,
                target, tools
    target: <the mounted root>          <- the page it already read
    TOOLS: 3   TOOLS CARRYING A URL: 1  <- the same root
    NO `links` key anywhere

So every address branch fails and the run reaches the refusal. Four earlier
attempts to fix this by finding a better address were dead ends, and one shipped
as a confirmed no-op -- because there is no address to find.

The escalation that works needs no url at all: STOP READING AND ACT DIFFERENTLY.
`mark_visual_elements` is a base compiled tool taking no parameters, and C24
proves the pair succeeds once reached.

Bounded to ONCE per run: visual marking is not in the repeated-read guard's
action set, so an unbounded steer could become its own loop -- trading a read
loop for a marking loop.
"""
from __future__ import annotations

from hydra_aci.runtime.orchestrator import HydraOrchestrator

VISUAL = {"name": "mark_visual_elements", "meta": {"action": "visual_mark"}}
READ = {"name": "direct_fetch_data", "meta": {"action": "static_data_query"}}


def _orch():
    return HydraOrchestrator.__new__(HydraOrchestrator)


def test_the_helper_exists():
    assert hasattr(HydraOrchestrator, "_visual_marking_available"), (
        "a stuck run has no way to escalate off the read path"
    )


def test_it_is_available_when_the_mount_compiled_it():
    assert _orch()._visual_marking_available({"tools": [READ, VISUAL]}) is True


def test_it_is_unavailable_when_the_mount_did_not():
    """A browserless direct-fetch mount surfaces no visual tool -- steering to
    one there would propose a tool that does not exist, which is the exact
    failure the driver already gets punished for."""
    assert _orch()._visual_marking_available({"tools": [READ]}) is False


def test_a_missing_or_malformed_mount_is_not_available():
    for mounted in ({}, {"tools": None}, {"tools": ["junk", 7]}, None):
        assert _orch()._visual_marking_available(mounted) is False


def test_the_action_name_is_accepted_as_well_as_the_tool_name():
    """The catalog names it `mark_visual_elements`; the meta action is
    `visual_mark`. Either identifies it."""
    by_action = {"tools": [{"name": "annotate_page", "meta": {"action": "visual_mark"}}]}
    assert _orch()._visual_marking_available(by_action) is True


def test_the_steering_is_wired_into_the_repeated_read_guard():
    """Ordering matters: the address branches must be tried FIRST -- reading the
    right page is better than marking the wrong one -- and visual marking is the
    fallback when none of them produced a destination."""
    import inspect

    src = inspect.getsource(HydraOrchestrator._agent_loop)
    assert "_visual_marking_available" in src, (
        "the guard still has only address-based branches, so a run with no url "
        "in scope reaches the refusal and dies"
    )
    visual = src.find("_visual_marking_available")
    pager = src.find("_first_unread_goal_url")
    assert pager != -1 and visual > pager, (
        "visual marking is tried before the address branches; reading the right "
        "page beats marking the wrong one"
    )


def test_it_is_bounded_to_one_escalation():
    """`visual_mark` is not in _REPEATED_READ_GUARD_ACTIONS, so an unbounded
    steer would trade a read loop for a marking loop."""
    import inspect

    src = inspect.getsource(HydraOrchestrator._agent_loop)
    assert "visual_escalated" in src, "the visual steer has no once-per-run bound"
