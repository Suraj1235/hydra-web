"""Recovery ladders on the page, each inside its bound (§14.4.2, §14.10.1)."""

from __future__ import annotations

from typing import Any

import pytest

from execute_support import BASE, SITE, arg, element, harness, page, read_capability, replace_snapshot, write_capability
from hydra_aci.core.ports import ActReport, CapturedRequest, ChooseReply, SettleReport, WebMcpTool
from hydra_aci.core.schema import (Condition, ConditionKind, EffectState, Expectation, FailureClass, FormFactor,
                                   GuidedStep, HumanStep, Layout, LayoutBinding, McpArg, PageBinding, PageState,
                                   ParamRef, Source, Trust, VariantKey, Verb, Verdict, WebMcpBinding)
from hydra_aci.core.testing import FakeModelProvider, FakePage, make_param

pytestmark = pytest.mark.asyncio

LAYOUT = Layout(form_factor=FormFactor.WIDE, variant=VariantKey(host="fake"))  # FakePage's layout


def click(name: str) -> HumanStep:
    return HumanStep(verb=Verb.CLICK, target=element("button", name))


def results_command(*steps: HumanStep, **fields: Any) -> Any:
    """A read whose only binding is this layout's page steps."""

    fields.setdefault("expected", Expectation(element=element("heading", "Results")))
    return read_capability(binding=None, layouts=(LayoutBinding(layout=LAYOUT, binding=PageBinding(steps=steps)),),
                           **fields)


def navigable(target: FakePage, *, state: PageState, then: PageState, visits: list[str]) -> None:
    """A goto reloads the search page in state ``then``."""

    replace_snapshot(target, state=state)

    async def goto(url: str, *, timeout_s: float = 0) -> SettleReport:
        visits.append(url)
        replace_snapshot(target, element("button", "Search"), url=url, state=then)
        return SettleReport(state=then, epoch=target.snapshot_value.epoch)

    target.goto = goto  # type: ignore[method-assign]


async def test_an_error_page_is_re_entered_once_and_the_route_remembered() -> None:
    """EXE-109: one re-entry per state per node; the route that worked is kept in the dossier."""

    h = harness()
    command = results_command(click("Search"), params=())
    target = page()
    visits: list[str] = []
    navigable(target, state=PageState.ERROR, then=PageState.LOADED, visits=visits)
    target.on_act = lambda t, step, handle: replace_snapshot(t, element("heading", "Results"))
    result = await h.executor.run(command, {}, h.context(page=target))
    assert result.verdict is Verdict.PASSED, result.detail
    assert visits == [f"{BASE}/"] and "re-entered at" in result.detail
    profile = await h.store.get_profile(SITE)
    assert profile is not None and profile.dossier.reentry_routes[0].state == "error"

    broken = page()
    visits.clear()
    navigable(broken, state=PageState.ERROR, then=PageState.ERROR, visits=visits)
    first = await h.executor.run(command, {}, h.context(page=broken, node="n2"))
    second = await h.executor.run(command, {}, h.context(page=broken, node="n2"))
    assert first.failure is second.failure is FailureClass.WRONG_STATE
    assert len(visits) == 1, "the second failure in the same state must not re-enter again"
    assert first.detail.startswith("NOT COMPLETED (wrong_state)")


def tool_command() -> Any:
    params = (make_param("day").evolve(maps_to=(McpArg(name="day"),)),)
    return read_capability(params=params, source=Source.WEBMCP, trust=Trust.PUBLISHED,
                           binding=WebMcpBinding(origin=BASE, tool="list_slots"))


@pytest.mark.parametrize(("answer", "passes", "reentries"), [("wrong_state", True, 1), ("unrecoverable", False, 0)])
async def test_an_unknown_failure_gets_one_model_call_to_name_it(answer: str, passes: bool, reentries: int) -> None:
    """EXE-117: the model names a class or says it cannot be recovered; it is asked once per step."""

    model = FakeModelProvider(choices=[ChooseReply(choice=answer)])
    h = harness(model=model)
    target = page(url=f"{BASE}/book")
    target.tools = [WebMcpTool(name="list_slots", description="", origin=BASE, annotations={"readOnlyHint": True},
                               input_schema={"type": "object"})]
    calls: list[int] = []

    async def call_webmcp(name: str, args: Any, *, timeout_s: float) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("widget went sideways")
        return {"slots": [{"id": "s1", "time": "19:00"}]}

    target.call_webmcp = call_webmcp  # type: ignore[method-assign]
    visits: list[str] = []

    async def goto(url: str, *, timeout_s: float = 0) -> SettleReport:
        visits.append(url)
        return SettleReport(state=PageState.LOADED, epoch=2)

    target.goto = goto  # type: ignore[method-assign]
    result = await h.executor.run(tool_command(), {"day": arg("2027-03-01")}, h.context(page=target))
    assert (result.verdict is Verdict.PASSED) is passes, result.detail
    assert len(model.calls) == 1 and len(visits) == reentries


class FormPage(FakePage):
    """A FakePage that marks invalid fields the way the runtime reports them."""

    errors: list[dict[str, str]] = []

    async def call_main(self, name: str, *args: Any) -> Any:
        return self.errors if name == "fieldErrors" else None


