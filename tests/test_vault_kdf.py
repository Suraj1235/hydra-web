"""Tests for SecurityVault KDF, key-identity/versioning, key-rotation, and
optional OS keychain integration.

These tests cover the four new P6 capabilities added in the
``vault-kdf-keychain`` iteration:

1. scrypt-based passphrase KDF via ``SecurityVault.from_passphrase``
2. Key identity / key_version stored in the vault file, with mismatch detection
3. ``rotate_key()`` — re-encryption of all secrets and cookies under a new key
4. Optional OS keychain integration (guarded by the ``keyring`` package)
"""

import base64
import json
import logging
import os

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from hydra_aci.heads.head6_vault import (
    SecurityVault,
    VaultKeyMismatchError,
    _derive_key_from_passphrase,
    _derive_key_id,
)

# Use a very small scrypt N in tests to avoid exceeding OpenSSL memory limits
# while still exercising the full code path.
_TEST_SCRYPT_N = 1 << 10  # 1024 — safe for CI/tests


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _raw_key() -> bytes:
    """Return a fresh random 256-bit AES key."""
    return AESGCM.generate_key(bit_length=256)


# ===========================================================================
# 1.  KDF — SecurityVault.from_passphrase
# ===========================================================================

class TestFromPassphrase:
    """from_passphrase derives a stable key via scrypt and persists the salt."""

    def test_returns_vault_instance(self, tmp_path):
        v = SecurityVault.from_passphrase(
            "correct-horse-battery-staple",
            storage_path=str(tmp_path / "vault.json"),
            scrypt_n=_TEST_SCRYPT_N,
        )
        assert isinstance(v, SecurityVault)

    def test_deterministic_key_same_passphrase_salt(self):
        """Same passphrase + salt must always yield the same key."""
        import secrets as _secrets
        salt = _secrets.token_bytes(32)
        k1 = _derive_key_from_passphrase("mysecret!!", salt, n=_TEST_SCRYPT_N)
        k2 = _derive_key_from_passphrase("mysecret!!", salt, n=_TEST_SCRYPT_N)
        assert k1 == k2

    def test_different_salt_different_key(self):
        """Different salt must produce a different key."""
        import secrets as _secrets
        salt1 = _secrets.token_bytes(32)
        salt2 = _secrets.token_bytes(32)
        k1 = _derive_key_from_passphrase("same-pass-42", salt1, n=_TEST_SCRYPT_N)
        k2 = _derive_key_from_passphrase("same-pass-42", salt2, n=_TEST_SCRYPT_N)
        assert k1 != k2

    def test_different_passphrase_different_key(self):
        import secrets as _secrets
        salt = _secrets.token_bytes(32)
        k1 = _derive_key_from_passphrase("passA_!!", salt, n=_TEST_SCRYPT_N)
        k2 = _derive_key_from_passphrase("passB_!!", salt, n=_TEST_SCRYPT_N)
        assert k1 != k2

    def test_derived_key_is_32_bytes(self):
        import secrets as _secrets
        salt = _secrets.token_bytes(32)
        k = _derive_key_from_passphrase("long-enough-pass", salt, n=_TEST_SCRYPT_N)
        assert len(k) == 32

    def test_salt_persisted_automatically(self, tmp_path):
        """from_passphrase must write a salt file so re-derivation is possible."""
        storage = tmp_path / "vault.json"
        SecurityVault.from_passphrase(
            "strong-pass-123",
            storage_path=str(storage),
            scrypt_n=_TEST_SCRYPT_N,
        )
        salt_path = str(storage) + ".salt"
        assert os.path.exists(salt_path), "Salt file must be created automatically"
        salt_bytes = open(salt_path, "rb").read()
        assert len(salt_bytes) == 32, "Salt must be 32 bytes"

    def test_reload_with_same_passphrase(self, tmp_path):
        """A vault created with a passphrase must be loadable again with the
        same passphrase (key is re-derived from the persisted salt)."""
        storage = tmp_path / "vault.json"
        passphrase = "correct-horse-battery-staple"

        v1 = SecurityVault.from_passphrase(
            passphrase, storage_path=str(storage), scrypt_n=_TEST_SCRYPT_N
        )
        v1.set_secret("api_key", "top_secret_value")

        # Re-derive key from same passphrase; salt is loaded from disk.
        v2 = SecurityVault.from_passphrase(
            passphrase, storage_path=str(storage), scrypt_n=_TEST_SCRYPT_N
        )
        assert v2.get_secret("api_key") == "top_secret_value"

    def test_wrong_passphrase_raises_mismatch(self, tmp_path):
        """Loading with the wrong passphrase must raise VaultKeyMismatchError."""
        storage = tmp_path / "vault.json"
        v1 = SecurityVault.from_passphrase(
            "the-real-passphrase-99",
            storage_path=str(storage),
            scrypt_n=_TEST_SCRYPT_N,
        )
        v1.set_secret("tok", "abc")

        with pytest.raises(VaultKeyMismatchError):
            SecurityVault.from_passphrase(
                "wrong-passphrase-99",
                storage_path=str(storage),
                scrypt_n=_TEST_SCRYPT_N,
            )

    def test_short_passphrase_raises_value_error(self):
        """Passphrase shorter than 8 chars is rejected as low-entropy."""
        with pytest.raises(ValueError, match="8 characters"):
            SecurityVault.from_passphrase("short")

    def test_empty_passphrase_raises_value_error(self):
        """Empty passphrase is rejected."""
        with pytest.raises(ValueError):
            SecurityVault.from_passphrase("")

    def test_explicit_salt_not_overwritten(self, tmp_path):
        """When salt= is supplied explicitly, that salt is used."""
        import secrets as _secrets
        storage = tmp_path / "vault.json"
        custom_salt = _secrets.token_bytes(32)

        v = SecurityVault.from_passphrase(
            "explicit-salt-pass",
            salt=custom_salt,
            storage_path=str(storage),
            scrypt_n=_TEST_SCRYPT_N,
        )
        assert isinstance(v, SecurityVault)
        # The derived key must match manual derivation with the same salt.
        expected_key = _derive_key_from_passphrase(
            "explicit-salt-pass", custom_salt, n=_TEST_SCRYPT_N
        )
        assert v.key == expected_key

    def test_custom_salt_path(self, tmp_path):
        """A caller-supplied salt_path must be honoured."""
        storage = tmp_path / "vault.json"
        custom_salt_file = tmp_path / "my_custom.salt"

        SecurityVault.from_passphrase(
            "custom-path-pass",
            storage_path=str(storage),
            salt_path=str(custom_salt_file),
            scrypt_n=_TEST_SCRYPT_N,
        )
        assert custom_salt_file.exists()

    def test_passphrase_vault_secrets_and_cookies(self, tmp_path):
        """A passphrase vault must support the full set_secret / get_secret API."""
        storage = tmp_path / "vault.json"
        v = SecurityVault.from_passphrase(
            "working-vault-pass",
            storage_path=str(storage),
            scrypt_n=_TEST_SCRYPT_N,
        )
        v.set_secret("db_pass", "super_secret_db")
        assert v.get_secret("db_pass") == "super_secret_db"

    def test_passphrase_not_stored_on_disk(self, tmp_path):
        """The passphrase itself must NEVER appear in any written file."""
        storage = tmp_path / "vault.json"
        passphrase = "ultra-unique-passphrase-xyzzy"

        v = SecurityVault.from_passphrase(
            passphrase, storage_path=str(storage), scrypt_n=_TEST_SCRYPT_N
        )
        v.set_secret("s", "val")

        for fpath in [str(storage), str(storage) + ".salt"]:
            if os.path.exists(fpath):
                content = open(fpath, "rb").read()
                assert passphrase.encode() not in content, (
                    f"Passphrase must not appear in {fpath}"
                )


