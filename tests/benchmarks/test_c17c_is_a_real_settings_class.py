"""C17c must be a class, not a placeholder asking the operator for a goal.

MEASURED before this change: C17c reported ``steps=0, wall=0s, pass_kind=None``.
``_c17c_spec()`` returned ``max_steps=0, target=None, goal="", verifier=None``
unless the operator exported ``HYDRA_CDP_ENDPOINT`` + ``HYDRA_C17C_TARGET`` +
``HYDRA_C17C_GOAL`` -- i.e. the class only existed if a human launched Chrome
with a debug port and wrote the task themselves. That is the shape the vision
rules out ("a capability needing a human to launch Chrome, set an env var, or
write a config file is an experiment, not a product").

The family gap C17c fills:
  C17a  fill a public multi-field form               -> stops before the result
  C17b  begin account signup                         -> stops at the create brink
  C17d  subscribe an email to a newsletter           -> stops at the opt-in brink
  C17c  COMMIT a settings change and prove it STUCK  <- the only one that commits

So C17c is "change a setting on a real site, save it, and prove the save
persisted across a page load". Mojeek's Preferences page does this for an
anonymous visitor: the form POSTs, the site answers "Your Settings have been
saved.", and a later plain load of /preferences prints a cookieless Preferences
URL that ENCODES the saved values.

The verifier grades that persistence, not a substring:
  * ``t=20`` / ``safe=1`` appear NOWHERE in the goal, so restating the task
    cannot pass (the recorded ``['upc','poetry']`` failure mode);
  * MEASURED live: ``GET /preferences?t=20&safe=1`` renders the same cookieless
    URL with no cookie and no save -- so a run that reaches the artifact by
    putting the values in a request URL is disqualified, not credited.
"""
from __future__ import annotations

import asyncio

import benchmarks.realsite_board as board

_SAVED_LINK = "https://www.mojeek.com/?t=20&safe=1"


def _c17c():
    return {t.n: t for t in board.build_tasks()}["C17c"]


def _step(tool, action, args=None, result=None, status="success"):
    return {
        "tool": tool,
        "action": action,
        "args": args or {},
        "status": status,
        "result": result,
    }


def _genuine_trace():
    return [
        _step("navigate", "navigate", {"url": "https://www.mojeek.com/preferences"}),
        _step("select_results_per_page", "select_option", {"value": "20 results"}),
        _step("click_safe_search", "click", {"name": "Safe Search"}),
        _step("click_save_preferences", "click", {"name": "Save"},
              result="Your Settings have been saved. Click here to return to Search."),
        _step("navigate", "navigate", {"url": "https://www.mojeek.com/preferences"},
              result=(
                  "Cookieless: copy the Preferences URL below then bookmark it "
                  f"or set it as your homepage for a cookieless Mojeek. {_SAVED_LINK}"
              )),
    ]


def test_c17c_is_not_a_zero_step_placeholder(monkeypatch):
    monkeypatch.delenv("HYDRA_CDP_ENDPOINT", raising=False)
    monkeypatch.delenv("HYDRA_C17C_TARGET", raising=False)
    monkeypatch.delenv("HYDRA_C17C_GOAL", raising=False)

    spec = _c17c()

    assert spec.max_steps > 0, spec.notes
    assert spec.target, spec.notes
    assert spec.goal.strip(), spec.notes
    assert spec.verifier is not None, spec.notes


def test_the_goal_never_leaks_the_values_the_verifier_grades():
    goal = _c17c().goal.lower()

    assert "t=20" not in goal
    assert "safe=1" not in goal


def test_a_restated_goal_does_not_pass():
    answer = (
        "I set Results per page to 20 results and turned Safe Search on, "
        "then saved the preferences."
    )

    ok, evidence = asyncio.run(board.verify_c17c(answer, {"status": "completed", "trace": []}))

    assert ok is False, evidence
    assert "saved_link_in_content=False" in evidence


def test_a_save_claim_with_no_persisted_link_does_not_pass():
    run = {"status": "completed", "trace": _genuine_trace()[:4]}

    ok, evidence = asyncio.run(board.verify_c17c(f"Saved. {_SAVED_LINK}", run))

    assert ok is False, evidence
    assert "saved_link_in_content=False" in evidence


def test_putting_the_values_in_the_request_url_is_disqualified():
    """MEASURED: /preferences?t=20&safe=1 prints the artifact with no save."""
    run = {
        "status": "completed",
        "trace": [
            _step("navigate", "navigate",
                  {"url": "https://www.mojeek.com/preferences?t=20&safe=1"},
                  result=f"Cookieless ... {_SAVED_LINK}"),
            _step("click_save", "click", {"name": "Save"}),
            _step("read_page", "extract_content", {},
                  result=f"Cookieless ... {_SAVED_LINK}"),
        ],
    }

    ok, evidence = asyncio.run(board.verify_c17c(
        f"Results per page 20, Safe Search on. {_SAVED_LINK}", run))

    assert ok is False, evidence
    assert "prefs_in_request_url=True" in evidence


def test_a_genuine_save_and_reload_passes():
    run = {"status": "completed", "trace": _genuine_trace()}
    answer = (
        "Saved on Mojeek: Results per page = 20 results, Safe Search = on. "
        f"The cookieless Preferences URL now reads {_SAVED_LINK}"
    )

    ok, evidence = asyncio.run(board.verify_c17c(answer, run))

    assert ok is True, evidence
