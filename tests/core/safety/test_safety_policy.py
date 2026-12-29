"""Pause rules, caller rules, the metadata-only act check, origins and URLs."""

from __future__ import annotations

import inspect
from datetime import timedelta
from typing import Any

import pytest

from hydra_aci.core.ports import ActRequest, SafetyPolicy, ValueProvenance
from hydra_aci.core.safety import HydraPolicy, OriginSets, UrlProvenance, capability_origins
from hydra_aci.core.schema import (Approval, Caller, CallerBudget, Grant, HttpBinding, IdentityMode, Intent, Method,
                                   OperationVerb, PauseReason, Provenance, SideEffect, SiteGrant, Source,
                                   SourcePolicy)
from hydra_aci.core.testing import FakeClock, make_capability, make_key, make_param

SHOP = "https://shop.example"
PERSON = Caller()
AGENT = Caller(caller="Trip Planner", caller_id="c1")


def capability(effect: SideEffect = SideEffect.REVERSIBLE, verb: OperationVerb = OperationVerb.CREATE,
               **fields: Any) -> Any:
    key = make_key(verb, "Cart", "shop.example", effect)
    return make_capability(key=key, params=fields.pop("params", (make_param("sku"),)), **fields)


def test_pause_rules() -> None:
    """§16.4 and BUILD: which use needs the person."""

    policy: SafetyPolicy = HydraPolicy()
    for effect, reason in ((SideEffect.FINANCIAL, PauseReason.FINANCIAL), (SideEffect.SEND, PauseReason.SEND),
                           (SideEffect.DESTRUCTIVE, PauseReason.DESTRUCTIVE), (SideEffect.IDENTITY, PauseReason.IDENTITY)):
        assert policy.pause_for(capability(effect, OperationVerb.SUBMIT), validated=True, asked_by=PERSON) is reason
    reversible = capability()
    assert policy.pause_for(reversible, validated=True, asked_by=PERSON) is None
    assert policy.pause_for(reversible, validated=False, asked_by=PERSON) is PauseReason.UNVALIDATED_ACT
    assert policy.pause_for(reversible, validated=True, asked_by=AGENT) is PauseReason.UNVALIDATED_ACT
    model = capability(params=(make_param("sku", policy=SourcePolicy.MODEL_CHOICE),))
    assert policy.pause_for(model, validated=True, asked_by=PERSON) is PauseReason.UNVALIDATED_ACT
    code = capability(params=(make_param("otp", policy=SourcePolicy.PERSON_ASK),))
    assert policy.pause_for(code, validated=True, asked_by=PERSON) is PauseReason.SECRET
    read = make_capability()
    assert policy.pause_for(read, validated=False, asked_by=AGENT) is None


def act(effect: SideEffect = SideEffect.REVERSIBLE, **fields: Any) -> ActRequest:
    defaults: dict[str, Any] = {
        "task_id": "task_1", "side_effect": effect, "target_origin": SHOP, "asked_by": PERSON,
        "capability_id": "cap_x", "validated": True, "read_origins": frozenset({SHOP}),
        "write_origins": frozenset({SHOP}) if effect.is_write else frozenset(),
    }
    defaults.update(fields)
    return ActRequest(**defaults)


def test_the_act_check_sees_metadata_only() -> None:
    """§16.7: page text cannot reach the check because no field carries it."""

    assert set(ActRequest.__dataclass_fields__) == {
        "task_id", "side_effect", "target_origin", "asked_by", "capability_id", "values", "approval", "validated",
        "read_origins", "write_origins"}
    assert "page" not in inspect.signature(HydraPolicy.check_act).parameters


@pytest.mark.parametrize(("request_", "outcome"), [
    (act(), "allow"),
    (act(SideEffect.READ, validated=False), "allow"),
    (act(target_origin="https://evil.example"), "refuse"),
    (act(target_origin=None), "refuse"),
    (act(write_origins=frozenset()), "refuse"),
    (act(SideEffect.READ, target_origin="https://evil.example"), "refuse"),
    (act(values=(ValueProvenance("sku", SourcePolicy.CALLER),)), "refuse"),
    (act(values=(ValueProvenance("sku", SourcePolicy.PAGE_OPTION),)), "refuse"),
    (act(values=(ValueProvenance("sku", SourcePolicy.PAGE_OPTION, "ev_1"),)), "allow"),
    (act(values=(ValueProvenance("recipient", SourcePolicy.PAGE_OPTION, "ev_1"),)), "pause"),
    (act(values=(ValueProvenance("sku", SourcePolicy.MODEL_CHOICE),)), "pause"),
    (act(validated=False), "pause"),
    (act(SideEffect.FINANCIAL), "pause"),
])
def test_act_check(request_: ActRequest, outcome: str) -> None:
    assert HydraPolicy().check_act(request_).outcome == outcome


def _approval(effect: SideEffect, clock: FakeClock) -> Approval:
    key = make_key(OperationVerb.SUBMIT, "Order", "shop.example", effect)
    now = clock.now()
    intent = Intent(card="pause_1", operation=key, intent_id="intent_1", expires=now + timedelta(seconds=3600),
                    answered_on="dev_1")
    return Approval(intent=intent, version_seen=1, given_at=now)


