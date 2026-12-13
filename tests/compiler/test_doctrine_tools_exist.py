"""Every browser action the doctrine/guidance NAMES must actually be offered.

Live C13 evidence: the driver clicked into the HN comments page, could not reach the
reply control, and on its 9th decision chose `navigate` -- because Hydra told it to.
It was refused: "policy returned tool 'navigate' which was not present in the tools
list offered this turn". Two pieces of guidance name it:

  * assets/doctrine.md:  "Use browser actions (`navigate`, `click`, `type`, ...)"
  * action_executor:      "this session has a live browser: use navigate to render
                           this URL in the browser instead"

`navigate` is a perfectly valid executor action (it is in _BROWSER_ACTIONS and is
dispatched), but no descriptor for it exists in _helper_tools(), so it can never be
selected. Guidance pointing at an unofferable tool wastes a whole decision AND
strands the capability.
"""
from __future__ import annotations

import re

from hydra_aci.config import load_doctrine_text
from hydra_aci.heads.head4_schema import _helper_tools


def _helper_actions() -> set:
    return {(t.get("meta") or {}).get("action") for t in _helper_tools()}


def test_navigate_is_offered_as_a_tool():
    assert "navigate" in _helper_actions(), (
        "no tool exposes the `navigate` action, yet the doctrine and the read-failure "
        "message both tell the driver to use it (live C13 wasted a decision on it)"
    )


# Browser actions that are ELEMENT-scoped: the compiler derives them per page from
# the AXTree (click_add_to_cart, input_email, ...), so they are correctly absent from
# the page-independent helper list. Anything the doctrine names that is NOT in here
# has no other way to reach the driver and must be a helper tool.
_ELEMENT_DERIVED_ACTIONS = {"click", "type", "select_option", "id_click", "hover",
                            "press_key", "submit_form"}


def test_page_independent_browser_actions_named_by_the_doctrine_are_offered():
    """Guard against guidance/tool drift generally, not just this one case.

    Element-scoped actions (click/type/select_option) are produced per page by
    _find_tools_recursive, so their absence from _helper_tools() is correct. A
    PAGE-INDEPENDENT action like `navigate` has no such source -- if the doctrine
    names it and no helper offers it, the driver can never comply."""
    doctrine = load_doctrine_text()
    named = set()
    for line in doctrine.splitlines():
        if "browser action" in line.lower():
            named.update(re.findall(r"`([a-z_]+)`", line))
    assert named, "doctrine no longer names browser actions -- update this test"

    from hydra_aci.action_executor import _BROWSER_ACTIONS
    offered = _helper_actions()
    missing = {
        a for a in named
        if a in _BROWSER_ACTIONS
        and a not in _ELEMENT_DERIVED_ACTIONS
        and a not in offered
    }
    assert not missing, (
        f"the doctrine names page-independent browser action(s) no tool offers: "
        f"{sorted(missing)} (offered helper actions: "
        f"{sorted(a for a in offered if a)})"
    )
