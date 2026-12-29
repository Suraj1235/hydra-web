"""Valid schema records with sensible defaults, for tests."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..schema import (ActionSummary, Capability, Condition, ConditionKind, DescriptorState, ElementDescriptor,
                      Evidence, Expectation, FreshnessClass, GuidedStep, HttpBinding, IdentityMode, Kind, Method,
                      Observation, OperationKey, OperationVerb, OutputSchema, Param, PauseKind, PausePoint,
                      Provenance, Rung, ShapePredicate, SideEffect, Source, SourcePolicy, SourceRef, TimedValue,
                      Trust, ValidationRecord)
from .state import START


def make_element(role: str = "button", name: str | None = "Search", **fields: Any) -> ElementDescriptor:
    return ElementDescriptor(role=role, name=name, **fields)


def make_key(verb: OperationVerb = OperationVerb.SEARCH, entity: str = "Flight",
             site: str = "flights.example", side_effect: SideEffect = SideEffect.READ,
             distinguishing_input: str | None = None) -> OperationKey:
    return OperationKey(site=site, side_effect=side_effect, verb=verb, entity=entity,
                        distinguishing_input=distinguishing_input)


def make_param(name: str, type_: str = "string", *, required: bool = True,
               policy: SourcePolicy = SourcePolicy.GOAL, **schema: Any) -> Param:
    return Param(name=name, ty={"type": type_, **schema}, required=required, source_policy=policy)


def make_capability(*, key: OperationKey | None = None, state: DescriptorState = DescriptorState.ADMITTED,
                    params: tuple[Param, ...] | None = None, **fields: Any) -> Capability:
    """An L3 read by default, validated; any field can be overridden."""

    key = key or make_key()
    write = key.side_effect.is_write
    pause_kind = PauseKind.for_side_effect(key.side_effect)
    if params is None:
        params = (make_param("origin"), make_param("destination"))
    query = "&".join(f"{p.name}={{{p.name}}}" for p in params)
    defaults: dict[str, Any] = {
        "description": f"{key.verb.value} {key.entity} on {key.site}",
        "kind": Kind.ACT if write else Kind.READ,
        "rung": Rung.L3,
        "source": Source.OBSERVED_REQUEST,
        "params": params,
        "output": OutputSchema(schema_={"type": "array"}),
        "binding": HttpBinding(method=Method.POST if write else Method.GET,
                               url=f"https://{key.site}/api/{key.entity.lower()}" + (f"?{query}" if query else "")),
        "steps": (GuidedStep(say=f"{key.verb.value} the {key.entity}", observe=True),),
        "expected": Expectation(response=ShapePredicate(status=(200,))),
        "post": (Condition(kind=ConditionKind.EXPECT,
                           expect=Expectation(response=ShapePredicate(status=(200,)))),),
        "pause": PausePoint(kind=pause_kind) if pause_kind else None,
        "identity": IdentityMode.AGENT,
        "trust": Trust.LEARNED,
        "validation": ValidationRecord(state=state),
        "provenance": Provenance(discovered_by=Source.OBSERVED_REQUEST),
    }
    defaults.update(fields)
    return Capability.build(op_key=key, **defaults)


def make_timed(name: str = "price", value: Any = 189, cls: FreshnessClass = FreshnessClass.PRICE,
               read_at: datetime = START, evidence: str = "ev_0001") -> TimedValue:
    return TimedValue(name=name, value=value, class_=cls, read_at=read_at, evidence=evidence)


def make_evidence(evidence_id: str = "ev_0001", node: str = "node_0001", *, at: datetime = START,
                  value: Any = None, url: str | None = None, **fields: Any) -> Evidence:
    defaults: dict[str, Any] = {
        "id": evidence_id, "node": node, "step": 0, "at": at, "read_at": at, "rung": Rung.L3,
        "action": ActionSummary(verb="call"),
        "observed": Observation(kind="value", value=value),
        "source": SourceRef(url=url),
    }
    defaults.update(fields)
    return Evidence(**defaults)
