"""Human steps and page rungs: settle, check, act, verify, record; recovery within its bounds."""

from __future__ import annotations

from typing import Any

import pytest

from execute_support import (BASE, SITE, arg, element, harness, page, read_capability, replace_snapshot, respond,
                             write_capability)
from hydra_aci.core.ports import ActReport, CapturedRequest, ChooseReply
from hydra_aci.core.schema import (ComponentBinding, ComponentKind, ComponentOp, DriftFingerprint, EffectState,
                                   Expectation, FailureClass, FormFactor, GoalRef, GuidedStep, HumanStep, Layout,
                                   LayoutBinding, McpArg, OutputSchema, PageBinding, PageState, ParamRef,
                                   SideEffectLabel, Source, Trust, VariantKey, Verb, Verdict, WallKind, WebMcpBinding)
from hydra_aci.core.ports import WebMcpTool
from hydra_aci.core.testing import FakeModelProvider, FakePage, make_param

pytestmark = pytest.mark.asyncio
LAYOUT = Layout(form_factor=FormFactor.WIDE, variant=VariantKey(host="fake"))


def click(name: str, role: str = "button") -> HumanStep:
    return HumanStep(verb=Verb.CLICK, target=element(role, name))


def shows(name: str, role: str = "heading") -> Expectation:
    return Expectation(element=element(role, name))


def reveal(*elements: Any, **changes: Any) -> Any:
    def act(target: FakePage, step: HumanStep, handle: str | None) -> None:
        replace_snapshot(target, *elements, **changes)

    return act


async def test_a_click_passes_only_when_the_declared_effect_is_seen() -> None:
    """EXE-25/51: the postcondition is the effect, not the gesture."""

    h = harness()
    target = page(element("link", "Orders"))
    target.on_act = reveal(element("heading", "Your orders"), url=f"{BASE}/orders")
    result = await h.executor.run_step(click("Orders", "link"), shows("Your orders"), {}, h.context(page=target))
    assert result.verdict is Verdict.PASSED, result.detail
    assert [a[0].verb for a in target.acts] == [Verb.CLICK]
    assert result.evidence[0].check.post is Verdict.PASSED and result.evidence[0].rung.value == "L1"
    assert result.evidence[0].check.expected == shows("Your orders")  # carried to the next call (§13.5.11)


async def test_a_click_with_no_effect_is_a_silent_non_effect_and_says_so() -> None:
    """EXE-111."""

    h = harness()
    target = page(element("button", "Show more"))
    result = await h.executor.run_step(click("Show more"), shows("More results"), {}, h.context(page=target))
    assert result.verdict is Verdict.FAILED and result.failure is FailureClass.SILENT_NON_EFFECT
    assert result.detail.startswith("NOT COMPLETED (silent_non_effect)")


async def test_a_click_with_a_weak_condition_is_unsure() -> None:
    h = harness()
    target = page(element("button", "Details"))
    result = await h.executor.run_step(click("Details"), Expectation(), {}, h.context(page=target))
    assert result.verdict is Verdict.UNSURE and result.detail.startswith("NOT VERIFIED")


async def test_typing_is_checked_by_the_verbs_own_read_back() -> None:
    h = harness()
    target = page(element("textbox", "City"))
    step = HumanStep(verb=Verb.TYPE, target=element("textbox", "City"), value=GoalRef(key="city"))
    result = await h.executor.run_step(step, Expectation(), {"city": arg("Pune")}, h.context(page=target))
    assert result.verdict is Verdict.PASSED and target.acts[0][2] == "Pune"
    assert result.evidence[0].action.args[0].value == "Pune"


async def test_nothing_acts_on_a_page_that_has_not_settled() -> None:
    """EXE-12: still loading after waiting once more means no act."""

    h = harness()
    target = page(element("button", "Search"), state=PageState.LOADING)
    result = await h.executor.run_step(click("Search"), shows("Results"), {}, h.context(page=target))
    assert result.verdict is Verdict.FAILED and target.acts == [] and "did not settle" in result.detail


async def test_a_check_page_is_polled_then_reported_as_a_wall() -> None:
    """EXE-104: a self-clearing check gets ten one-second polls."""

    h = harness()
    target = page(state=PageState.WALL)
    start = h.clock.monotonic()
    result = await h.executor.run_step(click("Search"), Expectation(), {}, h.context(page=target))
    assert result.failure is FailureClass.WALL_OR_RATE_LIMIT and h.clock.monotonic() - start >= 10
    assert result.wall is not None and result.wall.kind is WallKind.INTERACTIVE_CHECK and target.acts == []


