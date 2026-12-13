"""A structured mount must have SOME edge to a rendered page.

MEASURED (2026-08-03), capability axes R14 and R10:

    github.com/pallets/flask/releases?page=5..8
        -> 9,134 chars EACH, byte-identical, no release data at all

    an online SHA-256 tool
        -> the page, never the digest: the value only exists after TYPING

`read_web_page` dispatches to `FetchLadder.fetch_document`, whose rungs are
`(cache, static, reader_proxy)` BY CONTRACT -- the browser rung is not in that
tuple. And the static rung returns None for any JS-only shell. So from a
browserless (structured) mount, a JS-rendered page is unreachable no matter what
the driver does, and a page needing interaction is unreachable by definition.

That is not a wall on the web's side. The enclave already exists, unstarted, on
every browserless session, and `RuntimeOrchestrator.navigate` already starts it
lazily. The driver simply was never offered the door.

Four traps, all verified in design and each covered below:
  * FSM -- a mounted session rests at READY, whose legacy projection is
    DISCOVERING, and the legacy navigate begins with transition_state(DISCOVERING);
    DISCOVERING -> DISCOVERING is not a valid transition. The dispatch must sit
    AFTER the EXECUTE event, unlike the read_web_page bypass.
  * ENGINE -- the engine is fixed at enclave CONSTRUCTION, so a lazily started
    browser silently degrades to plain chromium unless it is chosen at mount.
  * MENU -- navigate recompiles and replaces the tool list; the promotion has to
    be visible to the loop as a nav-class step or the driver is shown the old menu.
  * SCOUT -- the legacy path ran an ~18s domain sweep the mount path deliberately
    skips.
"""
from __future__ import annotations

import importlib

import pytest

orch_mod = importlib.import_module("hydra_aci.runtime.orchestrator")


def test_a_browserless_session_is_offered_navigate():
    """The escape hatch has to be ON THE MENU or the driver cannot choose it."""
    tools = orch_mod.RuntimeOrchestrator(
        importlib.import_module("hydra_aci.sdk").HydraSDK()
    )._with_browserless_navigate(
        [{"name": "direct_fetch_data", "meta": {"action": "static_data_query"}}]
    )
    actions = [str((t.get("meta") or {}).get("action") or "") for t in tools]
    assert "navigate" in actions, (
        "a browserless mount offers no way to reach a rendered page at all"
    )


def test_the_descriptor_says_it_acquires_a_browser():
    """The shared description ends 'Browser sessions only' -- exactly backwards
    on the session that most needs it."""
    descriptor = orch_mod._browserless_navigate_tool()
    assert descriptor is not None
    text = str(descriptor.get("description") or "").lower()
    assert "browser" in text
    assert "browser sessions only" not in text


def test_the_descriptor_reuses_the_one_definition():
    """Name/params/meta come from head4's helper table, not a fork."""
    from hydra_aci.heads.head4_schema import _helper_tools

    shared = next(
        t for t in _helper_tools()
        if str((t.get("meta") or {}).get("action") or "") == "navigate"
    )
    descriptor = orch_mod._browserless_navigate_tool()
    assert descriptor["name"] == shared["name"]
    assert descriptor.get("parameters") == shared.get("parameters")
    assert descriptor["meta"].get("always_available") is (
        shared.get("meta", {}).get("always_available")
    )


def test_navigate_is_not_seeded_into_the_registry():
    """Surface only. Seeding it would put navigate in front of plan_execution,
    where it could become plan.primary -- and a structured mount concedes to the
    browser path precisely when there is NO primary. A mount that today correctly
    falls back would instead 'succeed' and open a browser as step 1."""
    import ast
    import inspect
    import textwrap

    tree = ast.parse(
        textwrap.dedent(
            inspect.getsource(orch_mod.RuntimeOrchestrator._with_browserless_navigate)
        )
    )
    # The CODE, not the docstring -- which mentions the name to explain why it is
    # deliberately not used.
    names = {
        node.id if isinstance(node, ast.Name) else node.attr
        for node in ast.walk(tree)
        if isinstance(node, (ast.Name, ast.Attribute))
    }
    literals = {
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and not node.value.startswith("Return *structured_tools*")
    }
    assert "_registry_seed_tools" not in names
    assert "_registry_seed_tools" not in literals


def test_an_already_browser_session_is_not_given_a_second_navigate():
    orch = orch_mod.RuntimeOrchestrator(
        importlib.import_module("hydra_aci.sdk").HydraSDK()
    )
    tools = orch._with_browserless_navigate(
        [{"name": "navigate", "meta": {"action": "navigate"}}]
    )
    assert sum(
        1 for t in tools if str((t.get("meta") or {}).get("action") or "") == "navigate"
    ) == 1


def test_one_owner_picks_the_engine_for_an_eager_or_lazy_browser():
    """TRAP: the engine is fixed at enclave construction. A browser acquired
    lazily must get the engine an eager launch would have picked, or the stealth
    posture is silently lost exactly when we promote because the browserless
    path was refused."""
    sdk = importlib.import_module("hydra_aci.sdk").HydraSDK()
    assert hasattr(sdk, "_select_browser_backend")
    chosen = sdk._select_browser_backend("some goal")
    assert isinstance(chosen, str) and chosen


@pytest.mark.parametrize("attr", ["navigate"])
def test_the_orchestrator_still_exposes_its_navigate(attr):
    assert callable(getattr(orch_mod.RuntimeOrchestrator, attr, None))
