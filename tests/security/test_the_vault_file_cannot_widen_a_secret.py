"""Editing the vault file must not release a secret; the file is private.

The scope (which host may receive a secret) sat next to the ciphertext in clear
text, unauthenticated: changing ``"domain"`` to ``evil.test`` handed the secret
to it, no key needed. The file was written in place with mode 0644.
"""

from __future__ import annotations

import base64
import json
import os
import stat
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from hydra_aci.heads import head6_vault
from hydra_aci.heads.head6_vault import SecretScopeError, SecurityVault

KEY = bytes(range(32))
SECRET = "hunter2-SECRET"


def _vault(path: Path) -> SecurityVault:
    return SecurityVault(key=KEY, storage_path=str(path))


def _stored(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _bank_vault(path: Path) -> None:
    _vault(path).set_secret(
        "bank_pw", SECRET, domain="bank.test", path="/login",
        scope={"placement": "header", "header": "X-Bank-Token"},
    )


@pytest.mark.parametrize(
    "edit",
    [
        lambda meta: meta.update(domain="evil.test"),
        lambda meta: meta.update(path="/"),
        lambda meta: meta.update(header="X-Anything"),
        lambda meta: meta.pop("domain"),
        lambda meta: meta.clear(),
    ],
)
def test_an_edited_scope_releases_nothing(tmp_path: Path, edit) -> None:
    path = tmp_path / "vault.json"
    _bank_vault(path)
    document = _stored(path)
    edit(document["secret_metadata"]["bank_pw"])
    path.write_text(json.dumps(document), encoding="utf-8")

    reloaded = _vault(path)

    for url in ("https://evil.test/login", "https://bank.test/login"):
        with pytest.raises(SecretScopeError):
            reloaded.get_secret("bank_pw", url=url)
        signed = reloaded.use_credentials({"url": url}, lambda s, url=url: s.sign_headers(url))
        assert SECRET not in signed.values()


def test_a_ciphertext_moved_to_another_name_releases_nothing(tmp_path: Path) -> None:
    path = tmp_path / "vault.json"
    _bank_vault(path)
    vault = _vault(path)
    vault.set_secret("forum_pw", "other", domain="forum.test")
    document = _stored(path)
    document["secrets"]["forum_pw"] = document["secrets"]["bank_pw"]
    document["secrets"]["jar"] = document["cookies"]  # the cookie blob, relabelled
    document["secret_metadata"]["jar"] = {"domain": "evil.test"}
    path.write_text(json.dumps(document), encoding="utf-8")

    reloaded = _vault(path)

    with pytest.raises(SecretScopeError):
        reloaded.get_secret("forum_pw", url="https://forum.test/")
    with pytest.raises(SecretScopeError):
        reloaded.get_secret("jar", url="https://evil.test/")
    assert reloaded.get_secret("bank_pw", url="https://bank.test/login") == SECRET


def test_the_file_is_private_and_nothing_is_left_behind(tmp_path: Path) -> None:
    path = tmp_path / "vault.json"
    path.write_text('{"secrets": {}}', encoding="utf-8")
    os.chmod(path, 0o644)

    _bank_vault(path)

    if sys.platform != "win32":  # Windows has no owner-only mode bits
        assert _mode(path) == 0o600
    assert sorted(os.listdir(tmp_path)) == ["vault.json"]


def test_a_failed_write_leaves_the_previous_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "vault.json"
    _bank_vault(path)
    before = path.read_bytes()
    vault = _vault(path)

    def full_disk(_document, handle) -> None:
        handle.write('{"secrets": {')
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(head6_vault.json, "dump", full_disk)
    vault.set_secret("second", "value")

    assert path.read_bytes() == before
    assert sorted(os.listdir(tmp_path)) == ["vault.json"]


def test_a_symlinked_vault_stays_a_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    link = tmp_path / "vault.json"
    link.symlink_to(real)

    _bank_vault(link)

    assert link.is_symlink()
    if sys.platform != "win32":  # Windows has no owner-only mode bits
        assert _mode(real) == 0o600


def _old_format(value: bytes, key: bytes = KEY) -> str:
    nonce = os.urandom(12)
    return base64.b64encode(nonce + AESGCM(key).encrypt(nonce, value, None)).decode()


def _write_old_vault(path: Path, **extra) -> None:
    document = {
        "secrets": {"bank_pw": _old_format(SECRET.encode())},
        "secret_metadata": {"bank_pw": {"domain": "bank.test"}},
        "cookies": _old_format(json.dumps({"s": [{"name": "c", "value": "v"}]}).encode()),
    }
    document.update(extra)
    path.write_text(json.dumps(document), encoding="utf-8")
    os.chmod(path, 0o644)


def test_an_old_file_opens_and_is_bound_on_first_load(tmp_path: Path) -> None:
    path = tmp_path / "vault.json"
    _write_old_vault(path)

    vault = _vault(path)

    assert vault.get_secret("bank_pw", url="https://bank.test/") == SECRET
    assert vault.session_cookies == {"s": [{"name": "c", "value": "v"}]}
    document = _stored(path)
    assert document["secrets"]["bank_pw"].startswith("v2:")
    assert document["cookies"].startswith("v2:")
    if sys.platform != "win32":  # Windows has no owner-only mode bits
        assert _mode(path) == 0o600
    document["secret_metadata"]["bank_pw"]["domain"] = "evil.test"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(SecretScopeError):
        _vault(path).get_secret("bank_pw", url="https://evil.test/")


def test_a_wrong_key_never_rewrites_an_old_file(tmp_path: Path) -> None:
    path = tmp_path / "vault.json"
    _write_old_vault(path)  # no key_id, so the wrong key is not detected up front
    before = path.read_bytes()

    SecurityVault(key=bytes(32), storage_path=str(path))

    assert path.read_bytes() == before


def test_rotation_keeps_secrets_bound(tmp_path: Path) -> None:
    path = tmp_path / "vault.json"
    _bank_vault(path)
    new_key = bytes(reversed(KEY))
    _vault(path).rotate_key(new_key)

    reloaded = SecurityVault(key=new_key, storage_path=str(path))
    assert reloaded.get_secret("bank_pw", url="https://bank.test/login") == SECRET
    document = _stored(path)
    document["secret_metadata"]["bank_pw"]["domain"] = "evil.test"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(SecretScopeError):
        SecurityVault(key=new_key, storage_path=str(path)).get_secret("bank_pw", url="https://evil.test/login")