async def test_an_overlay_is_closed_with_the_most_private_choice_at_most_twice() -> None:
    """EXE-10/108: 'Accept all' is never clicked; two closes per overlay."""

    h = harness()
    banner = (element("button", "Accept all"), element("button", "Reject all"), element("button", "Search"))
    target = page(*banner, state=PageState.OVERLAY)
    clicked: list[str] = []

    def dismiss(t: FakePage, step: HumanStep, handle: str | None) -> None:
        assert step.target is not None
        clicked.append(step.target.name or "")
        if step.target.name == "Reject all":
            replace_snapshot(t, element("button", "Search"))
        else:
            replace_snapshot(t, element("button", "Search"), element("heading", "Results"))

    target.on_act = dismiss
    result = await h.executor.run_step(click("Search"), shows("Results"), {}, h.context(page=target))
    assert result.verdict is Verdict.PASSED and clicked == ["Reject all", "Search"]
    profile = await h.store.get_profile(SITE)
    assert profile is not None and profile.dossier.obstructions[0].close == "Reject all"

    stubborn = page(element("button", "Close"), element("button", "Search"), state=PageState.OVERLAY)
    result = await h.executor.run_step(click("Search"), shows("Results"), {}, h.context(page=stubborn, node="n2"))
    assert result.failure is FailureClass.OBSTRUCTION and len(stubborn.acts) == 2


async def test_a_covered_target_closes_the_overlay_and_acts_again() -> None:
    h = harness()
    target = page(element("button", "Search"), element("button", "No thanks"))
    state = {"covered": True}

    def act(t: FakePage, step: HumanStep, handle: str | None) -> ActReport | None:
        if step.target is not None and step.target.name == "No thanks":
            state["covered"] = False
            return None
        if state["covered"]:
            replace_snapshot(t, element("button", "Search"), element("button", "No thanks"), state=PageState.OVERLAY)
            return ActReport(performed=False, detail="the element is not clickable: covered by div.modal")
        replace_snapshot(t, element("heading", "Results"))
        return None

    target.on_act = act
    result = await h.executor.run_step(click("Search"), shows("Results"), {}, h.context(page=target))
    assert result.verdict is Verdict.PASSED, result.detail
    assert [a[0].target.name for a in target.acts if a[0].target] == ["Search", "No thanks", "Search"]


async def test_an_element_that_does_not_resolve_is_never_guessed() -> None:
    """EXE-14."""

    h = harness()
    target = page(element("button", "Search"))
    result = await h.executor.run_step(click("Book flight"), Expectation(), {}, h.context(page=target))
    assert result.verdict is Verdict.FAILED and target.acts == [] and "no element matches" in result.detail


@pytest.mark.parametrize(("name", "needs"), [("Place order", "financial"), ("Delete account", "destructive"),
                                             ("Send", "send"), ("Continue", "unvalidated_act")])
async def test_a_plan_step_that_would_change_something_is_not_clicked(name: str, needs: str) -> None:
    """§16.4: a plan's own step never pays, deletes, sends or makes an unknown write unasked."""

    h = harness()
    target = page(element("button", name))
    result = await h.executor.run_step(click(name), shows("Done"), {}, h.context(page=target))
    assert result.verdict is Verdict.FAILED and needs in result.detail and target.acts == []
    assert result.failure is None


async def test_a_read_step_returns_the_text_as_a_timed_value() -> None:
    h = harness()
    target = page(element("status", "Balance"))
    target.on_act = lambda t, s, hd: ActReport(performed=True, detail="Balance: 12.40 EUR")
    step = HumanStep(verb=Verb.READ, target=element("status", "Balance"))
    result = await h.executor.run_step(step, Expectation(), {}, h.context(page=target))
    assert result.verdict is Verdict.PASSED
    value = result.values["Balance"]
    assert value.value == "Balance: 12.40 EUR" and value.read_at == h.clock.now()
    record = await h.store.get_evidence(value.evidence)
    assert record is not None and record.verbatim is not None and "12.40" in record.verbatim.text


# -- rung descent to the human face ---------------------------------------------------------------


