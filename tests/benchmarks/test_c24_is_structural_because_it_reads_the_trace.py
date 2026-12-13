"""C24 earns its STRUCTURAL marking by checking the TRACE, not only the page.

The dump-demotion fix marked verify_c24_checkout_complete structural on the
claim that "a page dump cannot fake it". Its adversarial verifier showed that
claim false: the verifier was a pure content-marker check ('checkout-complete'
in extract_text + browser_launched), and saucedemo's /checkout-complete.html is
directly navigable once logged in -- a dump of it satisfies the marker with zero
checkout actions performed.

A real checkout is login -> add to cart -> cart -> checkout -> fill -> finish:
well over three successful browser actuations. A dump has none. So the class
now also requires >=3 successful browser actuator steps in the trace, the same
shape C10/C11 already use. Then, and only then, is "structural" honest.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from benchmarks.realsite_board import verify_c24_checkout_complete  # noqa: E402

MARKER_PAGE = "Checkout: Complete!  THANK YOU FOR YOUR ORDER  Your order has been dispatched"


def _run(trace, text=MARKER_PAGE):
    result = {
        "browser_launched": True,
        "status": "completed",
        "trace": trace,
        # the harness reads retrieved content from trace results; a bare dump lands here
        "data": text,
    }
    return asyncio.run(verify_c24_checkout_complete("", result))


def _step(action, ok=True):
    return {"tool": f"{action}_x", "action": action, "status": "success" if ok else "failed"}


def test_a_dump_of_the_complete_page_with_no_actions_is_not_a_checkout():
    ok, ev = _run(trace=[])
    assert ok is False, ev
    assert "ok_browser_steps=0" in ev


def test_a_marker_reached_after_real_checkout_actions_passes():
    trace = [_step("submit_form"), _step("click"), _step("click"), _step("type"), _step("click")]
    ok, ev = _run(trace=trace)
    assert ok is True, ev


def test_two_actions_are_not_enough_to_call_it_a_checkout():
    ok, ev = _run(trace=[_step("click"), _step("click")])
    assert ok is False, ev


def test_failed_actions_do_not_count():
    trace = [_step("click", ok=False), _step("click", ok=False), _step("click", ok=False), _step("click")]
    ok, ev = _run(trace=trace)
    assert ok is False, ev