async def test_a_refused_field_is_retyped_once_in_the_format_the_form_states() -> None:
    """EXE-36/110: same value, the site's format, once per field; the next visit types it right first."""

    h = harness()
    steps = (HumanStep(verb=Verb.TYPE, target=element("textbox", "Date"), value=ParamRef(name="date")), click("Search"))
    command = results_command(*steps, params=(make_param("date"),))

    def form_page() -> FormPage:
        base = page(element("textbox", "Date"), element("button", "Search"))
        target = FormPage(base.snapshot_value)
        typed: list[str] = []

        def act(t: FakePage, step: HumanStep, handle: str | None) -> None:
            value = t.acts[-1][2]
            if step.verb is Verb.TYPE:
                typed.append(value or "")
            elif typed[-1] == "18/01/2027":
                t.errors = []  # type: ignore[attr-defined]
                replace_snapshot(t, element("heading", "Results"))
            else:
                t.errors = [{"name": "Date", "message": "Use the format DD/MM/YYYY"}]  # type: ignore[attr-defined]

        target.on_act = act
        return target

    first = form_page()
    result = await h.executor.run(command, {"date": arg("2027-01-18")}, h.context(page=first))
    assert result.verdict is Verdict.PASSED, result.detail
    assert [a[2] for a in first.acts if a[0].verb is Verb.TYPE] == ["2027-01-18", "18/01/2027"]
    assert "retyped and accepted" in result.detail

    second = form_page()
    result = await h.executor.run(command, {"date": arg("2027-01-18")}, h.context(page=second, node="n2"))
    assert result.verdict is Verdict.PASSED and [a[2] for a in second.acts if a[0].verb is Verb.TYPE] == ["18/01/2027"]


async def test_a_value_that_cannot_be_reformatted_is_left_to_the_person() -> None:
    """EXE-110: never a guessed or invented value; the result names the field and the site's message."""

    h = harness()
    steps = (HumanStep(verb=Verb.TYPE, target=element("textbox", "Date"), value=ParamRef(name="date")), click("Search"))
    command = results_command(*steps, params=(make_param("date"),))
    base = page(element("textbox", "Date"), element("button", "Search"))
    target = FormPage(base.snapshot_value)

    def act(t: FakePage, step: HumanStep, handle: str | None) -> None:
        if step.verb is Verb.CLICK:
            t.errors = [{"name": "Date", "message": "Use DD/MM/YYYY"}]  # type: ignore[attr-defined]

    target.on_act = act
    result = await h.executor.run(command, {"date": arg("next Friday")}, h.context(page=target))
    assert result.verdict is Verdict.FAILED and result.failure is FailureClass.REJECTION
    assert "Date: Use DD/MM/YYYY" in result.detail
    assert [a[0].verb for a in target.acts] == [Verb.TYPE, Verb.CLICK]


@pytest.mark.parametrize(("status", "state"), [(422, EffectState.FAILED), (408, EffectState.UNCONFIRMED)])
async def test_a_page_write_the_site_refused_applied_nothing(status: int, state: EffectState) -> None:
    """A 4xx answer means nothing changed; a 408 may have, so it is never sent again."""

    h = harness()
    sent = CapturedRequest(id="r1", method="POST", url=f"{BASE}/cart/add", status=status)
    capability = write_capability(steps=(GuidedStep(say="add", human=click("Add to cart"),
                                                    expect=Expectation(element=element("status", "Added"))),),
                                  binding=None, layouts=(LayoutBinding(layout=LAYOUT, binding=PageBinding(
                                      steps=(click("Add to cart"),))),))
    target = page(element("button", "Add to cart"))
    target.on_act = lambda t, step, handle: ActReport(performed=True, requests=(sent,))
    args = {"sku": arg("a"), "qty": arg(1)}
    result = await h.executor.run(capability, args, h.context(page=target))
    assert result.verdict is Verdict.FAILED
    assert [e.state for e in await h.store.effects("task_1")] == [state]
    again = await h.executor.run(capability, args, h.context(page=target))
    assert len(target.acts) == (2 if state is EffectState.FAILED else 1), again.detail


async def test_a_precondition_is_checked_before_acting_and_one_re_entry_tried() -> None:
    """EXE-13/15: the page must match before a step runs; still wrong after one re-entry is drift."""

    h = harness()
    pre = (Condition(kind=ConditionKind.PAGE_MATCHES, expect=Expectation(url=f"{BASE}/search")),)
    command = results_command(click("Search"), params=(), pre=pre)
    target = page(element("button", "Search"), url=f"{BASE}/other")
    visits: list[str] = []

    async def goto(url: str, *, timeout_s: float = 0) -> SettleReport:
        visits.append(url)
        replace_snapshot(target, element("button", "Search"), url=url)
        return SettleReport(state=PageState.LOADED, epoch=target.snapshot_value.epoch)

    target.goto = goto  # type: ignore[method-assign]
    target.on_act = lambda t, step, handle: replace_snapshot(t, element("heading", "Results"))
    result = await h.executor.run(command, {}, h.context(page=target))
    assert result.verdict is Verdict.PASSED and visits == [f"{BASE}/search"] and len(target.acts) == 1

    stuck = page(element("button", "Search"), url=f"{BASE}/other")

    async def stays(url: str, *, timeout_s: float = 0) -> SettleReport:
        return SettleReport(state=PageState.LOADED, epoch=stuck.snapshot_value.epoch)

    stuck.goto = stays  # type: ignore[method-assign]
    result = await h.executor.run(command, {}, h.context(page=stuck, node="n2"))
    assert result.failure is FailureClass.WRONG_STATE and stuck.acts == []
    profile = await h.store.get_profile(SITE)
    assert profile is not None and profile.drift_checks[-1].capability == command.id
