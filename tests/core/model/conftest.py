"""Fixtures of the model tests."""

from __future__ import annotations

import pytest

from hydra_aci.core.schema import Capability

from model_support import read


@pytest.fixture
def commands() -> tuple[Capability, ...]:
    return (read("search_products", "query", description="Search the shop."),
            read("track_order", "order_id", description="Track one order."))
