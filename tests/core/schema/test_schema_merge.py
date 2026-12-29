"""Merging published and learned descriptions (§11.10.2; SCH-39, SCH-40)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from hydra_aci.core import schema as s
from hydra_aci.core.testing import make_capability, make_key, make_param


def _published(**fields: Any) -> s.Capability:
    defaults: dict[str, Any] = dict(
        name="searchFlights", description="Search flights (publisher).", source=s.Source.OPENAPI,
        rung=s.Rung.L4, trust=s.Trust.PUBLISHED,
        params=(make_param("origin"), make_param("destination"), make_param("depart_on"),
                make_param("cabin", required=False)),
        binding=s.HttpBinding(method="GET", url="https://api.flights.example/v1/search"))
    return make_capability(**{**defaults, **fields})


def _learned(**fields: Any) -> s.Capability:
    page = s.LayoutBinding(layout=s.Layout(form_factor=s.FormFactor.WIDE,
                                           variant=s.VariantKey(host="flights.example")),
                           binding=s.PageBinding(steps=(s.HumanStep(verb=s.Verb.READ),)))
    defaults: dict[str, Any] = dict(
        params=(make_param("origin"), make_param("destination"), make_param("depart_on", format="date")),
        layouts=(page,), expected=s.Expectation(url="https://flights.example/results*"),
        validation=s.ValidationRecord(state=s.DescriptorState.VALIDATED, health=0.92),
        drift=s.DriftFingerprint(page_types=("results",)))
    return make_capability(**{**defaults, **fields})


def test_publisher_gives_the_contract_and_the_page_gives_bindings() -> None:
    """SCH-39: same key and learned inputs a subset with compatible types."""

    published, learned = _published(), _learned()
    outcome = s.merge(published, learned)
    merged = outcome.merged
    assert merged is not None
    assert (merged.name, merged.description) == ("searchFlights", "Search flights (publisher).")
    assert merged.binding == published.binding and merged.layouts == learned.layouts
    assert merged.alternate_bindings[0].binding == learned.binding  # the learned L3 request is kept
    assert merged.validation.health == 0.92 and merged.drift == learned.drift
    assert merged.expected == learned.expected
    assert merged.validation.unseen_params == ("cabin",)
    assert dict(merged.params[2].ty) == {"type": "string", "format": "date"}  # narrowed
    assert merged.version == published.version + 1
    assert any("not yet seen" in e.reason for e in merged.provenance.history)


def test_the_stricter_side_effect_always_wins() -> None:
    """SCH-40: a published read the page shows changing state is a write."""

    key = make_key(side_effect=s.SideEffect.FINANCIAL)
    learned = _learned(key=key, state=s.DescriptorState.VALIDATED, validation=s.ValidationRecord(
        state=s.DescriptorState.VALIDATED))
    outcome = s.merge(_published(), learned)
    merged = outcome.merged
    assert merged is not None
    assert merged.side_effect is s.SideEffect.FINANCIAL and merged.kind is s.Kind.ACT
    assert merged.pause is not None and merged.pause.kind is s.PauseKind.FINANCIAL
    assert merged.id == s.capability_id(merged.op_key)
    assert outcome.replaces == (_published().id,)  # the store aliases the old read id
    assert merged.validation.state is s.DescriptorState.CANDIDATE  # a read's validation proves no write


def test_inputs_or_types_the_publisher_does_not_declare_keep_them_apart() -> None:
    """§11.10.2: non-subset or incompatible keeps both, prefers published, logs it."""

    published = _published()
    extra = _learned(params=(make_param("origin"), make_param("promo_code")))
    clash = _learned(params=(make_param("origin", "integer"),))
    for learned in (extra, clash, _learned(identity=s.IdentityMode.PERSON_SESSION),
                    _learned(key=make_key(s.OperationVerb.LIST))):
        outcome = s.merge(published, learned)
        assert outcome.kept_apart and outcome.preferred == published and outcome.log


def test_result_disagreement_blocks_learned_validation() -> None:
    merged = s.merge(_published(), _learned()).merged
    assert merged is not None
    flagged = s.note_result_disagreement(merged, reason="prices differ")
    assert flagged.validation.results_disagree
    assert all(a.validation.results_disagree for a in flagged.alternate_bindings)
    assert flagged.validation.offer_level(datetime.now(timezone.utc)) is s.OfferLevel.UNVALIDATED


def test_observed_enums_never_narrow_the_publishers_contract() -> None:
    assert s.narrower_schema({"type": "string"}, {"type": "string", "enum": ["a"]}) == {"type": "string"}
    assert s.narrower_schema({"enum": ["a", "b"]}, {"enum": ["z"]}) is None
    assert s.narrower_schema({"type": "number"}, {"type": "integer"}) == {"type": "integer"}
    assert s.narrower_schema({"type": "integer"}, {"type": "number"}) is None