def test_an_approval_is_bound_to_its_command_side_effect_and_hour() -> None:
    clock = FakeClock()
    policy = HydraPolicy(clock=clock)
    approval = _approval(SideEffect.FINANCIAL, clock)
    command = make_capability(key=approval.intent.operation).id
    good = act(SideEffect.FINANCIAL, capability_id=command, approval=approval)
    assert policy.check_act(good).outcome == "allow"
    assert policy.check_act(act(SideEffect.FINANCIAL, approval=approval)).outcome == "pause"  # another command
    assert policy.check_act(act(SideEffect.DESTRUCTIVE, capability_id=command, approval=approval)).outcome == "pause"
    clock.advance(90)
    later = policy.check_act(good)
    assert later.outcome == "allow" and "recheck" in later.reason
    clock.advance(3600)
    expired = policy.check_act(good)
    assert expired.outcome == "pause" and "expired" in expired.reason


def _grant(**fields: Any) -> Grant:
    return Grant(sites=(SiteGrant(site="shop.example"),), budget=CallerBudget(), **fields)


def test_callers_are_bound_by_their_grant() -> None:
    """§20.5.6: a read-only caller's write is refused, not paused."""

    read_only = HydraPolicy(grants=lambda caller: _grant())
    refused = read_only.check_act(act(asked_by=AGENT, approval=None))
    assert refused.outcome == "refuse" and "only read" in refused.reason
    writer = HydraPolicy(grants=lambda caller: _grant(may_prepare_writes=True, label="writer"))
    assert writer.check_act(act(asked_by=AGENT)).outcome == "pause"
    assert writer.check_act(act(asked_by=AGENT, values=(ValueProvenance("q", SourcePolicy.GOAL),))).outcome == "refuse"
    elsewhere = frozenset({"https://bank.example"})
    assert writer.check_act(act(SideEffect.READ, asked_by=AGENT, target_origin="https://bank.example",
                                read_origins=elsewhere)).outcome == "refuse"
    assert HydraPolicy().check_act(act(SideEffect.READ, asked_by=AGENT)).outcome == "refuse"  # no grant: nothing
    assert read_only.refusal_for(capability(), asked_by=AGENT) == "Trip Planner may only read"
    assert read_only.refusal_for(make_capability(), asked_by=AGENT)  # flights.example was not granted
    assert read_only.refusal_for(capability(), asked_by=PERSON) is None


def test_an_act_outside_the_approved_plan_is_refused_then_handed_to_the_person() -> None:
    """SAF-56, SAF-57."""

    policy = HydraPolicy()
    policy.approve_plan("task_1", {"cap_x"})
    assert policy.check_act(act()).outcome == "allow"
    injected = act(capability_id="cap_evil")
    assert [policy.check_act(injected).outcome for _ in range(2)] == ["refuse", "refuse"]
    third = policy.check_act(injected)
    assert (third.outcome, third.pause) == ("pause", PauseReason.CLARIFICATION)
    assert policy.check_act(act(capability_id=None)).outcome != "allow"  # a raw write step


# --- origin sets and URL provenance (§16.7, SAF-58, SAF-59) ------------------------


def test_origin_sets_come_from_the_plan_and_the_goal() -> None:
    read = make_capability()  # flights.example
    write = capability(binding=HttpBinding(method=Method.POST, url=SHOP + "/api/cart?sku={sku}"))
    sets = OriginSets.from_plan([read, write], goal="Order a mug, then check opening hours on citymuseum.org.")
    assert sets.write == frozenset({SHOP})
    assert {"https://flights.example", SHOP, "https://citymuseum.org", "https://www.citymuseum.org"} <= sets.read
    assert not OriginSets.from_plan([], goal="see notes.txt, version 3.5 e.g. the README.docx").read
    assert "https://evil.example" not in sets.read
    grown, needs_person = OriginSets(sets.read, frozenset()).replanned([write])
    assert grown.write == frozenset() and needs_person == frozenset({SHOP})  # only the person adds writes


def test_a_new_write_origin_needs_an_approval_for_that_site() -> None:
    clock = FakeClock()
    approval = _approval(SideEffect.FINANCIAL, clock)
    assert "https://pay.shop.example" in OriginSets().approve_write("https://pay.shop.example", approval).write
    with pytest.raises(ValueError):
        OriginSets().approve_write("https://evil.example", approval)


def test_page_commands_without_requests_use_their_site() -> None:
    page_command = make_capability(binding=None, layouts=(), params=(), state="candidate",
                                   source=Source.DOM, identity=IdentityMode.PERSON_SESSION,
                                   provenance=Provenance(discovered_by=Source.DOM))
    assert capability_origins(page_command) == {"https://flights.example", "https://www.flights.example"}


def test_model_urls_must_come_from_the_goal_a_search_or_a_served_link() -> None:
    urls = UrlProvenance("Read https://news.example/today and compare with shop.org")
    urls.add(["https://search.example/r/1"])
    urls.add_links("https://shop.example/list", ["/item/7", "https://partner.example/x"])
    allowed = ["https://news.example/today", "https://search.example/r/1", "https://shop.example/item/7",
               "https://partner.example/x", "https://www.shop.org/", "https://shop.example/item/7#reviews"]
    refused = ["https://shop.example/item/7?d=CH93", "https://news.example/other", "https://evil.example/",
               "https://shop.org.evil.example/", "https://shop.org/?q=x", "javascript:alert(1)"]
    assert all(urls.allows(u) for u in allowed)
    assert not any(urls.allows(u) for u in refused)
