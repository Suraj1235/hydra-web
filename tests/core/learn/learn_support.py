"""Builders for learn tests: evidence, captured requests, traces and a small harness."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any

from hydra_aci.core.ports import CapturedRequest, RunTrace
from hydra_aci.core.schema import (ActionSummary, ArgSource, CheckOutcome, ElementDescriptor, Evidence, Expectation,
                                   GoalValue, NodeStatus, Observation, Rung, SourcePolicy, SourceRef, TaskNode,
                                   TaskRecord, TaskState, Verdict)
from hydra_aci.core.testing import FakeClock, MemoryStore, SequentialIds
from hydra_aci.core.testing.state import START

SITE = "flights.example"
BASE = f"https://{SITE}"


def element(role: str, name: str | None, **fields: Any) -> ElementDescriptor:
    return ElementDescriptor(role=role, name=name, **fields)


FROM = element("textbox", "From", region="main:Find a flight", attrs={"name": "origin"})
TO = element("textbox", "To", region="main:Find a flight", attrs={"name": "destination"})
DATE = element("textbox", "Departure date", region="main:Find a flight", attrs={"id": "depart"})
SEARCH = element("button", "Search flights", region="main:Find a flight", attrs={"type": "submit"})


def step(index: int, verb: str, target: ElementDescriptor | None, *, url: str = f"{BASE}/", node: str = "node_1",
         name: str | None = None, value: Any = None, source: SourcePolicy = SourcePolicy.GOAL,
         verdict: Verdict = Verdict.PASSED, expected: Expectation | None = None,
         capability: str | None = None, handle: str | None = None, task: str = "t") -> Evidence:
    args = () if name is None else (ArgSource(name=name, source=source, value=value, handle=handle),)
    return Evidence(id=f"ev_{task}_{node}_{index}_{verb}", node=node, step=index, at=START + timedelta(seconds=index),
                    rung=Rung.L1, capability=capability, action=ActionSummary(verb=verb, args=args),
                    observed=Observation(kind="element" if target else "page", element=target),
                    source=SourceRef(url=url), check=CheckOutcome(post=verdict, expected=expected))


def captured(seq: int, url: str, *, method: str = "GET", status: int = 200, data: Any = None,
             tag: str | None = None, resource_type: str = "fetch", body: Any = None,
             held: bool = False) -> CapturedRequest:
    return CapturedRequest(
        id=f"r{seq}", method=method, url=url, status=status, held=held, initiator_step=tag,
        resource_type=resource_type,
        request_headers={"content-type": "application/json"} if body is not None else {},
        request_body=None if body is None else json.dumps(body).encode(),
        response_headers={"content-type": "application/json"},
        response_body=None if data is None else json.dumps(data).encode())


AIRPORTS = {"Zurich": [{"code": "ZRH", "city": "Zurich", "name": "Zurich Airport"}],
            "London": [{"code": "LHR", "city": "London", "name": "London Heathrow"},
                       {"code": "LGW", "city": "London", "name": "London Gatwick"}]}
FLIGHTS = {"from": "ZRH", "to": "LHR", "date": "2027-01-12", "results": [
    {"flight": "LX316", "depart": "07:00", "arrive": "07:50", "price_cents": 13000},
    {"flight": "BA713", "depart": "12:40", "arrive": "13:25", "price_cents": 15500}]}
RESULT_TEXT = """main "Find a flight"
  # Find a flight
  LX316 07:00 – 07:50 Nonstop CHF 130.00
  BA713 12:40 – 13:25 Nonstop CHF 155.00"""


def flight_requests() -> tuple[CapturedRequest, ...]:
    return (
        captured(1, f"{BASE}/api/airports?q=Zurich", data=AIRPORTS["Zurich"], tag="type:2"),
        captured(2, f"{BASE}/api/airports?q=London", data=AIRPORTS["London"], tag="type:4"),
        captured(3, f"{BASE}/api/search?from=ZRH&to=LHR&date=2027-01-12&adults=1", data=FLIGHTS, tag="click:8"),
    )


def flight_evidence(task: str = "t") -> tuple[Evidence, ...]:
    """The act lane's verified search, as the executor records it."""

    zurich = element("option", "Zurich - Zurich Airport (ZRH)")
    london = element("option", "London - London Heathrow (LHR)")
    day = element("button", "12 January 2027")
    results = f"{BASE}/?from=ZRH&to=LHR&date=2027-01-12&adults=1"
    return (
        step(0, "open", element("document", None, target=f"{BASE}/"), task=task),
        step(1, "type", FROM, name="origin", value="Zurich", task=task),
        step(2, "click", zurich, task=task),
        step(3, "type", TO, name="destination", value="London", task=task),
        step(4, "click", london, task=task),
        step(5, "click", DATE, task=task),
        step(6, "click", day, task=task),
        step(7, "click", SEARCH, url=results, task=task),
    )


def flight_inputs() -> dict[str, Any]:
    return {"origin": "Zurich", "destination": "London", "date": "2027-01-12"}


def trace(evidence: Sequence[Evidence], requests: Sequence[CapturedRequest] = (), *,
          inputs: Mapping[str, Any] | None = None, status: NodeStatus = NodeStatus.DONE,
          goal: str = "find flights from Zurich to London on 12 January 2027", task: str = "task_1") -> RunTrace:
    record = TaskRecord(id=task, goal=goal, state=TaskState.DONE, created_at=START, updated_at=START)
    typed = {k: GoalValue(value=v, source=SourcePolicy.GOAL) for k, v in (inputs or {}).items()}
    node = TaskNode(id="node_1", goal=goal, status=status, inputs=typed)
    return RunTrace(task=record, nodes=(node,), evidence=tuple(evidence), requests=tuple(requests))


def parts() -> tuple[FakeClock, MemoryStore, SequentialIds]:
    return FakeClock(), MemoryStore(), SequentialIds()