def guided_search(expect: Expectation | None = None, **fields: Any) -> Any:
    steps = (GuidedStep(say="type the query", human=HumanStep(verb=Verb.TYPE, target=element("searchbox", "Search"),
                                                             value=ParamRef(name="q"))),
             GuidedStep(say="search", human=click("Search"), expect=expect or shows("Results")))
    return read_capability(steps=steps, **fields)


async def test_a_broken_request_falls_back_to_the_human_face() -> None:
    """EXE-19, BUILD: a broken command descends one rung at a time, ending at L1."""

    h = harness()
    h.egress.routes[("GET", f"{BASE}/api/products?q=mug")] = respond(b"gone", 404)
    target = page(element("searchbox", "Search"), element("button", "Search"))

    def act(t: FakePage, step: HumanStep, handle: str | None) -> None:
        if step.verb is Verb.CLICK:
            replace_snapshot(t, element("heading", "Results"))

    target.on_act = act
    capability = guided_search()
    result = await h.executor.run(capability, {"q": arg("mug")}, h.context(page=target))
    assert result.verdict is Verdict.PASSED, result.detail
    assert [a[0].verb for a in target.acts] == [Verb.TYPE, Verb.CLICK]
    assert [e.rung.value for e in result.evidence][:3] == ["L3", "L1", "L1"]
    assert "used L1 dom after L3 observed_request failed" in result.detail


async def test_a_fallback_step_with_a_side_effect_needs_a_preview() -> None:
    """EXE-23/24: on a fallback, a write step without an exact postcondition defers to the model."""

    h = harness()
    steps = (GuidedStep(say="add", human=click("Add to cart")),
             GuidedStep(say="open the cart", human=click("View cart", "link"), expect=shows("Your cart")))
    capability = write_capability(steps=steps)
    target = page(element("button", "Add to cart"), element("link", "View cart"))
    result = await h.executor.run(capability, {"sku": arg("a"), "qty": arg(1)}, h.context(page=target))
    assert result.verdict is Verdict.FAILED and "postcondition to preview" in result.detail
    assert target.acts == [] and await h.store.effects("task_1") == []


async def test_a_relabelled_commit_control_is_a_different_command() -> None:
    """EXE-18: a button that used to save a draft now says 'Send'."""

    h = harness()
    drift = DriftFingerprint(side_effect_label=SideEffectLabel(label="Save draft", role="button"))
    steps = (GuidedStep(say="save", human=click("Save draft"), expect=shows("Saved", "status")),)
    capability = write_capability(steps=steps, drift=drift)
    target = page(element("button", "Send"))

    async def resolve(descriptor: Any, *, write: bool = False) -> Any:
        from hydra_aci.core.ports import Resolution

        return Resolution("e0", score=1.0, margin=1.0, epoch=1)

    target.resolve = resolve  # type: ignore[method-assign]
    result = await h.executor.run(capability, {"sku": arg("a"), "qty": arg(1)}, h.context(page=target))
    assert result.verdict is Verdict.FAILED and target.acts == []
    assert "different command" in result.detail and await h.store.effects("task_1") == []


def cart_click(report: ActReport) -> Any:
    steps = (GuidedStep(say="add", human=click("Add to cart"), expect=shows("Added", "status")),)
    target = page(element("button", "Add to cart"))

    def act(t: FakePage, step: HumanStep, handle: str | None) -> ActReport:
        replace_snapshot(t, element("status", "Added"))
        return report

    target.on_act = act
    return write_capability(steps=steps), target


async def test_a_page_write_the_gate_held_did_not_happen() -> None:
    h = harness()
    held = CapturedRequest(id="r1", method="POST", url=f"{BASE}/cart/add", held=True)
    capability, target = cart_click(ActReport(performed=True, requests=(held,)))
    result = await h.executor.run(capability, {"sku": arg("a"), "qty": arg(1)}, h.context(page=target))
    assert result.verdict is Verdict.FAILED and "gate held" in result.detail
    [entry] = await h.store.effects("task_1")
    assert entry.state is EffectState.FAILED


async def test_a_page_write_is_confirmed_by_the_sites_answer_and_never_clicked_twice() -> None:
    h = harness()
    sent = CapturedRequest(id="r1", method="POST", url=f"{BASE}/cart/add", status=200, resource_type="fetch")
    capability, target = cart_click(ActReport(performed=True, requests=(sent,)))
    args = {"sku": arg("a"), "qty": arg(1)}
    result = await h.executor.run(capability, args, h.context(page=target))
    assert result.verdict is Verdict.PASSED, result.detail
    [entry] = await h.store.effects("task_1")
    assert entry.state is EffectState.CONFIRMED
    again = await h.executor.run(capability, args, h.context(page=target, step=1))
    assert "already committed" in again.detail and len(target.acts) == 1


