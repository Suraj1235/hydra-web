"""The settle must wait for the VALUE THE GOAL ASKS FOR, not just for quiet.

MEASURED live on ticketmaster.com, 2026-08-12, three event pages:

    networkidle fired at   3.7s / 7.3s / never
    body text > 700 chars  ~1s   / ~1s  / ~1s
    first PRICE in text    26.1s / 16.2s / (page in maintenance)

Both signals the recompile settle owned were therefore satisfied 9-19 seconds
BEFORE the value existed on the page. The AXTree was then compiled over a page
that genuinely had no price, so ``has_price=False`` after eight real browser
steps was never an extraction defect -- there was nothing there to extract.

These tests pin the third signal: a bounded, per-session-budgeted wait for every
value KIND :func:`goal_value_types` reads out of the goal, using the same
``VALUE_PATTERNS`` shapes every other value-aware mechanism in the codebase
reads, so a kind added there is waited for here with no second table.
"""
from __future__ import annotations

import time
from typing import Any, List
from unittest.mock import MagicMock

import pytest

from hydra_aci.data.fetch_ladder import PAGE_TEXT_JS, wait_for_goal_value
from hydra_aci.sdk import HydraSDK

#: The chrome-and-nav shell a heavy SPA hydrates within a second. Long enough to
#: clear the render-content threshold, and it carries a DATE (the goal implies
#: price AND date) so the test cannot pass by waiting on the easy kind.
SHELL = (
    "Kesha: The Freedom Tour\nWed, Aug 12, 2026, 7:00 PM\n"
    "Truliant Amphitheater, Charlotte, NC\n" + ("filler nav text " * 60)
)
#: The same page once its ticket list has streamed in.
HYDRATED = SHELL + "\nFESTIVAL LAWN\n$27.50\nRESERVED\n$40.00 each"

PRICE_GOAL = (
    "Search for any upcoming concert event, pick a date and a seating section, "
    "and state the price including any dynamic/service fees shown."
)


class _HydratingPage:
    """A page whose value appears only after *reveal_after* text reads."""

    def __init__(self, reveal_after: int, *, never: bool = False) -> None:
        self.reveal_after = reveal_after
        self.never = never
        self.text_reads = 0
        self.order: List[str] = []

    async def wait_for_load_state(self, state: str) -> None:
        self.order.append(f"networkidle:{state}")

    async def wait_for_function(self, expr: str, arg: Any = None, timeout: Any = None) -> None:
        self.order.append("render_wait")

    async def evaluate(self, expression: Any, *args: Any, **kwargs: Any) -> Any:
        if expression == PAGE_TEXT_JS:
            self.text_reads += 1
            self.order.append("read_text")
            if self.never or self.text_reads <= self.reveal_after:
                return SHELL
            return HYDRATED
        # Every other evaluate on this page is a consent/NUX dismissal probe.
        return None

    async def wait_for_timeout(self, ms: int) -> None:
        return None


def _stub_compile(sdk: HydraSDK, order: List[str]) -> None:
    async def _fake_compile(page: Any) -> dict:
        order.append("compile")
        return {"simplified": {"role": "Root", "name": "p", "children": []}, "fingerprint": "fp"}

    sdk.compiler.compile_tree = _fake_compile  # type: ignore[assignment]
    sdk.compiler.to_markdown = MagicMock(return_value="md")
    sdk.schema_engine.compile_schema = MagicMock(return_value=[])
    sdk._collect_native_head_capabilities = MagicMock(return_value={})  # type: ignore[assignment]
    sdk._sync_session_capabilities = MagicMock()  # type: ignore[assignment]


def _install(sdk: HydraSDK, session_id: str, page: Any, goal: str) -> None:
    sdk.kernel.sessions[session_id] = {
        "session_id": session_id,
        "target": "https://www.ticketmaster.com/",
        "goal": goal,
        "enclave": MagicMock(page=page),
        "capabilities": [],
    }


# -- the unit: wait_for_goal_value ------------------------------------------