# ===========================================================================
# 2.  Key identity / versioning
# ===========================================================================

class TestKeyIdentity:
    """key_id is a deterministic, non-secret tag stored in the vault file."""

    def test_key_id_is_deterministic(self):
        k = _raw_key()
        assert _derive_key_id(k) == _derive_key_id(k)

    def test_different_keys_different_ids(self):
        assert _derive_key_id(_raw_key()) != _derive_key_id(_raw_key())

    def test_key_id_persisted_in_vault_file(self, tmp_path, monkeypatch):
        raw_key = _raw_key()
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        storage = tmp_path / "vault.json"

        v = SecurityVault(key=raw_key, storage_path=str(storage))
        v.set_secret("x", "y")

        with open(storage) as fh:
            data = json.load(fh)

        assert "key_id" in data, "key_id must be written to the vault file"
        assert data["key_id"] == v.key_id

    def test_key_version_starts_at_1(self, tmp_path, monkeypatch):
        raw_key = _raw_key()
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        storage = tmp_path / "vault.json"
        v = SecurityVault(key=raw_key, storage_path=str(storage))
        assert v.key_version == 1

    def test_key_version_persisted(self, tmp_path, monkeypatch):
        raw_key = _raw_key()
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        storage = tmp_path / "vault.json"
        v = SecurityVault(key=raw_key, storage_path=str(storage))
        v.set_secret("k", "v")

        with open(storage) as fh:
            data = json.load(fh)

        assert "key_version" in data
        assert data["key_version"] == 1

    def test_wrong_key_raises_vault_key_mismatch(self, tmp_path, monkeypatch):
        """Loading a vault file with a different key must raise
        VaultKeyMismatchError immediately — not a cryptic InvalidTag."""
        real_key = _raw_key()
        wrong_key = _raw_key()
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        storage = tmp_path / "vault.json"

        v1 = SecurityVault(key=real_key, storage_path=str(storage))
        v1.set_secret("secret_name", "secret_value")

        with pytest.raises(VaultKeyMismatchError) as exc_info:
            SecurityVault(key=wrong_key, storage_path=str(storage))

        # Error message must be informative.
        msg = str(exc_info.value)
        assert "key_id" in msg.lower() or "key" in msg.lower()

    def test_key_id_not_secret(self, tmp_path, monkeypatch):
        """key_id must NOT embed raw key bytes (it is safe to store in the
        vault file)."""
        raw_key = _raw_key()
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        storage = tmp_path / "vault.json"
        v = SecurityVault(key=raw_key, storage_path=str(storage))
        v.set_secret("a", "b")

        raw_file = storage.read_bytes()
        # The raw key bytes must not appear verbatim in the file.
        assert raw_key not in raw_file

    def test_key_id_property_accessible(self, monkeypatch):
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        v = SecurityVault(key=_raw_key())
        assert isinstance(v.key_id, str)
        assert len(v.key_id) > 0

    def test_key_version_property_accessible(self, monkeypatch):
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        v = SecurityVault(key=_raw_key())
        assert v.key_version == 1

    def test_vault_file_without_key_id_still_loads(self, tmp_path, monkeypatch):
        """Old vault files without a key_id field must still load (no mismatch
        error) for backward compatibility."""
        raw_key = _raw_key()
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        storage = tmp_path / "vault.json"

        # Write a legacy-style file with no key_id.
        v0 = SecurityVault(key=raw_key, storage_path=str(storage))
        v0.set_secret("leg", "legacy_val")

        # Manually strip key_id from the file.
        with open(storage) as fh:
            data = json.load(fh)
        data.pop("key_id", None)
        with open(storage, "w") as fh:
            json.dump(data, fh)

        # Should load without raising.
        v_loaded = SecurityVault(key=raw_key, storage_path=str(storage))
        assert v_loaded.get_secret("leg") == "legacy_val"