async def test_a_banner_alone_does_not_prove_a_write() -> None:
    """§14.5.1: a toast without the server's answer is unsure."""

    h = harness()
    capability, target = cart_click(ActReport(performed=True))
    result = await h.executor.run(capability, {"sku": arg("a"), "qty": arg(1)}, h.context(page=target))
    assert result.verdict is Verdict.UNSURE and "read the write back" in result.detail
    [entry] = await h.store.effects("task_1")
    assert entry.state is EffectState.UNCONFIRMED


async def test_an_unsure_step_before_a_write_needs_the_one_model_check() -> None:
    """§13.5.11: a write is never reached on an unsure step; one counted check decides."""

    steps = (GuidedStep(say="pick", human=click("Large", "radio")),
             GuidedStep(say="add", human=click("Add to cart"), expect=shows("Added", "status")))
    sent = CapturedRequest(id="r1", method="POST", url=f"{BASE}/cart/add", status=200)
    for reply, verdict, clicks in ((None, Verdict.UNSURE, 1), ("done", Verdict.PASSED, 2),
                                   ("not_done", Verdict.FAILED, 1)):
        model = FakeModelProvider(choices=[ChooseReply(choice=reply)] if reply else [])
        h = harness(model=model if reply else None)
        target = page(element("radio", "Large"), element("button", "Add to cart"))

        def act(t: FakePage, step: HumanStep, handle: str | None) -> ActReport | None:
            if step.target is not None and step.target.name == "Add to cart":
                replace_snapshot(t, element("status", "Added"))
                return ActReport(performed=True, requests=(sent,))
            return None

        target.on_act = act
        capability = write_capability(steps=steps)
        result = await h.executor.run(capability, {"sku": arg("a"), "qty": arg(1)}, h.context(page=target))
        assert result.verdict is verdict and len(target.acts) == clicks, (reply, result.detail)


async def test_values_come_from_the_responses_behind_the_render_not_the_text() -> None:
    """EXE-56: the captured JSON gives typed values; rendered text is only the fallback."""

    h = harness()
    body = b'{"items": [{"id": "a", "price": 12.5}, {"id": "b", "price": 9}]}'
    sent = CapturedRequest(id="r7", method="GET", url=f"{BASE}/api/list", status=200, response_body=body)
    steps = (click("Search"),)
    command = read_capability(binding=None, params=(), output=OutputSchema(source_paths=("$.items[*]",)),
                              layouts=(LayoutBinding(layout=LAYOUT, binding=PageBinding(steps=steps)),),
                              expected=shows("Results"))
    target = page(element("button", "Search"))

    def act(t: FakePage, step: HumanStep, handle: str | None) -> ActReport:
        replace_snapshot(t, element("heading", "Results"), text="12.50 EUR")
        return ActReport(performed=True, requests=(sent,))

    target.on_act = act
    result = await h.executor.run(command, {}, h.context(page=target))
    assert result.verdict is Verdict.PASSED, result.detail
    assert [(row["id"].value, row["price"].value) for row in result.rows] == [("a", 12.5), ("b", 9)]
    record = await h.store.get_evidence(result.rows[0]["price"].evidence)
    assert record is not None and record.source is not None and record.source.request_id == "r7"


# -- components and page tools ---------------------------------------------------------------------



async def test_a_component_is_set_through_its_driver_and_read_back() -> None:
    """EXE-21/29: L2 sets the component; the driver's read-back is the effect."""

    h = harness()
    picker = element("group", "Dates")
    binding = ComponentBinding(element=picker, kind=ComponentKind.DATE_RANGE, op=ComponentOp.SET)
    capability = read_capability(binding=None, layouts=(LayoutBinding(layout=LAYOUT, binding=binding),),
                                 params=(make_param("check_in"), make_param("check_out")),
                                 expected=Expectation(element=element("status", "Dates set")))
    target = page(picker, url=f"{BASE}/rooms")
    seen: list[Any] = []

    async def component(found: Any, op: Any, args: Any) -> ActReport:
        seen.append((op, dict(args)))
        replace_snapshot(target, picker, element("status", "Dates set"))
        return ActReport(performed=True, detail="set")

    target.component = component  # type: ignore[method-assign]
    args = {"check_in": arg("2027-03-01"), "check_out": arg("2027-03-04")}
    result = await h.executor.run(capability, args, h.context(page=target))
    assert result.verdict is Verdict.PASSED, result.detail
    assert seen == [(ComponentOp.SET, {"check_in": "2027-03-01", "check_out": "2027-03-04",
                                       "start": "2027-03-01", "end": "2027-03-04"})]


