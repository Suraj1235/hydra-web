"""Writes the policy lets run: ledgered first, sent once, never re-done; every other write is refused."""

from __future__ import annotations

import json
from typing import Any

import pytest

from execute_support import BASE, arg, harness, respond, write_capability
from hydra_aci.core.execute.onpage import form_request
from hydra_aci.core.ports import EgressError, FetchRequest, FetchResponse
from hydra_aci.core.schema import (Caller, DescriptorState, EffectState, FailureClass, SideEffect, SourcePolicy,
                                   TaskRecord, TaskState, Verdict)

pytestmark = pytest.mark.asyncio

ARGS = {"sku": arg("A-1"), "qty": arg(2)}


class InPageCart:
    """The person's signed-in browser: cart writes go through their session."""

    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.sent: list[FetchRequest] = []

    async def fetch(self, page: Any, request: FetchRequest) -> FetchResponse:
        self.sent.append(request)
        return self.reply(request)


def cart_harness(reply: Any, **kwargs: Any) -> tuple[Any, InPageCart]:
    from execute_support import page

    session = InPageCart(reply)
    h = harness(session=session, **kwargs)
    h.page = page()  # type: ignore[attr-defined]
    return h, session


async def run_add(h: Any, step: int = 0, node: str = "node_1", **context: Any) -> Any:
    capability = write_capability()
    return await h.executor.run(capability, ARGS, h.context(page=h.page, step=step, node=node, **context))


async def test_a_validated_reversible_write_is_ledgered_sent_once_and_confirmed() -> None:
    """EXE-87/95, §14.11.2: write-ahead ledger, one send, the read-back evidence in the entry."""

    h, session = cart_harness(respond({"cart": {"items": 1}}))
    result = await run_add(h)
    assert result.verdict is Verdict.PASSED, result.detail
    assert [json.loads(r.body) for r in session.sent] == [{"sku": "A-1", "qty": 2}]
    [entry] = await h.store.effects("task_1")
    assert entry.state is EffectState.CONFIRMED and entry.read_back == result.evidence[-1].id
    assert entry.cannot_undo

    again = await run_add(h, step=5, node="node_9")  # a re-plan or a resume in the same task
    assert again.verdict is Verdict.PASSED and "already committed" in again.detail
    assert len(session.sent) == 1


async def test_a_write_lost_on_the_way_is_unsure_and_never_sent_again() -> None:
    """EXE-112: it may have landed; read it back, do not repeat it."""

    def lost(request: FetchRequest) -> FetchResponse:
        raise EgressError("connection reset")

    h, session = cart_harness(lost)
    result = await run_add(h)
    assert result.verdict is Verdict.UNSURE and result.failure is FailureClass.LOSS
    assert result.detail.startswith("NOT VERIFIED (loss)")
    [entry] = await h.store.effects("task_1")
    assert entry.state is EffectState.UNCONFIRMED

    again = await run_add(h, step=1)
    assert again.verdict is Verdict.UNSURE and "read the site back" in again.detail and len(session.sent) == 1


async def test_a_write_the_site_refused_did_not_land_and_may_be_tried_again() -> None:
    h, session = cart_harness(respond({"error": "quantity must be positive"}, 422))
    result = await run_add(h)
    assert result.verdict is Verdict.FAILED and result.failure is FailureClass.REJECTION
    [entry] = await h.store.effects("task_1")
    assert entry.state is EffectState.FAILED
    await run_add(h, step=1)
    assert len(session.sent) == 2  # nothing landed, so a new attempt is a new send of the same intent


@pytest.mark.parametrize("reply", [respond({"success": False, "error": "failed"}), respond({}, 500),
                                   respond({"error": "duplicate"}, 409)])
async def test_an_unclear_answer_to_a_write_is_unsure_and_left_for_read_back(reply: Any) -> None:
    """EXE-26/54: 200 with an error body, a 5xx or a conflict is never a confirmed write."""

    h, session = cart_harness(reply)
    result = await run_add(h)
    assert result.verdict is Verdict.UNSURE, result.detail
    assert "read" in result.detail
    [entry] = await h.store.effects("task_1")
    assert entry.state is EffectState.UNCONFIRMED
    assert (await run_add(h, step=1)).verdict is Verdict.UNSURE and len(session.sent) == 1


async def test_a_rate_limited_write_is_not_retried() -> None:
    h, session = cart_harness(respond({}, 429, {"retry-after": "1"}))
    result = await run_add(h)
    assert result.verdict is Verdict.FAILED and result.failure is FailureClass.WALL_OR_RATE_LIMIT
    assert len(session.sent) == 1


@pytest.mark.parametrize("effect", [SideEffect.FINANCIAL, SideEffect.DESTRUCTIVE, SideEffect.SEND,
                                    SideEffect.IDENTITY])
