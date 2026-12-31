"""The vault's key derivation and key identity (:mod:`hydra_aci.core.safety.keys`)."""


from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from hydra_aci.core.safety.keys import derive_key_from_passphrase as _derive_key_from_passphrase, derive_key_id as _derive_key_id

# Use a very small scrypt N in tests to avoid exceeding OpenSSL memory limits
# while still exercising the full code path.
_TEST_SCRYPT_N = 1 << 10  # 1024 — safe for CI/tests


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _raw_key() -> bytes:
    """Return a fresh random 256-bit AES key."""
    return AESGCM.generate_key(bit_length=256)


# KDF

class TestFromPassphrase:
    """scrypt derives a stable key from the passphrase and salt."""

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


# Key identity / versioning

class TestKeyIdentity:
    """key_id is a deterministic, non-secret tag stored in the vault file."""

    def test_key_id_is_deterministic(self):
        k = _raw_key()
        assert _derive_key_id(k) == _derive_key_id(k)

    def test_different_keys_different_ids(self):
        assert _derive_key_id(_raw_key()) != _derive_key_id(_raw_key())