# ===========================================================================
# 3.  Key rotation
# ===========================================================================

class TestKeyRotation:
    """rotate_key() re-encrypts everything and bumps key_version."""

    def test_rotate_key_basic(self, monkeypatch):
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        old_key = _raw_key()
        new_key = _raw_key()

        v = SecurityVault(key=old_key)
        v.set_secret("pw", "my_password")
        v.rotate_key(new_key)

        # Secrets must be readable with the new key.
        assert v.get_secret("pw") == "my_password"

    def test_rotate_key_bumps_version(self, monkeypatch):
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        v = SecurityVault(key=_raw_key())
        assert v.key_version == 1
        v.rotate_key(_raw_key())
        assert v.key_version == 2
        v.rotate_key(_raw_key())
        assert v.key_version == 3

    def test_rotate_key_updates_key_id(self, monkeypatch):
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        old_key = _raw_key()
        new_key = _raw_key()
        v = SecurityVault(key=old_key)
        old_id = v.key_id
        v.rotate_key(new_key)
        assert v.key_id != old_id
        assert v.key_id == _derive_key_id(new_key)

    def test_rotate_key_persists_to_disk(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        old_key = _raw_key()
        new_key = _raw_key()
        storage = tmp_path / "vault.json"

        v = SecurityVault(key=old_key, storage_path=str(storage))
        v.set_secret("db", "pass123")
        v.rotate_key(new_key)

        # Load with the new key — must succeed.
        v2 = SecurityVault(key=new_key, storage_path=str(storage))
        assert v2.get_secret("db") == "pass123"
        assert v2.key_version == 2

    def test_rotate_old_key_no_longer_works(self, tmp_path, monkeypatch):
        """After rotation the old key must fail on reload."""
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        old_key = _raw_key()
        new_key = _raw_key()
        storage = tmp_path / "vault.json"

        v = SecurityVault(key=old_key, storage_path=str(storage))
        v.set_secret("x", "val")
        v.rotate_key(new_key)

        with pytest.raises(VaultKeyMismatchError):
            SecurityVault(key=old_key, storage_path=str(storage))

    def test_rotate_multiple_secrets(self, monkeypatch):
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        v = SecurityVault(key=_raw_key())
        secrets_map = {
            "alpha": "value_alpha",
            "beta": "value_beta",
            "gamma": "value_gamma",
        }
        for k, val in secrets_map.items():
            v.set_secret(k, val)

        v.rotate_key(_raw_key())

        for k, expected in secrets_map.items():
            assert v.get_secret(k) == expected, f"Secret {k!r} corrupted after rotation"

    def test_rotate_same_key_raises(self, monkeypatch):
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        k = _raw_key()
        v = SecurityVault(key=k)
        with pytest.raises(ValueError, match="same key"):
            v.rotate_key(k)

    def test_rotate_wrong_length_raises(self, monkeypatch):
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        v = SecurityVault(key=_raw_key())
        with pytest.raises(ValueError, match="32-byte"):
            v.rotate_key(b"tooshort")

    def test_rotate_empty_vault(self, monkeypatch):
        """Rotation must succeed even with no secrets stored."""
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        v = SecurityVault(key=_raw_key())
        v.rotate_key(_raw_key())  # Should not raise.
        assert v.key_version == 2

    def test_rotate_key_ciphertext_changed(self, monkeypatch):
        """After rotation the ciphertext stored for each secret must differ
        (new nonce + new key)."""
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        v = SecurityVault(key=_raw_key())
        v.set_secret("s", "plaintext")
        old_ct = v.store["s"]
        v.rotate_key(_raw_key())
        new_ct = v.store["s"]
        assert old_ct != new_ct


# ===========================================================================
# 4.  OS Keychain (optional, guarded by keyring availability)
# ===========================================================================

class TestKeychainIntegration:
    """Keychain integration degrades gracefully when keyring is absent."""

    def test_keychain_available_returns_bool(self):
        result = SecurityVault.keychain_available()
        assert isinstance(result, bool)

    def test_store_key_in_keychain_no_keyring(self, monkeypatch):
        """When keyring is absent, store_key_in_keychain() returns False."""
        import hydra_aci.heads.head6_vault as _mod
        monkeypatch.setattr(_mod, "_KEYRING_AVAILABLE", False)
        monkeypatch.setattr(_mod, "_keyring_lib", None)
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)

        v = SecurityVault(key=_raw_key())
        result = v.store_key_in_keychain()
        assert result is False

    def test_load_key_from_keychain_no_keyring(self, monkeypatch):
        """When keyring is absent, load_key_from_keychain() returns None."""
        import hydra_aci.heads.head6_vault as _mod
        monkeypatch.setattr(_mod, "_KEYRING_AVAILABLE", False)
        monkeypatch.setattr(_mod, "_keyring_lib", None)
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)

        v = SecurityVault(key=_raw_key())
        result = v.load_key_from_keychain()
        assert result is None

    def test_use_keychain_false_no_keyring_needed(self, monkeypatch):
        """use_keychain=False must work without keyring installed."""
        import hydra_aci.heads.head6_vault as _mod
        monkeypatch.setattr(_mod, "_KEYRING_AVAILABLE", False)
        monkeypatch.setattr(_mod, "_keyring_lib", None)
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)

        v = SecurityVault(key=_raw_key(), use_keychain=False)
        v.set_secret("k", "v")
        assert v.get_secret("k") == "v"

    def test_use_keychain_true_no_keyring_warns(self, monkeypatch, caplog):
        """use_keychain=True with no keyring installed must log a warning and
        fall through to env-var key resolution."""
        import hydra_aci.heads.head6_vault as _mod
        monkeypatch.setattr(_mod, "_KEYRING_AVAILABLE", False)
        monkeypatch.setattr(_mod, "_keyring_lib", None)
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)

        with caplog.at_level(logging.WARNING, logger="hydra_aci.heads.head6"):
            SecurityVault(key=_raw_key(), use_keychain=True)

        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert warnings, "Expected a warning when keyring is unavailable"

    def test_keychain_with_mock_keyring(self, monkeypatch):
        """Simulate keyring available: store and load round-trip via mock."""
        import hydra_aci.heads.head6_vault as _mod

        keystore: dict = {}

        class MockKeyring:
            @staticmethod
            def get_password(service, account):
                return keystore.get((service, account))

            @staticmethod
            def set_password(service, account, value):
                keystore[(service, account)] = value

        monkeypatch.setattr(_mod, "_KEYRING_AVAILABLE", True)
        monkeypatch.setattr(_mod, "_keyring_lib", MockKeyring)
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)

        raw_key = _raw_key()
        v = SecurityVault(key=raw_key)
        ok = v.store_key_in_keychain(account="test_acct")
        assert ok is True

        loaded = v.load_key_from_keychain(account="test_acct")
        assert loaded == raw_key

    def test_use_keychain_true_with_mock_keyring_loads_key(
        self, monkeypatch, tmp_path
    ):
        """With a mock keyring, the vault resolves its key from the keychain
        when no explicit key is given."""
        import hydra_aci.heads.head6_vault as _mod

        keystore: dict = {}

        class MockKeyring:
            @staticmethod
            def get_password(service, account):
                return keystore.get((service, account))

            @staticmethod
            def set_password(service, account, value):
                keystore[(service, account)] = value

        monkeypatch.setattr(_mod, "_KEYRING_AVAILABLE", True)
        monkeypatch.setattr(_mod, "_keyring_lib", MockKeyring)
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)

        raw_key = _raw_key()
        storage = tmp_path / "vault.json"

        # First instance: supply key explicitly; it is persisted to keychain.
        v1 = SecurityVault(
            key=raw_key,
            storage_path=str(storage),
            use_keychain=True,
            keychain_account="vault_test",
        )
        v1.set_secret("api", "token_xyz")

        # Second instance: no explicit key; resolved from keychain.
        v2 = SecurityVault(
            storage_path=str(storage),
            use_keychain=True,
            keychain_account="vault_test",
        )
        assert v2.get_secret("api") == "token_xyz"


