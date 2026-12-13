"""Task 0 regression: T4 (fill_contact) success requires
``benchmarks.harness.tasks.score_fill_contact`` (the SUBMISSION_MARKER
present in the run's own reported evidence), NOT merely 2 successful `type`
actions plus 1 successful `click` in the trace.
"""
from __future__ import annotations

import pytest

from benchmarks.harness.adapters import HydraAdapter
from benchmarks.harness.tasks import T4, SUBMISSION_MARKER


class _FakeSDK:
    """Stands in for hydra_aci.sdk.HydraSDK in HydraAdapter._run_t4, which
    does `from hydra_aci.sdk import HydraSDK` locally and calls
    `HydraSDK(config=cfg)` -- patching the real class object makes that
    local import resolve to this fake."""

    _canned: dict = {}

    def __init__(self, config=None):
        self.config = config

    async def start(self):
        pass

    async def stop(self):
        pass

    async def run(self, goal, target, max_steps=10, policy=None):
        return self._canned


def _make_fake_sdk_cls(canned: dict):
    return type("FakeSDK", (_FakeSDK,), {"_canned": canned})


@pytest.fixture(autouse=True)
def _force_llm_key(monkeypatch):
    import benchmarks.harness.adapters as adapters_module

    monkeypatch.setattr(adapters_module, "_has_llm_key", lambda: True)


@pytest.mark.asyncio
async def test_t4_hydra_adapter_fails_with_two_types_and_a_click_but_no_marker(monkeypatch):
    """Today's bug: typed>=2 and clicked used to be scored a SUCCESS with no
    submission-marker evidence at all. It must be a failure."""
    import hydra_aci.sdk as sdk_module

    canned = {
        "browser_launched": True,
        "status": "completed",
        "trace": [
            {"action": "type", "status": "success"},
            {"action": "type", "status": "success"},
            {"action": "click", "status": "success"},
        ],
    }
    monkeypatch.setattr(sdk_module, "HydraSDK", _make_fake_sdk_cls(canned))

    adapter = HydraAdapter()
    metrics = await adapter._run_t4(T4, "http://example.invalid")

    assert metrics.success is False


@pytest.mark.asyncio
async def test_t4_hydra_adapter_passes_when_submission_marker_present(monkeypatch):
    import hydra_aci.sdk as sdk_module

    canned = {
        "browser_launched": True,
        "status": "completed",
        "trace": [
            {"action": "type", "status": "success"},
            {"action": "type", "status": "success"},
            {"action": "click", "status": "success"},
            {
                "action": "extract_content",
                "status": "success",
                "output": f"Thanks for contacting us. {SUBMISSION_MARKER}",
            },
        ],
    }
    monkeypatch.setattr(sdk_module, "HydraSDK", _make_fake_sdk_cls(canned))

    adapter = HydraAdapter()
    metrics = await adapter._run_t4(T4, "http://example.invalid")

    assert metrics.success is True