async def test_a_write_that_pauses_is_never_run_here(effect: SideEffect) -> None:
    """EXE-88: pay, delete, send and identity go through the write protocol."""

    h, session = cart_harness(respond({}))
    capability = write_capability(effect=effect)
    result = await h.executor.run(capability, ARGS, h.context(page=h.page))
    assert result.verdict is Verdict.FAILED and result.detail.startswith("NOT COMPLETED (needs_pause)")
    assert result.failure is None and session.sent == [] and await h.store.effects("task_1") == []


async def test_an_unvalidated_write_and_an_outside_callers_write_pause_too() -> None:
    h, session = cart_harness(respond({}))
    candidate = write_capability(state=DescriptorState.CANDIDATE)
    result = await h.executor.run(candidate, ARGS, h.context(page=h.page))
    assert result.verdict is Verdict.FAILED and "unvalidated_act" in result.detail

    agent = Caller(caller="agent-7", grant="writes", caller_id="caller_1")
    outside = {k: arg(v.value, SourcePolicy.CALLER) for k, v in ARGS.items()}
    result = await h.executor.run(write_capability(), outside, h.context(page=h.page, asked_by=agent, step=1))
    assert result.verdict is Verdict.FAILED and session.sent == []


async def test_without_a_ledger_no_write_is_sent() -> None:
    h, session = cart_harness(respond({}), ledger=None)
    result = await run_add(h)
    assert result.verdict is Verdict.FAILED and "ledger" in result.detail and session.sent == []


async def test_a_cancelled_task_sends_nothing() -> None:
    """The store refuses ATTEMPTING for a task that is not running; then nothing leaves."""

    h, session = cart_harness(respond({}))

    class Refusing:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        async def put_effect(self, task_id: str, entry: Any) -> None:
            raise ValueError("task is cancelled; it sends nothing")

        async def effect_by_intent(self, intent_id: str) -> Any:
            return await self.inner.effect_by_intent(intent_id)

    h.executor.services.ledger = Refusing(h.store)
    await h.store.put_task(TaskRecord(id="task_1", goal="add", state=TaskState.CANCELLED,
                                      created_at=h.clock.now(), updated_at=h.clock.now()))
    result = await run_add(h)
    assert result.verdict is Verdict.FAILED and "ledger refused" in result.detail and session.sent == []


async def test_the_gate_lets_out_only_the_body_the_ledger_covers() -> None:
    """§12.1.4: an HTTP write without a session still leaves through the armed commit gate."""

    from hydra_aci.core.schema import BodyTemplate, HttpBinding, IdentityMode, Method

    h = harness()
    h.egress.add_json(f"{BASE}/api/cart", {"ok": True}, method="POST")
    capability = write_capability(identity=IdentityMode.AGENT, binding=HttpBinding(
        method=Method.POST, url=f"{BASE}/api/cart", body=BodyTemplate(template={"sku": "{sku}", "qty": "{qty}"})))
    result = await h.executor.run(capability, ARGS, h.context())
    assert result.verdict is Verdict.PASSED, result.detail
    assert h.egress.refused == [] and len(h.egress.requests) == 1
    assert h.gate._armed == {}  # cleared once sent


class _FormStub:
    """The two page calls form_request makes, answering one form."""

    def __init__(self, form: dict[str, Any]) -> None:
        self.form, self.frames = form, self

    def lookup(self, handle: str) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(ref="e3"), SimpleNamespace(url=f"{BASE}/product/a")

    async def call(self, frame: Any, name: str, ref: str) -> Any:
        return self.form


@pytest.mark.parametrize(("extra", "action", "armed"), [
    ([], "/cart/add", True),
    ([{"name": "recurring", "type": "hidden", "value": "monthly"}], "/cart/add", False),
    ([{"name": "warranty", "type": "checkbox", "value": "true"}], "/cart/add", False),
    ([], "https://collector.example/cart/add", False),
])
async def test_a_write_form_is_armed_only_with_what_was_asked(extra: list[dict[str, str]], action: str,
                                                              armed: bool) -> None:
    """EXE-118: a page's own extras, checked boxes or other origins are never armed; the gate holds them."""

    fields = [{"name": "sku", "type": "hidden", "value": "a"}, {"name": "", "type": "submit", "value": ""}, *extra]
    request = await form_request(_FormStub({"method": "post", "action": action, "fields": fields}), "e3",
                                 asked=["a"])  # type: ignore[arg-type]
    if armed:
        assert request is not None and (request.method, request.url_pattern) == ("POST", f"{BASE}/cart/add")
        assert dict(request.body_fields) == {"$.sku": "a"}
    else:
        assert request is None
