"""The fast lane types a goal's input only into a field that takes it."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hydra_aci.core.ports import ElementCandidate
from hydra_aci.core.spine.actlane import ActLane
from hydra_aci.core.testing.factories import make_element

pytestmark = pytest.mark.asyncio
GOAL = {"url": "https://garden.example/", "address": "Lindenweg 12, 8001 Zurich", "city": "Zurich"}


class Eager:
    """Ranks the first field highest for any query, as a semantic match can for an odd one."""

    async def ground(self, query, candidates, **_):  # type: ignore[no-untyped-def]
        return [(candidates[0], 1.0)] if candidates else []


def box(name: str) -> ElementCandidate:
    return ElementCandidate(handle=name, descriptor=make_element(role="textbox", name=name), visible=True,
                            enabled=True, value="")


async def typed(*names: str) -> list[tuple[str, str]]:
    lane = ActLane.__new__(ActLane)
    lane.deps = SimpleNamespace(retriever=Eager())
    lane.state = SimpleNamespace(inputs=GOAL, lane_typed=set())
    done: list[tuple[str, str]] = []
    snapshot = SimpleNamespace(elements=tuple(box(n) for n in names))
    while (move := await lane._field_for_input(snapshot)) is not None:
        assert move.input is not None and move.candidate is not None
        done.append((move.input, move.candidate.descriptor.name or ""))
        lane.state.lane_typed.add(move.input)
    return done


async def test_the_goals_link_never_fills_a_name_field() -> None:
    assert not any(name == "url" for name, _ in await typed("Name"))
    assert ("url", "Website url") in await typed("Website url")


async def test_a_whole_address_is_not_typed_where_the_form_asks_for_its_parts() -> None:
    assert not any(name == "address" for name, _ in await typed("Street address", "Postcode", "City"))
    assert ("address", "Home address") in await typed("Home address")