def tool_capability(**fields: Any) -> Any:
    return read_capability(params=(make_param("day").evolve(maps_to=(McpArg(name="day"),)),),
                           binding=WebMcpBinding(origin=BASE, tool="list_slots"), source=Source.WEBMCP,
                           trust=Trust.PUBLISHED, **fields)


def tool_page(tool: WebMcpTool, answer: Any) -> FakePage:
    target = page(url=f"{BASE}/book")
    target.tools = [tool]

    async def call_webmcp(name: str, args: Any, *, timeout_s: float) -> Any:
        return answer(args)

    target.call_webmcp = call_webmcp  # type: ignore[method-assign]
    return target


SLOTS = WebMcpTool(name="list_slots", description="Free slots", origin=BASE, annotations={"readOnlyHint": True},
                   input_schema={"type": "object", "properties": {"day": {"type": "string"}}})


async def test_a_page_tool_answer_becomes_typed_rows() -> None:
    h = harness()
    target = tool_page(SLOTS, lambda args: {"slots": [{"id": "s1", "time": "19:00", "day": args["day"]}]})
    result = await h.executor.run(tool_capability(), {"day": arg("2027-03-01")}, h.context(page=target))
    assert result.verdict is Verdict.PASSED, result.detail
    assert result.rows[0]["time"].value == "19:00"


@pytest.mark.parametrize(("changes", "reason"), [
    ({"third_party": True}, "no longer offers"),
    ({"annotations": {"destructiveHint": True}}, "says it changes things"),
])
async def test_a_foreign_or_changed_page_tool_is_not_called(changes: dict[str, Any], reason: str) -> None:
    from dataclasses import replace

    h = harness()
    called: list[Any] = []
    target = tool_page(replace(SLOTS, **changes), lambda args: called.append(args))
    result = await h.executor.run(tool_capability(), {"day": arg("2027-03-01")}, h.context(page=target))
    assert result.verdict is Verdict.FAILED and reason in result.detail and called == []


async def test_an_element_digest_that_reads_like_a_card_number_is_still_recorded() -> None:
    """A 64-bit digest written as digits passes the card check by chance; it loses nothing."""

    odd = element("status", "Dates chosen")
    h = harness()
    target = page(element("button", "Show dates"))
    target.on_act = reveal(odd)
    result = await h.executor.run_step(click("Show dates"), Expectation(element=odd), {}, h.context(page=target))
    assert result.verdict is Verdict.PASSED, result.detail
    record = await h.store.get_evidence(result.evidence[0].id)
    assert record is not None and not record.redacted and record.check.post is result.verdict
    assert record.check.expected is not None


async def test_evidence_the_store_refuses_is_kept_without_its_payload() -> None:
    """The store refuses secrets; a record is kept without the payload rather than lost."""

    card = element("status", "Saved card 4111 1111 1111 1111")
    h = harness()
    target = page(element("button", "Show card"))
    target.on_act = reveal(card)
    result = await h.executor.run_step(click("Show card"), Expectation(element=card), {}, h.context(page=target))
    assert result.verdict is Verdict.PASSED, result.detail
    record = await h.store.get_evidence(result.evidence[0].id)
    assert record is not None and record.redacted and record.check.post is result.verdict
    assert record.check.expected is None and record.observed.element is None


async def test_a_step_on_a_lost_browser_is_a_loss() -> None:
    h = harness()
    target = page(element("button", "Search"))

    class PageGone(Exception):
        pass

    async def gone(*args: Any, **kwargs: Any) -> Any:
        raise PageGone("closed")

    target.settle = gone  # type: ignore[method-assign]
    result = await h.executor.run_step(click("Search"), shows("Results"), {}, h.context(page=target))
    assert result.verdict is Verdict.FAILED and result.failure is FailureClass.LOSS
