from __future__ import annotations

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.kernel import OrchestrationKernel


@pytest.mark.asyncio
async def test_kernel_threads_selected_backend_to_enclave(monkeypatch) -> None:
    captured = {}

    class Enclave:
        # **kwargs so this double tolerates enclave kwargs it does not assert on
        # (e.g. profile_dir_override). The assertion below is unchanged -- it still
        # proves the kernel threads the SELECTED BACKEND through.
        def __init__(
            self, *, config, cdp_url, browserbase_api_key, backend_override=None, **kwargs
        ):
            captured["backend"] = backend_override
            captured["kwargs"] = kwargs

        async def close(self):
            return None

        def fingerprint_application_report(self):
            return {}

    monkeypatch.setattr("hydra_aci.kernel.BrowserEnclave", Enclave)
    kernel = OrchestrationKernel(config=HydraConfig())

    await kernel.create_session(
        "session",
        "https://example.test",
        "log in",
        browser_backend="patchright",
    )

    assert captured["backend"] == "patchright"
    await kernel.delete_session("session")
