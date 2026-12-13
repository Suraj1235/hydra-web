"""Tests for the Task 9 Wave 0 SecretHandle / InjectionDescriptor contract.

``SecretHandle`` and ``InjectionDescriptor`` are the opaque shapes Head 6
hands outward so a secret can be *referenced* (by other heads, descriptors,
logs, or traces) without ever exposing its plaintext value. Only
``SecurityVault.resolve_handle`` -- intended to be called from inside
``BiometricCamouflage.execute_injection`` -- may turn a handle back into
plaintext.
"""

import dataclasses

import pytest

from hydra_aci.heads.head6_vault import (
    InjectionDescriptor,
    SecretHandle,
    SecurityVault,
)


CANARY = "HYDRA_SECRET_HANDLE_CANARY"


def _vault(tmp_path):
    return SecurityVault(storage_path=str(tmp_path / "vault.json"))


def test_secret_handle_is_frozen_and_carries_no_plaintext(tmp_path):
    vault = _vault(tmp_path)
    vault.set_secret("password", CANARY, domain="example.com")

    handle = vault.secret_handle("password", domain="example.com", field_role="password")

    assert isinstance(handle, SecretHandle)
    assert dataclasses.is_dataclass(handle)
    with pytest.raises(dataclasses.FrozenInstanceError):
        handle.handle_id = "tampered"  # type: ignore[misc]

    # The handle_id is opaque -- it must not itself encode/equal the key name
    # or the secret value.
    assert handle.handle_id != "password"
    assert CANARY not in handle.handle_id
    assert CANARY not in str(handle)
    assert CANARY not in repr(handle)
    assert {f.name for f in dataclasses.fields(handle)} == {
        "handle_id",
        "domain",
        "field_role",
    }


def test_secret_handle_unknown_key_name_raises_keyerror(tmp_path):
    vault = _vault(tmp_path)
    with pytest.raises(KeyError):
        vault.secret_handle("does_not_exist")


def test_resolve_handle_round_trips_to_the_original_plaintext(tmp_path):
    vault = _vault(tmp_path)
    vault.set_secret("password", CANARY, domain="example.com")
    handle = vault.secret_handle("password", domain="example.com")

    assert vault.resolve_handle(handle) == CANARY


def test_resolve_handle_rejects_non_secret_handle_objects(tmp_path):
    vault = _vault(tmp_path)
    vault.set_secret("password", CANARY, domain="example.com")

    with pytest.raises(TypeError):
        vault.resolve_handle("password")  # type: ignore[arg-type]


def test_resolve_handle_rejects_unknown_handle_id(tmp_path):
    vault = _vault(tmp_path)
    vault.set_secret("password", CANARY, domain="example.com")

    forged = SecretHandle(handle_id="not-a-real-handle")
    with pytest.raises(KeyError):
        vault.resolve_handle(forged)


def test_resolve_handle_ignores_domain_claimed_by_a_hand_built_handle(tmp_path):
    """A hand-constructed SecretHandle must not be able to widen its own scope.

    Resolution is keyed off the vault's own record captured at
    ``secret_handle()`` mint time, not whatever ``domain`` a caller's
    ``SecretHandle`` instance happens to claim.
    """
    vault = _vault(tmp_path)
    vault.set_secret("password", CANARY, domain="example.com")
    real_handle = vault.secret_handle("password", domain="example.com")

    spoofed = SecretHandle(
        handle_id=real_handle.handle_id,
        domain="evil.example.net",
        field_role=real_handle.field_role,
    )

    # Still resolves using the vault's authoritative "example.com" scope
    # record, not the spoofed "evil.example.net" claimed on the dataclass.
    assert vault.resolve_handle(spoofed) == CANARY


def test_injection_descriptor_never_carries_plaintext(tmp_path):
    vault = _vault(tmp_path)
    vault.set_secret("password", CANARY, domain="example.com")
    handle = vault.secret_handle("password", domain="example.com", field_role="password")

    descriptor = InjectionDescriptor(
        handle_id=handle.handle_id,
        selector_hint="input[name='password']",
        field_role="password",
    )

    assert dataclasses.is_dataclass(descriptor)
    with pytest.raises(dataclasses.FrozenInstanceError):
        descriptor.selector_hint = "tampered"  # type: ignore[misc]
    assert {f.name for f in dataclasses.fields(descriptor)} == {
        "handle_id",
        "selector_hint",
        "field_role",
    }
    assert CANARY not in str(descriptor)
    assert CANARY not in repr(descriptor)
