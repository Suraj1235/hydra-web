"""A browser action with no page must tell the driver how to get one.

MEASURED at d0c0524 on board classes C19/C20/C21, intermittently::

    {'success': False, 'error': "Browser action 'semantic_extract' requires an
     active page"}

That envelope became the run's entire findings, the synthesizer correctly
reported the answer absent, and the class failed. The guard itself is RIGHT -- a
page-requiring action with `page is None` must refuse. What is wrong is that the
refusal is a DEAD END: no remedy named, no `retryable` flag, nothing the driver
can act on. It reads as "this is impossible" when the truth is "not yet".

THE REMEDY EXISTS AND IS ONE STEP AWAY. `navigate` is in the same helper set and
CREATES the page these actions require. A driver told that would call it; a
driver handed a bare error stops.

Same shape as the fix that flipped C10 (`a5dae2b`): an unsolved challenge became
a FAILED ACTION carrying `retryable: True` and a named alternative, and the
driver routed to another source instead of dying. The pattern is that a refusal
must carry its own way forward.

WHY NOT JUST WITHHOLD THE TOOL: `_helper_tools()` offers 8 tools of which 7 are
browser actions -- including `navigate` itself. Filtering them when no page
exists would delete the escalation path and turn an intermittent failure into a
permanent one. `navigate` CREATES a page; `semantic_extract`, `visual_mark`,
`evaluate_js`, `scroll` and `extract_content` REQUIRE one. Only the second group
can be refused, and only with a remedy attached.
"""

from __future__ import annotations

import pytest

from hydra_aci.action_executor import _missing_page_result


class TestTheRefusalIsActionable:
    def test_it_still_refuses(self) -> None:
        out = _missing_page_result("semantic_extract")
        assert out["success"] is False

    def test_it_names_the_action(self) -> None:
        assert "semantic_extract" in str(_missing_page_result("semantic_extract"))

    def test_it_names_navigate_as_the_remedy(self) -> None:
        # The whole point: the driver must learn what to do next.
        blob = str(_missing_page_result("semantic_extract")).lower()
        assert "navigate" in blob, "the refusal does not tell the driver how to get a page"

    def test_it_is_retryable(self) -> None:
        # "Not yet" is not "impossible". A bare failure reads as a dead end and
        # the run stops on it.
        out = _missing_page_result("semantic_extract")
        err = out.get("error")
        assert isinstance(err, dict) and err.get("retryable") is True

    def test_it_carries_a_typed_code(self) -> None:
        out = _missing_page_result("scroll")
        assert out["error"]["code"] == "no_active_page"

    @pytest.mark.parametrize(
        "action", ["semantic_extract", "visual_mark", "evaluate_js", "scroll", "extract_content"]
    )
    def test_every_page_requiring_action_gets_the_same_shape(self, action: str) -> None:
        out = _missing_page_result(action)
        assert out["success"] is False
        assert out["error"]["retryable"] is True
        assert "navigate" in str(out).lower()


class TestItIsNotASuccess:
    def test_it_never_reports_success(self) -> None:
        # The opposite failure -- a refusal dressed as a pass -- is the worse one.
        assert _missing_page_result("semantic_extract")["success"] is not True

    def test_it_carries_no_content(self) -> None:
        out = _missing_page_result("extract_content")
        assert not out.get("content")
        assert not out.get("data")
