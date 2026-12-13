from __future__ import annotations

from types import SimpleNamespace

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.heads.head7_router import HitlRouter


class Router(HitlRouter):
    def __init__(self) -> None:
        super().__init__()
        self.received = None

    async def detect_challenge(self, page):
        return "turnstile"

    async def resolve_challenge(
        self,
        page,
        challenge_type,
        config=None,
        vault=None,
        camouflage=None,
        proxy=None,
    ):
        self.received = (vault, camouflage, proxy)
        return True


@pytest.mark.asyncio
async def test_action_checkpoint_passes_session_h5_h6_and_proxy_to_real_h7() -> None:
    router = Router()
    camouflage = object()
    vault = object()
    proxy = {"proxyType": "http", "proxyAddress": "proxy.test", "proxyPort": 8080}
    session = {
        "camouflage": camouflage,
        "enclave": SimpleNamespace(active_proxy=proxy),
    }
    sdk = SimpleNamespace(
        router=router,
        vault=vault,
        config=SimpleNamespace(),
        kernel=SimpleNamespace(sessions={"session": session}),
    )

    clear, error = await ActionExecutor(sdk)._run_h7_checkpoint(
        "before", object(), "click", "session", None
    )

    assert clear is True and error is None
    assert router.received == (vault, camouflage, proxy)