# ===========================================================================
# 5.  Backward compatibility — all original public methods still work
# ===========================================================================

class TestBackwardCompatibility:
    """Verify that all pre-existing public methods continue to work unchanged."""

    def test_constructor_no_args(self, monkeypatch):
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        v = SecurityVault()
        # Ephemeral in-memory vault must work.
        v.set_secret("foo", "bar")
        assert v.get_secret("foo") == "bar"

    def test_set_get_secret(self, monkeypatch):
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        v = SecurityVault(key=_raw_key())
        v.set_secret("k1", "value_one")
        assert v.get_secret("k1") == "value_one"

    def test_get_secret_missing_raises_key_error(self, monkeypatch):
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        v = SecurityVault(key=_raw_key())
        with pytest.raises(KeyError):
            v.get_secret("nonexistent")

    def test_cookie_isolation_methods_still_accessible(self, monkeypatch):
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        v = SecurityVault(key=_raw_key())
        # Verify the methods exist and are callable (async methods tested sync-style).
        assert callable(v.isolate_cookies)
        assert callable(v.restore_cookies)
        assert callable(v.clear_session_cookies)

    def test_clear_session_cookies(self, monkeypatch):
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        v = SecurityVault(key=_raw_key())
        v.session_cookies["sess"] = [{"name": "tok", "value": "abc"}]
        v.clear_session_cookies("sess")
        assert "sess" not in v.session_cookies

    def test_no_durable_key_in_memory_mode(self, tmp_path, monkeypatch):
        """Existing behaviour: no durable key + storage_path => in-memory only."""
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        vault_file = tmp_path / "vault.json"
        v = SecurityVault(storage_path=str(vault_file))
        assert v.storage_path is None
        assert not vault_file.exists()

    def test_durable_key_via_env_var_still_works(self, tmp_path, monkeypatch):
        raw_key = _raw_key()
        monkeypatch.setenv("HYDRA_VAULT_KEY", base64.b64encode(raw_key).decode())
        storage = tmp_path / "vault.json"

        v1 = SecurityVault(storage_path=str(storage))
        v1.set_secret("env_secret", "env_value")

        v2 = SecurityVault(storage_path=str(storage))
        assert v2.get_secret("env_secret") == "env_value"

    def test_cookie_isolation_enabled_class_attr(self):
        assert SecurityVault.COOKIE_ISOLATION_ENABLED is True
