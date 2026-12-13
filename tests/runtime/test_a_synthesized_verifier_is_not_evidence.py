"""A verifier Hydra invented for itself is not evidence of verifiability (Z13).

MEASURED PREMISE, before any change (probe reproduced by
``TestTheGateIsUnreachable`` below):

1. ``runtime/planner.py:366-367`` refuses a non-READ_ONLY capability that has
   no verifier, and ``planner.py:403-405`` calls any non-empty, non-``"none"``
   verifier type sufficient.

2. ``runtime/registry.py:163-170`` refuses to REGISTER a non-READ_ONLY
   capability whose ``verifier`` is ``None`` ("verifier is required for
   consequential capability"). So by the time the planner sees a descriptor,
   ``verifier is None`` is already impossible.

3. ``runtime/bindings.py:_legacy_verifier`` fabricates
   ``{"type": "runtime_evidence", "checks": ("execution_result",)}`` for
   EXACTLY the consequential capabilities whose source declared nothing --
   measured across all six non-READ_ONLY ``SideEffect`` members, all six get
   the identical stamp.

   Together 2 and 3 mean the planner gate cannot fire on anything a compiler
   produced: it is reachable only from a hand-built descriptor that explicitly
   declares ``type="none"`` (which is what ``test_planner_filters.py`` does,
   and nothing in ``hydra_aci/`` emits).

4. ``execution_result`` -- the check that stamp NAMES -- is performed by no
   code in the repository. ``grep -rn execution_result`` matches exactly one
   line: the line that invents it. By this repo's own binding rule
   (``mcp_app_bridge.py``: "an unperformed check is the defect, not the fix")
   the stamp is a declaration with nothing behind it.

5. THE HARM, measured: ``_verifier_strength`` ranks that fabrication
   ``(1, 1, 0, 1)`` and an honest verifier-less read ``(0, 0, 0, 0)``, and
   verifier strength is compared BEFORE ``_SIDE_EFFECT_SAFETY``. So at equal
   relevance a POST beat an otherwise identical GET for ``primary`` -- the
   invented verifier bought the mutating route priority over the read.

THE FIX, at the seam this unit owns:

* ``bindings.py`` names the fabrication once
  (``SYNTHESIZED_VERIFIER``) and says in one place what it is for: satisfying
  the registry invariant in 2, and nothing else. Its VALUE is unchanged on
  purpose -- ``verifier`` is folded into ``semantic_fingerprint``, so editing
  the string would move every mutating capability's ``capability_id``.

* ``planner.py`` stops paying rank credit for it. The synthesized stamp scores
  the same as no verifier at all, so ``_SIDE_EFFECT_SAFETY`` decides the tie
  it was designed to decide.

Deliberately NOT done: making the gate REJECT the synthesized stamp. That
would be honest and would also delete every mutating capability whose source
declares no postcondition -- the whole browser-mutation and unannotated-MCP
surface. ``TestTheRouteSurvives`` pins that it does not happen.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from hydra_aci.runtime.bindings import (
    SYNTHESIZED_VERIFIER,
    _legacy_verifier,
    executable_from_legacy_tool,
)
from hydra_aci.runtime.planner import (
    _has_verifier,
    _verifier_strength,
    plan_execution,
)
from hydra_aci.runtime.registry import CapabilityRegistry, tool_dict_for_entry
from hydra_aci.side_effects import SideEffect


GOAL = "list products"


def _tool(name: str, method: str, meta_extra: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """A legacy tool whose name and description carry the SAME goal terms.

    Relevance is compared before verifier strength, so the two capabilities
    have to tie on relevance for this test to be about the verifier at all.
    """

    meta: Dict[str, Any] = {
        "action": "api_call",
        "url": f"https://z13.test/{name}",
        "method": method,
    }
    meta.update(meta_extra or {})
    return {
        "name": name,
        "description": "list products",
        "parameters": {"type": "object", "properties": {}},
        "meta": meta,
    }


def _entry(name: str, method: str, meta_extra: Dict[str, Any] | None = None):
    return executable_from_legacy_tool(
        _tool(name, method, meta_extra),
        namespace="z13",
        origin="https://z13.test",
    )


def _plan(*entries):
    return plan_execution(CapabilityRegistry.build(list(entries)), goal=GOAL)


class TestTheGateIsUnreachable:
    """Records premise 1-3 so a future change that closes it is visible."""

    @pytest.mark.parametrize(
        "effect",
        [effect for effect in SideEffect if effect is not SideEffect.READ_ONLY],
    )
    def test_every_consequential_effect_gets_the_same_invented_stamp(
        self, effect: SideEffect
    ) -> None:
        assert _legacy_verifier({}, effect) == SYNTHESIZED_VERIFIER

    def test_a_read_is_left_honestly_verifier_less(self) -> None:
        assert _legacy_verifier({}, SideEffect.READ_ONLY) is None

    def test_a_compiled_mutation_always_passes_the_gate(self) -> None:
        descriptor = _entry("list_products_two", "POST").descriptor
        assert descriptor.side_effect is not SideEffect.READ_ONLY
        assert descriptor.verifier == SYNTHESIZED_VERIFIER
        assert _has_verifier(descriptor) is True


class TestTheInventedStampBuysNothing:
    def test_a_fabricated_verifier_does_not_outrank_an_honest_read(self) -> None:
        """The failing assertion this unit exists for.

        Before the fix: primary is ``list_products_two`` (the POST), because
        its invented verifier scores (1, 1, 0, 1) against the read's
        (0, 0, 0, 0) and verifier strength is ranked above side-effect safety.
        """

        read = _entry("list_products_one", "GET")
        write = _entry("list_products_two", "POST")
        assert read.descriptor.side_effect is SideEffect.READ_ONLY
        assert write.descriptor.side_effect is not SideEffect.READ_ONLY

        plan = _plan(read, write)
        assert plan.primary is not None
        assert plan.primary.capability_name == "list_products_one", (
            "a verifier Hydra invented for the POST outranked a read that "
            "makes no claim at all; the fabrication must not buy priority"
        )

    def test_the_synthesized_stamp_scores_as_no_verifier(self) -> None:
        descriptor = _entry("list_products_two", "POST").descriptor
        assert _verifier_strength(descriptor) == (0, 0, 0, 0)

    def test_a_declared_verifier_keeps_its_credit(self) -> None:
        """Do not flatten every verifier -- only the one we invented."""

        declared = _entry(
            "list_products_three",
            "POST",
            {"verifier": {"type": "postcondition", "checks": ["record_present"]}},
        ).descriptor
        assert declared.verifier is not None
        assert declared.verifier != SYNTHESIZED_VERIFIER
        assert _verifier_strength(declared)[0] == 1

    def test_a_round_trip_does_not_launder_the_stamp_into_a_declaration(self) -> None:
        """Why the comparison is BY VALUE and not an "is_synthesized" flag.

        ``registry.tool_dict_for_entry`` writes the descriptor's verifier back
        into legacy ``meta``, so the next compile reads the stamp Hydra
        invented as though the SOURCE had declared it. Measured: the meta
        carries ``{'type': 'runtime_evidence', 'checks': ['execution_result']}``
        after the round trip. A provenance flag would be lost on that hop; the
        value is not.
        """

        once = _entry("list_products_two", "POST")
        twice = executable_from_legacy_tool(
            tool_dict_for_entry(once),
            namespace="z13",
            origin="https://z13.test",
        )
        assert twice.descriptor.verifier == SYNTHESIZED_VERIFIER
        assert _verifier_strength(twice.descriptor) == (0, 0, 0, 0)
        assert twice.descriptor.capability_id == once.descriptor.capability_id

    def test_a_declared_postcondition_outranks_the_invented_one(self) -> None:
        invented = _entry("list_products_two", "POST")
        declared = _entry(
            "list_products_three",
            "POST",
            {"verifier": {"type": "postcondition", "checks": ["record_present"]}},
        )
        plan = _plan(invented, declared)
        assert plan.primary is not None
        assert plan.primary.capability_name == "list_products_three"


class TestTheRouteSurvives:
    """The fix must cost no capability -- the mutation stays reachable."""

    def test_the_fabricated_mutation_is_still_admitted(self) -> None:
        read = _entry("list_products_one", "GET")
        write = _entry("list_products_two", "POST")
        plan = _plan(read, write)

        rejected = {rejection.route.capability_name for rejection in plan.rejections}
        assert "list_products_two" not in rejected, (
            "rejecting the synthesized stamp deletes every mutating capability "
            "whose source declares no postcondition"
        )
        offered = {route.capability_name for route in plan.fallbacks}
        if plan.primary is not None:
            offered.add(plan.primary.capability_name)
        assert "list_products_two" in offered

    def test_a_lone_mutation_is_still_the_primary_route(self) -> None:
        plan = _plan(_entry("list_products_two", "POST"))
        assert plan.primary is not None
        assert plan.primary.capability_name == "list_products_two"
        assert plan.rejections == ()
