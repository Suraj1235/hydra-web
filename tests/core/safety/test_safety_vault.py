"""The vault: handles, exact scope, persistence and secrets found in goals."""

from __future__ import annotations

import json
import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr

from hydra_aci.core.ports import SecretVault
from hydra_aci.core.safety import SecretRefused, Vault, VaultCorrupt, VaultKeyMismatch, protect_goal
from hydra_aci.core.schema import IdentityMode
from hydra_aci.core.testing import FakeClock

pytestmark = pytest.mark.asyncio

KEY = bytes(range(32))


async def test_release_is_bound_to_the_exact_host_purpose_and_time() -> None:
    """SAF-29, SAF-30: no subdomains, no other purpose, not after expiry."""

    clock = FakeClock()
    vault: SecretVault = Vault(clock=clock)
    assert isinstance(vault, Vault)
    handle = vault.store("airline_login", SecretStr("hunter2-pass"), domain="air.example",
                         expires_at=clock.now() + timedelta(seconds=60))
    assert handle == "secret:airline_login"
    value = await vault.release(handle, domain="air.example", purpose="fill")
    assert value.get_secret_value() == "hunter2-pass" and "hunter2" not in repr(value) + repr(vault)
    for domain, purpose in (("evil.air.example", "fill"), ("air.example.evil.example", "fill"),
                            ("xair.example", "fill"), ("air.example", "http"), ("", "fill")):
        with pytest.raises(SecretRefused):
            await vault.release(handle, domain=domain, purpose=purpose)
    clock.advance(61)
    with pytest.raises(SecretRefused, match="expired"):
        await vault.release(handle, domain="air.example", purpose="fill")


async def test_tokens_are_bound_to_one_resource_and_identity() -> None:
    vault = Vault()
    handle = vault.store("cal", "tok-123456", origin="https://cal.example/", path_prefix="/v2")
    assert vault.credential(handle, "https://cal.example/v2/events", IdentityMode.PERSON_SESSION)[0] == "Authorization"
    for url, identity in (("https://cal.example/v1/x", IdentityMode.PERSON_SESSION),
                          ("https://cal.example/v2x", IdentityMode.PERSON_SESSION),
                          ("http://cal.example/v2", IdentityMode.PERSON_SESSION),
                          ("https://cal.example:8443/v2", IdentityMode.PERSON_SESSION),
                          ("https://cal.example/v2", IdentityMode.AGENT)):
        with pytest.raises(SecretRefused):
            vault.credential(handle, url, identity)
    with pytest.raises(SecretRefused):
        await vault.release(handle, domain="cal.example", purpose="fill")  # a token is never typed into a page
    assert (await vault.release(handle, domain="https://cal.example", purpose="http")).get_secret_value() == "tok-123456"


async def test_the_vault_persists_privately_and_refuses_a_wrong_key_or_edited_scope(tmp_path: Path) -> None:
    """SAF-24 to SAF-27; report 05: an edited scope released a secret elsewhere."""

    path = tmp_path / "vault.json"
    vault = Vault(path, key=KEY)
    handle = vault.store("s", "value-123456", domain="shop.example")
    assert vault.persistent
    if sys.platform != "win32":  # Windows has no owner-only mode bits
        assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    assert "value-123456" not in path.read_text()
    reopened = Vault(path, key=KEY)
    assert reopened.key_id == vault.key_id
    assert (await reopened.release(handle, domain="shop.example", purpose="fill")).get_secret_value() == "value-123456"
    with pytest.raises(VaultKeyMismatch):
        Vault(path, key=bytes(32))
    data = json.loads(path.read_text())
    data["entries"]["s"]["scope"]["domain"] = "evil.example"
    path.write_text(json.dumps(data))
    with pytest.raises(SecretRefused, match="stored scope"):
        await Vault(path, key=KEY).release(handle, domain="evil.example", purpose="fill")


async def test_a_corrupt_file_is_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "vault.json"
    path.write_text("{not json")
    with pytest.raises(VaultCorrupt):
        Vault(path, key=KEY)
    assert path.read_text() == "{not json"


async def test_without_a_durable_key_nothing_is_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SAF-26: never write under a key that cannot be recovered."""

    monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
    vault = Vault.open(tmp_path / "vault.json", use_keychain=False)
    vault.store("s", "value-123456", domain="shop.example")
    assert not vault.persistent and "not survive a restart" in vault.note
    assert list(tmp_path.iterdir()) == []


async def test_env_and_passphrase_keys_persist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
    monkeypatch.setenv("HYDRA_VAULT_SCRYPT_N", "1024")
    path = tmp_path / "p.json"
    first = Vault.open(path, passphrase="correct horse battery", use_keychain=False)
    handle = first.store("s", "value-123456", domain="shop.example")
    again = Vault.open(path, passphrase="correct horse battery", use_keychain=False)
    assert again.persistent and (await again.release(handle, domain="shop.example", purpose="fill"))
    with pytest.raises(VaultKeyMismatch):
        Vault.open(path, passphrase="wrong horse", use_keychain=False)


async def test_rotation_re_encrypts_every_entry(tmp_path: Path) -> None:
    path = tmp_path / "v.json"
    vault = Vault(path, key=KEY)
    handle = vault.store("s", "value-123456", domain="shop.example")
    before = json.loads(path.read_text())
    vault.rotate(os.urandom(32))
    after = json.loads(path.read_text())
    assert after["key_version"] == 2 and after["key_id"] != before["key_id"]
    assert after["entries"]["s"]["sealed"] != before["entries"]["s"]["sealed"]
    assert (await vault.release(handle, domain="shop.example", purpose="fill")).get_secret_value() == "value-123456"
    assert vault.revoke(handle) and vault.handles() == []


async def test_secrets_in_a_goal_become_handles_before_anything_sees_them() -> None:
    """SAF-94: §16.9 "a secret-looking string in a goal is moved to the vault"."""

    vault = Vault()
    goal = ("Pay with card 4111 1111 1111 1111, CVV 123, sign in with password: s3cr3t! "
            "and token Bearer abcdef1234567890abcdef. My PIN is 9042.")
    safe, handles = protect_goal(goal, vault)
    for secret in ("4111 1111 1111 1111", "s3cr3t!", "abcdef1234567890abcdef", "9042", "CVV 123"):
        assert secret not in safe, safe
    assert len(handles) == 5 and all(h in safe for h in handles)
    with pytest.raises(SecretRefused, match="not bound"):
        await vault.release(handles[0], domain="shop.example", purpose="fill")
    vault.bind(handles[0], domain="shop.example")
    assert (await vault.release(handles[0], domain="shop.example", purpose="fill")).get_secret_value()
    with pytest.raises(SecretRefused, match="already belongs"):
        vault.bind(handles[0], domain="evil.example")
    assert protect_goal("Find the cheapest flight to Lisbon on 2027-05-03", vault) == (
        "Find the cheapest flight to Lisbon on 2027-05-03", [])
