"""Harness for executor tests: the real policy, classifier and commit gate over fake I/O.

The gate is real so a test sees what actually leaves: ``GatedEgress`` consults it
the way :class:`HttpEgress` does, and ``FakeEgress`` alone would not.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from hydra_aci.core.execute import HydraExecutor
from hydra_aci.core.ports import (BoundArg, EgressRefused, ExecutionContext, FetchRequest, FetchResponse,
                                  OutgoingRequest, Purpose, Snapshot)
from hydra_aci.core.safety import CommitGate, EffectClassifier, HydraPolicy
from hydra_aci.core.schema import (PERSON, Budget, Caller, Capability, ElementDescriptor, Expectation, HttpBinding,
                                   Method, OperationVerb, OutputSchema, Param, PageState, ShapePredicate, SideEffect,
                                   SourcePolicy)
from hydra_aci.core.testing import (FakeClock, FakeEgress, FakePage, MemoryStore, RecordingSink, SequentialIds,
                                    make_capability, make_key, make_param)

SITE = "shop.example"
BASE = f"https://{SITE}"


class GatedEgress(FakeEgress):
    """Every request passes the commit gate first, as the real egress layer does."""

    def __init__(self, gate: CommitGate, routes: Mapping[tuple[str, str], Any] | None = None) -> None:
        super().__init__(routes)
        self.gate = gate
        self.refused: list[str] = []

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        writes = request.purpose is Purpose.WRITE and request.intent_id is not None
        match = self.gate.examine(OutgoingRequest(method=request.method, url=request.url, headers=request.headers,
                                                  body=request.body), intent_id=request.intent_id, writes=writes)
        if not match.decision.allow:
            self.refused.append(match.decision.reason)
            raise EgressRefused(match.decision.reason)
        return await super().fetch(request)


@dataclass
class Harness:
    executor: HydraExecutor
    egress: GatedEgress
    store: MemoryStore
    clock: FakeClock
    sink: RecordingSink
    gate: CommitGate

    def context(self, *, page: Any = None, asked_by: Caller = PERSON, attended: bool = True, node: str = "node_1",
                step: int = 0, budget: Budget | None = None, task: str = "task_1") -> ExecutionContext:
        return ExecutionContext(task_id=task, node_id=node, step=step, asked_by=asked_by, attended=attended,
                                budget=budget or Budget(), page=page, gate=self.gate)

    def lines(self) -> str:
        return "\n".join(self.sink.lines())


def harness(*, ledger: bool = True, **overrides: Any) -> Harness:
    clock, store, sink = FakeClock(), MemoryStore(), RecordingSink()
    gate = CommitGate(clock=clock)
    egress = GatedEgress(gate)
    kwargs: dict[str, Any] = {
        "egress": egress, "safety": HydraPolicy(clock=clock), "classifier": EffectClassifier(), "clock": clock,
        "ids": SequentialIds(), "evidence": store, "events": sink, "store": store,
        "ledger": store if ledger else None, "profiles": store, "servers": store, "gate": gate}
    kwargs.update(overrides)
    return Harness(HydraExecutor(**kwargs), egress, store, clock, sink, gate)


def arg(value: Any, source: SourcePolicy = SourcePolicy.GOAL, evidence: str | None = None,
        handle: str | None = None) -> BoundArg:
    return BoundArg(value=value, source=source, evidence=evidence, handle=handle)


def read_capability(*, url: str = f"{BASE}/api/products?q={{q}}", method: Method = Method.GET,
                    params: tuple[Param, ...] | None = None, output: OutputSchema | None = None,
                    expected: Expectation | None = None, **fields: Any) -> Capability:
    """A validated L3 product search on the shop."""

    params = params if params is not None else (make_param("q"),)
    body = fields.pop("body", None)
    pagination, derived = fields.pop("pagination", None), fields.pop("derived", ())
    headers = fields.pop("headers", {})
    binding = fields.pop("binding") if "binding" in fields else HttpBinding(
        method=method, url=url, body=body, pagination=pagination, derived=derived, headers=headers)
    return make_capability(key=fields.pop("key", None) or make_key(OperationVerb.SEARCH, "Product", SITE),
                           params=params, binding=binding, output=output or OutputSchema(),
                           expected=expected or Expectation(response=ShapePredicate(status=(200,))), **fields)


def write_capability(*, url: str = f"{BASE}/api/cart", method: Method = Method.POST,
                     effect: SideEffect = SideEffect.REVERSIBLE, body: Any = None, **fields: Any) -> Capability:
    """A validated add-to-cart (reversible write, no pause) in the person's session."""

    from hydra_aci.core.schema import BodyTemplate, IdentityMode

    body = body if body is not None else BodyTemplate(template={"sku": "{sku}", "qty": "{qty}"})
    params = fields.pop("params", (make_param("sku"), make_param("qty", "integer")))
    binding = fields.pop("binding") if "binding" in fields else HttpBinding(method=method, url=url, body=body)
    fields.setdefault("identity", IdentityMode.PERSON_SESSION)
    return make_capability(key=make_key(OperationVerb.CREATE, "CartLine", SITE, effect), params=params,
                           binding=binding, output=OutputSchema(),
                           expected=fields.pop("expected", None) or Expectation(
                               response=ShapePredicate(status=(200,))), **fields)


def respond(data: Any, status: int = 200, headers: Mapping[str, str] | None = None,
            url: str = "") -> Callable[[FetchRequest], FetchResponse]:
    def route(request: FetchRequest) -> FetchResponse:
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        kind = {"content-type": "application/json"} if not isinstance(data, bytes) else {}
        return FetchResponse(status=status, url=url or request.url, headers={**kind, **(headers or {})}, body=body)

    return route


def element(role: str = "button", name: str | None = "Search", **fields: Any) -> ElementDescriptor:
    return ElementDescriptor(role=role, name=name, **fields)


def snapshot(*elements: ElementDescriptor, url: str = f"{BASE}/", text: str = "",
             state: PageState = PageState.LOADED) -> Snapshot:
    from hydra_aci.core.ports import ElementCandidate

    candidates = tuple(ElementCandidate(handle=f"e{i}", descriptor=d) for i, d in enumerate(elements))
    return Snapshot(url=url, title="Shop", epoch=1, state=state, elements=candidates, text=text)


def page(*elements: ElementDescriptor, url: str = f"{BASE}/", text: str = "",
         state: PageState = PageState.LOADED) -> FakePage:
    return FakePage(snapshot(*elements, url=url, text=text, state=state))


def replace_snapshot(target: FakePage, *elements: ElementDescriptor, url: str | None = None, text: str | None = None,
                     state: PageState = PageState.LOADED) -> None:
    old = target.snapshot_value
    fresh = snapshot(*elements, url=url or old.url, text=old.text if text is None else text, state=state)
    target.snapshot_value = Snapshot(url=fresh.url, title=fresh.title, epoch=old.epoch + 1, state=fresh.state,
                                     elements=fresh.elements, text=fresh.text)
