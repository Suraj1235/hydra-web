"""Tests for SecurityVault key-durability enforcement and cookie encryption.

Covers plan items P0-1 (stable key derivation / durable-key enforcement) and
P0-2 (encrypted cookie storage).
"""

import base64
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from hydra_aci.heads.head6_vault import (
    SecretExpiredError,
    SecretScopeError,
    SecurityVault,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_durable_key_b64() -> str:
    """Return a fresh base64-encoded 256-bit key suitable for HYDRA_VAULT_KEY."""
    raw = AESGCM.generate_key(bit_length=256)
    return base64.b64encode(raw).decode("utf-8")


# ---------------------------------------------------------------------------
# P0-1 — Key durability: no durable key + storage_path -> warn + in-memory only
# ---------------------------------------------------------------------------

class TestNoDurableKeyWithStoragePath:
    """When storage_path is given but no durable key exists the vault must NOT
    create a file and must emit a WARNING-level log message."""

    def test_no_file_created(self, tmp_path, monkeypatch, caplog):
        # Ensure env var is absent.
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        vault_file = tmp_path / "vault.json"

        with caplog.at_level(logging.WARNING, logger="hydra_aci.heads.head6"):
            SecurityVault(storage_path=str(vault_file))

        # File must NOT exist because the vault fell back to in-memory mode.
        assert not vault_file.exists(), (
            "Vault must not persist data when no durable key is available"
        )

    def test_warning_emitted(self, tmp_path, monkeypatch, caplog):
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        vault_file = tmp_path / "vault.json"

        with caplog.at_level(logging.WARNING, logger="hydra_aci.heads.head6"):
            SecurityVault(storage_path=str(vault_file))

        warning_msgs = [
            r.message for r in caplog.records if r.levelno >= logging.WARNING
        ]
        assert warning_msgs, "Expected at least one WARNING from SecurityVault"
        combined = " ".join(warning_msgs)
        assert "durable" in combined.lower() or "ephemeral" in combined.lower() or (
            "HYDRA_VAULT_KEY" in combined
        ), f"WARNING should mention key durability; got: {combined!r}"

    def test_storage_path_set_to_none(self, tmp_path, monkeypatch):
        """After init, self.storage_path must be None in no-durable-key mode."""
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        vault_file = tmp_path / "vault.json"
        vault = SecurityVault(storage_path=str(vault_file))
        assert vault.storage_path is None

    def test_in_memory_secrets_still_work(self, tmp_path, monkeypatch):
        """Even without persistence the vault must correctly encrypt/decrypt."""
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        vault_file = tmp_path / "vault.json"
        vault = SecurityVault(storage_path=str(vault_file))

        vault.set_secret("pw", "s3cr3t!")
        assert vault.get_secret("pw") == "s3cr3t!"

    def test_in_memory_cookies_still_work(self, tmp_path, monkeypatch):
        """In-memory cookie store works without persistence."""
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        vault_file = tmp_path / "vault.json"
        vault = SecurityVault(storage_path=str(vault_file))

        vault.session_cookies["sess1"] = [{"name": "tok", "value": "abc123"}]
        assert vault.session_cookies["sess1"][0]["value"] == "abc123"


# ---------------------------------------------------------------------------
# P0-1 — Key durability: durable key via env var -> persistence works
# ---------------------------------------------------------------------------

class TestDurableKeyViaEnvVar:
    """With HYDRA_VAULT_KEY set the vault must persist and reload correctly."""

    def test_secrets_round_trip(self, tmp_path, monkeypatch):
        key_b64 = _make_durable_key_b64()
        monkeypatch.setenv("HYDRA_VAULT_KEY", key_b64)
        vault_file = tmp_path / "vault.json"

        # Write
        v1 = SecurityVault(storage_path=str(vault_file))
        v1.set_secret("db_password", "hunter2")
        assert vault_file.exists()

        # Read back in a fresh instance (simulates process restart)
        v2 = SecurityVault(storage_path=str(vault_file))
        assert v2.get_secret("db_password") == "hunter2"

    def test_durable_key_via_constructor(self, tmp_path, monkeypatch):
        """Explicit key= arg (bytes) is also treated as durable."""
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        raw_key = AESGCM.generate_key(bit_length=256)
        vault_file = tmp_path / "vault.json"

        v1 = SecurityVault(key=raw_key, storage_path=str(vault_file))
        v1.set_secret("api_key", "tok_abc")
        assert vault_file.exists()

        v2 = SecurityVault(key=raw_key, storage_path=str(vault_file))
        assert v2.get_secret("api_key") == "tok_abc"


# ---------------------------------------------------------------------------
# P0-2 — Cookies encrypted at rest
# ---------------------------------------------------------------------------

class TestCookiesEncryptedAtRest:
    """Session cookies must be stored encrypted; a raw file read must not
    contain any plaintext cookie value."""

    def _make_vault_with_cookies(self, tmp_path, monkeypatch, cookie_value: str):
        key_b64 = _make_durable_key_b64()
        monkeypatch.setenv("HYDRA_VAULT_KEY", key_b64)
        vault_file = tmp_path / "vault.json"

        vault = SecurityVault(storage_path=str(vault_file))
        # Directly populate and save (isolate_cookies requires an async page object)
        vault.session_cookies["session_42"] = [
            {"name": "auth", "value": cookie_value}
        ]
        vault._save_to_disk()

        return vault_file, key_b64

    def test_raw_bytes_do_not_contain_cookie_value(self, tmp_path, monkeypatch):
        secret_cookie = "my_super_secret_session_token_xyz"
        vault_file, _ = self._make_vault_with_cookies(
            tmp_path, monkeypatch, secret_cookie
        )

        raw = vault_file.read_bytes()
        assert secret_cookie.encode() not in raw, (
            "Cookie value must NOT appear in plaintext inside the vault file"
        )

    def test_cookies_field_is_not_plain_json_object(self, tmp_path, monkeypatch):
        """The cookies field should be an encrypted string, not a JSON object."""
        secret_cookie = "another_secret_cookie_value"
        vault_file, _ = self._make_vault_with_cookies(
            tmp_path, monkeypatch, secret_cookie
        )

        with open(vault_file) as f:
            data = json.load(f)

        # Cookies must be stored as an encrypted string, not a dict/list.
        assert isinstance(data["cookies"], str), (
            "cookies field must be an encrypted string, not a plain JSON object"
        )

    def test_cookies_round_trip_with_restart(self, tmp_path, monkeypatch):
        """After save, a fresh vault instance decrypts cookies correctly."""
        key_b64 = _make_durable_key_b64()
        monkeypatch.setenv("HYDRA_VAULT_KEY", key_b64)
        vault_file = tmp_path / "vault.json"

        v1 = SecurityVault(storage_path=str(vault_file))
        v1.session_cookies["sess_abc"] = [{"name": "token", "value": "secret_tok_99"}]
        v1._save_to_disk()

        v2 = SecurityVault(storage_path=str(vault_file))
        assert "sess_abc" in v2.session_cookies
        assert v2.session_cookies["sess_abc"][0]["value"] == "secret_tok_99"

    def test_secrets_round_trip_alongside_cookies(self, tmp_path, monkeypatch):
        """Secrets and cookies both survive a save/reload cycle."""
        key_b64 = _make_durable_key_b64()
        monkeypatch.setenv("HYDRA_VAULT_KEY", key_b64)
        vault_file = tmp_path / "vault.json"

        v1 = SecurityVault(storage_path=str(vault_file))
        v1.set_secret("my_secret", "ultra_secret_value")
        v1.session_cookies["s1"] = [{"name": "c", "value": "cookie_val_123"}]
        v1._save_to_disk()

        v2 = SecurityVault(storage_path=str(vault_file))
        assert v2.get_secret("my_secret") == "ultra_secret_value"
        assert v2.session_cookies["s1"][0]["value"] == "cookie_val_123"

        # Raw file should not expose either plaintext value
        raw = vault_file.read_bytes()
        assert b"ultra_secret_value" not in raw
        assert b"cookie_val_123" not in raw


# ---------------------------------------------------------------------------
# Legacy plaintext cookie fallback
# ---------------------------------------------------------------------------

class TestLegacyCookieFallback:
    """Vault files written by older code stored cookies as plaintext JSON dicts.
    The loader must fall back gracefully and emit a WARNING."""

    def test_loads_legacy_plaintext_cookies_with_warning(
        self, tmp_path, monkeypatch, caplog
    ):
        key_b64 = _make_durable_key_b64()
        monkeypatch.setenv("HYDRA_VAULT_KEY", key_b64)
        vault_file = tmp_path / "vault.json"

        # Write a legacy-format file (cookies as a plain dict, not encrypted).
        legacy_data = {
            "secrets": {},
            "cookies": {"old_session": [{"name": "tok", "value": "legacy_val"}]},
        }
        vault_file.write_text(json.dumps(legacy_data), encoding="utf-8")

        with caplog.at_level(logging.WARNING, logger="hydra_aci.heads.head6"):
            vault = SecurityVault(storage_path=str(vault_file))

        # Cookies should have been loaded despite format mismatch.
        assert "old_session" in vault.session_cookies
        assert vault.session_cookies["old_session"][0]["value"] == "legacy_val"

        # A warning should have been emitted.
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert warnings, "Expected a WARNING when loading legacy plaintext cookies"


class TestSecretScopes:
    def test_scoped_secret_requires_matching_scope(self):
        vault = SecurityVault()
        vault.set_secret(
            "service_token",
            "tok_live_123",
            domain="example.com",
            path="/api",
            tool="lookup_user",
            session="session-a",
        )

        assert vault.get_secret(
            "service_token",
            url="https://api.example.com/api/users/42",
            tool="lookup_user",
            session="session-a",
        ) == "tok_live_123"

        with pytest.raises(SecretScopeError):
            vault.get_secret("service_token")
        with pytest.raises(SecretScopeError):
            vault.get_secret(
                "service_token",
                url="https://evil.example.net/api/users/42",
                tool="lookup_user",
                session="session-a",
            )
        with pytest.raises(SecretScopeError):
            vault.get_secret(
                "service_token",
                url="https://api.example.com/private/users/42",
                tool="lookup_user",
                session="session-a",
            )
        with pytest.raises(SecretScopeError):
            vault.get_secret(
                "service_token",
                url="https://api.example.com/api/users/42",
                tool="delete_user",
                session="session-a",
            )
        with pytest.raises(SecretScopeError):
            vault.get_secret(
                "service_token",
                url="https://api.example.com/api/users/42",
                tool="lookup_user",
                session="session-b",
            )

    def test_expired_secret_is_not_returned_and_can_be_pruned(self):
        vault = SecurityVault()
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        expires_at = now - timedelta(seconds=1)

        vault.set_secret("short_lived", "tok_old", expires_at=expires_at)

        with pytest.raises(SecretExpiredError):
            vault.get_secret("short_lived", now=now)

        assert vault.clear_expired_secrets(now=now) == ["short_lived"]
        with pytest.raises(KeyError):
            vault.get_secret("short_lived", now=now)

    def test_scope_metadata_survives_persistent_encrypted_reload(self, tmp_path, monkeypatch):
        raw_key = AESGCM.generate_key(bit_length=256)
        monkeypatch.delenv("HYDRA_VAULT_KEY", raising=False)
        storage = tmp_path / "vault.json"
        expires_at = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

        v1 = SecurityVault(key=raw_key, storage_path=str(storage))
        v1.set_secret(
            "api",
            "tok_scoped",
            domain="example.com",
            path="/v1",
            session="sess",
            expires_at=expires_at,
        )

        raw = storage.read_bytes()
        assert b"tok_scoped" not in raw

        v2 = SecurityVault(key=raw_key, storage_path=str(storage))
        assert v2.get_secret_metadata("api") == {
            "domain": "example.com",
            "path": "/v1",
            "session": "sess",
            "expires_at": "2026-01-01T12:00:00+00:00",
        }
        assert v2.get_secret(
            "api",
            url="https://example.com/v1/orders",
            session="sess",
            now=datetime(2025, 12, 31, tzinfo=timezone.utc),
        ) == "tok_scoped"


class TestAuthenticatedRequestSigner:
    def test_use_credentials_passes_signer_without_plaintext(self):
        vault = SecurityVault()
        vault.set_secret(
            "session_cookie",
            "sid=canary-session-secret",
            domain="example.com",
            scope={"placement": "cookie"},
        )
        vault.set_secret(
            "api_token",
            "Bearer canary-token-secret",
            domain="example.com",
            scope={"placement": "header", "header": "Authorization"},
        )

        seen = {}

        def callback(signer):
            seen["type"] = type(signer).__name__
            seen["repr"] = repr(signer)
            return signer.sign_headers("https://app.example.com/private")

        headers = vault.use_credentials(
            {"url": "https://app.example.com/private"},
            callback,
        )

        assert headers["Cookie"] == "sid=canary-session-secret"
        assert headers["Authorization"] == "Bearer canary-token-secret"
        assert seen["type"] == "RequestSigner"
        assert "canary-session-secret" not in seen["repr"]
        assert "canary-token-secret" not in seen["repr"]

    def test_h6_signer_scope_is_domain_locked(self):
        vault = SecurityVault()
        vault.set_secret(
            "session_cookie",
            "sid=canary-session-secret",
            domain="example.com",
            scope={"placement": "cookie"},
        )

        def callback(signer):
            with pytest.raises(SecretScopeError):
                signer.sign_headers("https://evil.example.net/private")
            return signer.sign_headers("https://example.com/private")

        headers = vault.use_credentials(
            {"url": "https://example.com/private"},
            callback,
        )

        assert headers["Cookie"] == "sid=canary-session-secret"

    def test_h6_signer_rejects_cross_domain_attach(self):
        vault = SecurityVault()
        vault.set_secret(
            "api_token",
            "Bearer canary-token-secret",
            domain="example.com",
            scope={"placement": "header", "header": "Authorization"},
        )

        signer = vault.use_credentials(
            {"url": "https://example.com/private"},
            lambda signer: signer,
        )

        with pytest.raises(SecretScopeError):
            signer.sign_headers("https://other.test/private")

    def test_h6_signer_ignores_unrelated_domain_credentials(self):
        vault = SecurityVault()
        vault.set_secret(
            "example_cookie",
            "sid=canary-session-secret",
            domain="example.com",
            scope={"placement": "cookie"},
        )
        vault.set_secret(
            "other_cookie",
            "sid=other-domain-secret",
            domain="other.test",
            scope={"placement": "cookie"},
        )

        headers = vault.use_credentials(
            {"url": "https://example.com/private"},
            lambda signer: signer.sign_headers("https://example.com/private"),
        )

        assert headers["Cookie"] == "sid=canary-session-secret"
        assert "other-domain-secret" not in repr(headers)
