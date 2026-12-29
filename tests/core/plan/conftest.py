"""Fixtures of the planning tests."""

from __future__ import annotations

import pytest

from hydra_aci.core.schema import Capability

from plan_support import build_catalogue


@pytest.fixture(scope="session")
def catalogue() -> list[Capability]:
    return build_catalogue()
