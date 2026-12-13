"""Task 9 boundary gate: no head may perform a raw, un-camouflaged DOM write
of a plaintext secret value.

``SecurityVault.inject_secret`` used to have a fallback path (reached
whenever no ``camouflage`` instance was supplied) that did exactly this:
``element.evaluate("(el, val) => { el.value = val; ... }", secret_val)`` --
the sharpest H6/H5 boundary violation identified for Task 9. That fallback
is gone: every secret DOM write goes through Head 5's
``human_type(is_secret=True)`` (via ``BiometricCamouflage.execute_injection``),
never a bare ``element.evaluate`` call carrying the plaintext value as an
argument. When no Head-5 camouflage is available, ``inject_secret`` fails
closed (raises) rather than ever writing plaintext to the DOM itself.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from hydra_aci.heads.head6_vault import SecurityVault, SecretInjectionUnavailableError


CANARY = "HYDRA_NO_RAW_DOM_WRITE_CANARY"


def _vault(tmp_path):
    vault = SecurityVault(storage_path=str(tmp_path / "vault.json"))
    vault.set_secret("password", CANARY, domain="example.com")
    return vault


@pytest.mark.asyncio
async def test_inject_secret_fails_closed_without_camouflage_never_writing_raw_dom(tmp_path):
    vault = _vault(tmp_path)
    element = MagicMock()
    element.focus = AsyncMock()
    element.evaluate = AsyncMock()
    page = MagicMock()
    page.wait_for_selector = AsyncMock(return_value=element)

    # No camouflage supplied -- inject_secret must fail closed rather than
    # ever falling back to a raw, plaintext element.evaluate DOM write.
    with pytest.raises(SecretInjectionUnavailableError):
        await vault.inject_secret(page, "input[name='password']", "password")

    element.evaluate.assert_not_awaited()
    page.wait_for_selector.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_injection_resolves_the_handle_and_types_with_is_secret(
    tmp_path, monkeypatch
):
    from hydra_aci.heads.head5_camouflage import BiometricCamouflage
    from hydra_aci.heads.head6_vault import InjectionDescriptor

    vault = _vault(tmp_path)
    handle = vault.secret_handle("password", domain="example.com", field_role="password")
    descriptor = InjectionDescriptor(
        handle_id=handle.handle_id,
        selector_hint="input[name='password']",
        field_role="password",
    )

    element = MagicMock()
    page = MagicMock()
    page.wait_for_selector = AsyncMock(return_value=element)

    camouflage = BiometricCamouflage()
    captured: dict = {}

    async def fake_human_type(el, text, is_secret=False):
        captured["element"] = el
        captured["text"] = text
        captured["is_secret"] = is_secret

    monkeypatch.setattr(camouflage, "human_type", fake_human_type)

    await camouflage.execute_injection(page, descriptor, vault)

    assert captured["element"] is element
    assert captured["text"] == CANARY
    assert captured["is_secret"] is True
    # The descriptor itself must never carry the plaintext value -- it only
    # ever held the opaque handle_id.
    assert CANARY not in str(descriptor)
    assert CANARY not in repr(descriptor)
