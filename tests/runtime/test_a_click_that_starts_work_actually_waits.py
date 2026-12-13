"""The waiter built for this class has never run on a click in production.

`_settle_after_server_work` (`action_executor.py:2069`) exists to hold a step
open while a site does asynchronous work. Its gate is
`_action_starts_server_work(action, tool_meta.get("name"))`
(`action_executor.py:2643-2645`).

MEASURED by execution -- the predicate is fine; its INPUT is always None:

    _action_starts_server_work('click', None)                        -> False
    _action_starts_server_work('click', 'click_compress_pdf')        -> True
    _action_starts_server_work('click', 'Compress PDF')              -> True

Browser `tool_meta` is built by `binding_execution_metadata`, and H2/H4 mint
`target_name`, never `name`. So the gate receives None for EVERY click and the
mechanism has never fired on one. The existing unit test
(`test_an_action_that_starts_work_waits_for_it.py`) passes tool NAMES straight
to the predicate, which is why it stayed green over a dead path -- the same
shape as a check whose result never reaches the caller.

THE NAME IS ALREADY ON THE META. `sdk.py:6417` stamps
`meta["_resume_tool_name"] = entry.descriptor.name` onto the very dict handed to
`execute()`. Nothing needs to be plumbed; one lookup was reading the wrong key.

⚠ BLAST RADIUS, MEASURED BEFORE THE EDIT, because fixing this arms
`_SERVER_WORK_NAME_RE` (which matches search|submit|continue|apply|create) on
every class at once. Counted over the tool names ACTUALLY INVOKED in a full
29-class board run:

    click-class steps across 29 classes : 34
    steps that would newly wait         :  3
    per class                           : {'C17c': 1, 'C26': 2}
    names                               : click_compress_pdf x2,
                                          click_search_results x1

Three steps, two classes -- not the board-wide tax the shape of the regex
suggests. The C17c collateral is a search click, and a search click CHANGES the
page, so the settle's early exit applies (measured ~2.25s) rather than the 15s
deadline, which is only paid when the page never changes at all.
"""

from __future__ import annotations

import pytest

from hydra_aci.action_executor import ActionExecutor


def test_the_predicate_reads_the_key_production_actually_sets() -> None:
    """THE DEFECT: `name` is never present on a browser meta; `_resume_tool_name`
    always is (`sdk.py:6417`)."""
    production_shaped = {
        "action": "click",
        "role": "button",
        "selector": "#compress",
        "target_name": "Compress PDF",
        "_resume_tool_name": "click_compress_pdf",
    }

    assert ActionExecutor._server_work_tool_name(production_shaped) == "click_compress_pdf"


def test_it_falls_back_to_the_visible_target_name() -> None:
    """A meta minted without the resume stamp still carries what the control is
    called; using it is strictly better than using None."""
    assert (
        ActionExecutor._server_work_tool_name(
            {"action": "click", "target_name": "Compress PDF"}
        )
        == "Compress PDF"
    )


def test_a_meta_with_neither_yields_nothing_rather_than_guessing() -> None:
    assert ActionExecutor._server_work_tool_name({"action": "click"}) is None
    assert ActionExecutor._server_work_tool_name(None) is None


def test_the_legacy_name_key_still_wins_when_present() -> None:
    """`name` is what the existing tests and any non-browser meta supply; it must
    keep working so nothing that waits today stops waiting."""
    assert (
        ActionExecutor._server_work_tool_name({"name": "click_compress_pdf"})
        == "click_compress_pdf"
    )


@pytest.mark.parametrize(
    ("tool_name", "expected"),
    [
        ("click_compress_pdf", True),
        ("Compress PDF", True),
        ("click_download_compressed_pdf", True),
        ("click_more_information", False),
        ("click_accept_cookies", False),
    ],
)
def test_the_gate_now_decides_on_a_real_name(tool_name, expected) -> None:
    """End of the wiring: a production-shaped meta reaches a verdict that is no
    longer unconditionally False."""
    meta = {"action": "click", "_resume_tool_name": tool_name}

    assert (
        ActionExecutor._action_starts_server_work(
            "click", ActionExecutor._server_work_tool_name(meta)
        )
        is expected
    )


def test_an_ordinary_click_still_does_not_wait() -> None:
    """THE BOUND. 31 of the 34 click steps measured across a full board must be
    completely unaffected -- a click that starts no server work waits for
    nothing, exactly as today."""
    for name in ("click_more_information", "click_next_page", "click_link_1"):
        meta = {"action": "click", "_resume_tool_name": name}
        assert not ActionExecutor._action_starts_server_work(
            "click", ActionExecutor._server_work_tool_name(meta)
        ), name