@pytest.mark.asyncio
async def test_waits_until_every_implied_kind_is_present() -> None:
    page = _HydratingPage(reveal_after=3)

    found = await wait_for_goal_value(page, PRICE_GOAL, timeout_ms=10_000, poll_ms=1)

    assert found is True
    # It did NOT settle on the shell, which already satisfied the `date` kind.
    assert page.text_reads == 4


@pytest.mark.asyncio
async def test_returns_immediately_when_the_goal_implies_no_value_kind() -> None:
    page = _HydratingPage(reveal_after=99)

    found = await wait_for_goal_value(
        page, "What is the title of the current #1 story?", timeout_ms=10_000, poll_ms=1
    )

    assert found is True
    assert page.text_reads == 0  # nothing to wait for, so the page is never read


@pytest.mark.asyncio
async def test_is_bounded_when_the_value_never_arrives() -> None:
    page = _HydratingPage(reveal_after=0, never=True)
    started = time.monotonic()

    found = await wait_for_goal_value(page, PRICE_GOAL, timeout_ms=300, poll_ms=10)

    elapsed = time.monotonic() - started
    assert found is False
    assert elapsed < 5.0, f"the wait must honour its bound, took {elapsed:.1f}s"


@pytest.mark.asyncio
async def test_no_ops_on_a_page_that_cannot_be_evaluated() -> None:
    page = MagicMock(spec=[])  # no `evaluate`
    assert await wait_for_goal_value(page, PRICE_GOAL, timeout_ms=10_000) is True


@pytest.mark.asyncio
async def test_never_raises_when_the_page_read_fails() -> None:
    class _Detached:
        async def evaluate(self, expression: Any, *a: Any, **k: Any) -> Any:
            raise RuntimeError("Execution context was destroyed (navigation)")

    assert await wait_for_goal_value(_Detached(), PRICE_GOAL, timeout_ms=10_000) is True


# -- the seam: refresh_schemas(settle=True) ---------------------------------


@pytest.mark.asyncio
async def test_settle_compiles_only_after_the_goal_value_appeared() -> None:
    """THE REGRESSION THIS EXISTS FOR: the compile must not race the value."""
    sdk = HydraSDK()
    order: List[str] = []
    _stub_compile(sdk, order)
    page = _HydratingPage(reveal_after=2)
    page.order = order
    _install(sdk, "s-value", page, PRICE_GOAL)
    sdk.config.value_settle_timeout_s = 5.0

    await sdk.refresh_schemas("s-value", settle=True)

    assert "compile" in order
    reads_before_compile = order.index("compile")
    assert order[:reads_before_compile].count("read_text") == 3, order
    # And the settle's three signals all precede the compile.
    assert order.index("networkidle:networkidle") < reads_before_compile
    assert order.index("render_wait") < reads_before_compile


@pytest.mark.asyncio
async def test_a_session_cannot_spend_more_than_its_value_settle_budget() -> None:
    """The bound that makes this safe to leave running unattended: a page that
    never shows the value must not let a 16-step run spend its wall waiting."""
    sdk = HydraSDK()
    order: List[str] = []
    _stub_compile(sdk, order)
    page = _HydratingPage(reveal_after=0, never=True)
    _install(sdk, "s-budget", page, PRICE_GOAL)
    sdk.config.value_settle_timeout_s = 0.4
    sdk.config.value_settle_budget_s = 0.4

    await sdk.refresh_schemas("s-budget", settle=True)
    spent_first = sdk.kernel.sessions["s-budget"]["_value_settle_spent_s"]
    assert spent_first > 0.0

    reads_after_first = page.text_reads
    await sdk.refresh_schemas("s-budget", settle=True)

    # The budget was already gone, so the second settle waited for nothing.
    assert page.text_reads == reads_after_first, (
        "the per-session budget was exhausted, so no further goal-value waiting "
        "may happen"
    )


@pytest.mark.asyncio
async def test_settle_false_still_does_not_touch_the_page() -> None:
    sdk = HydraSDK()
    order: List[str] = []
    _stub_compile(sdk, order)
    page = _HydratingPage(reveal_after=0)
    page.order = order
    _install(sdk, "s-off", page, PRICE_GOAL)

    await sdk.refresh_schemas("s-off")

    assert order == ["compile"]
    assert page.text_reads == 0
