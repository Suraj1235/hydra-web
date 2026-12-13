from __future__ import annotations

import pytest

from hydra_aci.challenges.models import (
    ChallengeDescriptor,
    ChallengeKind,
    SolutionLease,
)
from hydra_aci.heads.head6_vault import SecurityVault


def test_public_descriptor_removes_url_secrets_and_private_solver_parameters() -> None:
    descriptor = ChallengeDescriptor(
        kind=ChallengeKind.TURNSTILE,
        page_url="https://user:pass@example.test/login?token=canary#secret",
        site_key="0x-public-site-key",
        action="login",
        parameters={
            "cData": "private-cdata",
            "chlPageData": "private-page-data",
            "cookies": "session=canary",
        },
    )

    public = descriptor.public_dict()

    assert public["page_url"] == "https://example.test/login"
    assert public["origin"] == "https://example.test"
    assert public["site_key"] == "0x-public-site-key"
    rendered = repr(descriptor) + repr(public)
    assert "pass" not in rendered
    assert "canary" not in rendered
    assert "private-cdata" not in rendered
    assert public["private_parameter_names"] == ["cData", "chlPageData", "cookies"]


def test_solution_lease_is_redacted_one_shot_and_zeroized() -> None:
    lease = SolutionLease(
        provider="capsolver",
        task_id="task-123",
        values={"token": "TOKEN_CANARY", "aws_waf_token": "WAF_CANARY"},
        user_agent="UA_CANARY",
    )

    assert "TOKEN_CANARY" not in repr(lease)
    assert "WAF_CANARY" not in repr(lease)
    assert "UA_CANARY" not in repr(lease)
    assert lease.public_dict() == {
        "provider": "capsolver",
        "task_id": "task-123",
        "value_names": ["aws_waf_token", "token"],
        "has_user_agent": True,
        "consumed": False,
    }

    material = lease.consume()
    assert material.values["token"] == "TOKEN_CANARY"
    assert material.user_agent == "UA_CANARY"
    assert lease.public_dict()["consumed"] is True

    with pytest.raises(RuntimeError, match="already consumed"):
        lease.consume()


@pytest.mark.asyncio
async def test_solution_lease_crosses_h6_only_for_the_h5_callback() -> None:
    lease = SolutionLease(
        provider="capsolver",
        task_id="task-456",
        values={"token": "TOKEN_CANARY"},
        user_agent="UA_CANARY",
    )
    retained = []

    async def apply(material):
        retained.append(material)
        assert material.values["token"] == "TOKEN_CANARY"
        assert material.user_agent == "UA_CANARY"
        return True

    result = await lease.consume_with_vault(SecurityVault(), apply)

    assert result is True
    assert lease.public_dict()["consumed"] is True
    assert dict(retained[0].values) == {}
    assert "TOKEN_CANARY" not in repr(lease)
    with pytest.raises(RuntimeError, match="already consumed"):
        await lease.consume_with_vault(SecurityVault(), apply)
