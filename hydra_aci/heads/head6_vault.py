"""SecurityVault — AES-256-GCM secret store and session-cookie vault.

Key durability
--------------
A durable key is required whenever ``storage_path`` is provided.  A durable
key is one of:

  * the ``key`` constructor argument (caller-supplied bytes), or
  * the ``HYDRA_VAULT_KEY`` environment variable (base64-encoded 32-byte key),
  * a passphrase via :meth:`SecurityVault.from_passphrase` (scrypt-derived).

If neither source is available **and** ``storage_path`` is set, the vault
cannot safely persist data: a freshly generated ephemeral key would encrypt
data to disk that becomes permanently unreadable after the process exits.  In
that situation the vault logs a loud WARNING and falls back to in-memory-only
mode (``self.storage_path`` is set to ``None``).

When a durable key is present the vault encrypts both secrets and session
cookies (AES-256-GCM) before writing them to disk.  The raw on-disk file
therefore never contains plaintext secret values or plaintext cookie strings.

Scope binding
-------------
Each secret is encrypted with its name and scope (domain, path, tool, session,
placement, header, expiry) as associated data.  The scope is stored in clear
text, but editing it -- or moving a ciphertext to another name -- makes the
secret fail to decrypt, so the edit cannot release it to another host.  The
file is written atomically with mode 0600.  Files written before this binding
are upgraded in place the first time they load; older Hydra versions cannot
read an upgraded file.  Edits made to an old file before its upgrade cannot be
detected.

Key identity / versioning
--------------------------
A non-secret HMAC-SHA256 tag derived from the key is stored as ``key_id`` in
the vault file.  On load, if the stored ``key_id`` does not match the current
key a :class:`VaultKeyMismatchError` is raised immediately, rather than
producing a cryptic ``InvalidTag`` on the first ``get_secret`` call.

A ``key_version`` counter is also stored and incremented on every
:meth:`rotate_key` call, making audit logs and debugging easier.

Key rotation
------------
:meth:`rotate_key` re-encrypts every secret and the cookie blob under a new
key and atomically updates the vault file.

OS keychain integration (optional)
-----------------------------------
If the ``keyring`` third-party package is installed **and** the caller passes
``use_keychain=True``, the vault key is stored in / loaded from the OS
keychain.  The feature degrades gracefully to manual key management when
``keyring`` is not available.

Legacy load compatibility
--------------------------
Vault files written by older code stored cookies as plaintext JSON.  On load,
the vault first attempts to decrypt the cookie blob; if decryption fails it
falls back to interpreting the blob as plaintext JSON and emits a WARNING
so operators know to re-save with encryption enabled.
"""

import base64
import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
import logging
import secrets
import tempfile
from http import cookiejar as _cookiejar
from types import MappingProxyType
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Union
from urllib.parse import urlparse
from urllib.request import Request as _UrlRequest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# Optional keyring import — graceful degradation when not installed.
try:
    import keyring as _keyring_lib  # type: ignore
    _KEYRING_AVAILABLE = True
except ImportError:  # pragma: no cover
    _keyring_lib = None  # type: ignore
    _KEYRING_AVAILABLE = False

logger = logging.getLogger("hydra_aci.heads.head6")

# Keychain service name used when storing / loading keys.
_KEYCHAIN_SERVICE = "hydra_vault"

# scrypt parameters — RFC 7914 recommendation for interactive logins.
# The environment variable HYDRA_VAULT_SCRYPT_N (integer, must be a power of 2)
# can override N for testing or resource-constrained environments.
_SCRYPT_N_DEFAULT = 1 << 14   # 16384 — RFC 7914 minimum interactive value
_SCRYPT_N: int = int(os.environ.get("HYDRA_VAULT_SCRYPT_N", _SCRYPT_N_DEFAULT))
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32    # 256-bit key


class VaultKeyMismatchError(Exception):
    """Raised when the supplied key does not match the key-id stored in the
    vault file.  This prevents a confusing ``InvalidTag`` deep inside a
    ``get_secret`` call."""


class SecretScopeError(PermissionError):
    """Raised when a scoped secret is requested outside its allowed scope."""


class SecretIntegrityError(SecretScopeError):
    """The stored name or scope no longer matches what the secret was sealed with."""


class SecretExpiredError(SecretScopeError):
    """Raised when a secret is requested after its expiry time."""


class SecretInjectionUnavailableError(RuntimeError):
    """Raised by :meth:`SecurityVault.inject_secret` when no Head-5
    ``execute_injection``-capable camouflage instance is available.

    ``inject_secret`` fails closed in this situation: it never falls back to
    a raw ``element.evaluate`` DOM write of the plaintext secret value.
    Callers must supply a :class:`~hydra_aci.heads.head5_camouflage.BiometricCamouflage`
    (or duck-typed equivalent implementing ``execute_injection``) to inject a
    secret into a page.
    """


@dataclass(frozen=True)
class SecretHandle:
    """Opaque, non-secret reference to a secret held inside :class:`SecurityVault`.

    A ``SecretHandle`` is the only thing Head 6 hands to other heads (or to
    descriptors, logs, or traces) when a secret needs to be *referenced*
    without being *read*. It carries:

    * ``handle_id`` -- an opaque, unguessable token (see
      :meth:`SecurityVault.secret_handle`). It is meaningless outside the
      vault instance that minted it.
    * ``domain`` / ``field_role`` -- non-secret scope hints, safe to log or
      embed in a descriptor, describing *where* the secret is meant to be
      used, never *what* it is.

    The plaintext secret value is never a field on this dataclass. The only
    way to turn a handle back into plaintext is
    :meth:`SecurityVault.resolve_handle`, which is intended to be called by
    exactly one caller outside Head 6:
    :meth:`hydra_aci.heads.head5_camouflage.BiometricCamouflage.execute_injection`,
    immediately before typing the value, never before.
    """

    handle_id: str
    domain: Optional[str] = None
    field_role: Optional[str] = None


@dataclass(frozen=True)
class InjectionDescriptor:
    """The only shape :class:`SecurityVault` hands outward for a DOM write.

    Where a naive design might pass ``(selector, plaintext_value)`` across
    the Head 6 -> Head 5 boundary, ``InjectionDescriptor`` passes
    ``(selector_hint, handle_id, field_role)`` instead -- an opaque
    reference plus placement hints. No field on this dataclass can ever
    hold a secret value; resolving ``handle_id`` back to plaintext happens
    inside :meth:`BiometricCamouflage.execute_injection` via
    :meth:`SecurityVault.resolve_handle`, momentarily, immediately before
    typing.
    """

    handle_id: str
    selector_hint: str
    field_role: str = ""


class RequestSigner:
    """Domain-locked credential signer for authenticated structured requests.

    The signer is created by :meth:`SecurityVault.use_credentials` and keeps
    plaintext values inside Head 6. Callers may ask it to attach headers for a
    scoped URL or redact returned payloads, but should not receive raw secret
    values as standalone data.
    """

    def __init__(self, vault: "SecurityVault", scope: Dict[str, Any]):
        self._vault = vault
        self._scope = dict(scope or {})

    def __repr__(self) -> str:
        return (
            "RequestSigner("
            f"credential_count={self.redacted_metadata().get('credential_count', 0)}, "
            f"header_names={self.redacted_metadata().get('header_names', [])!r})"
        )

    def _scope_kwargs(self, url: Optional[str] = None) -> Dict[str, Any]:
        scope = dict(self._scope)
        if url is not None:
            scope["url"] = url
        return {
            "url": scope.get("url"),
            "domain": scope.get("domain"),
            "path": scope.get("path"),
            "tool": scope.get("tool"),
            "session": scope.get("session"),
        }

    def _credential_items(self, url: Optional[str] = None) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        kwargs = self._scope_kwargs(url)
        base_scope = self._vault._request_scope(**self._scope_kwargs())
        requested_scope = self._vault._request_scope(**kwargs)
        base_domain = base_scope.get("domain")
        requested_domain = requested_scope.get("domain")
        if base_domain and requested_domain and not self._vault._domain_matches(
            requested_domain,
            base_domain,
        ):
            raise SecretScopeError("RequestSigner cannot sign outside its domain scope.")
        base_path = base_scope.get("path")
        requested_path = requested_scope.get("path")
        if base_path and requested_path and not self._vault._path_matches(
            requested_path,
            base_path,
        ):
            raise SecretScopeError("RequestSigner cannot sign outside its path scope.")

        for key_name, metadata in list(self._vault.secret_metadata.items()):
            if key_name not in self._vault.store or not isinstance(metadata, dict):
                continue
            placement = str(metadata.get("placement") or "").lower()
            if placement not in {"cookie", "header"}:
                continue
            if not self._vault.is_secret_allowed(key_name, **kwargs):
                continue
            try:
                value = self._vault.get_secret(key_name, **kwargs)
            except SecretIntegrityError as exc:
                logger.warning("Head 6: %s", exc)
                continue
            items.append(
                {
                    "key_name": key_name,
                    "placement": placement,
                    "header": str(metadata.get("header") or "Authorization"),
                    "value": value,
                }
            )
        return items

    def sign_headers(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, str]:
        """Return headers with scoped credentials attached for *url*.

        Raises
        ------
        SecretScopeError
            If any matching credential is asked to sign outside its permitted
            domain/path/tool/session scope.
        """
        signed: Dict[str, str] = dict(headers or {})
        cookie_values: List[str] = []
        for item in self._credential_items(url):
            if item["placement"] == "cookie":
                cookie_values.append(str(item["value"]))
            elif item["placement"] == "header":
                signed[str(item["header"])] = str(item["value"])
        if cookie_values:
            existing = signed.get("Cookie")
            signed["Cookie"] = (
                f"{existing}; {'; '.join(cookie_values)}"
                if existing else "; ".join(cookie_values)
            )
        return signed

    def redacted_metadata(self) -> Dict[str, Any]:
        """Return credential metadata safe for SDK/MCP result surfaces."""
        header_names: List[str] = []
        count = 0
        try:
            items = self._credential_items()
        except SecretScopeError:
            items = []
        for item in items:
            count += 1
            if item["placement"] == "cookie":
                header_names.append("Cookie")
            elif item["placement"] == "header":
                header_names.append(str(item["header"]))
        return {
            "credential_count": count,
            "header_names": sorted(set(header_names)),
        }

    def _redaction_values(self) -> List[str]:
        values: List[str] = []
        try:
            items = self._credential_items()
        except SecretScopeError:
            items = []
        for item in items:
            raw = str(item.get("value") or "")
            if not raw:
                continue
            values.append(raw)
            if "=" in raw:
                values.append(raw.split("=", 1)[1])
            if raw.lower().startswith("bearer "):
                values.append(raw.split(" ", 1)[1])
            if raw.lower().startswith("basic "):
                values.append(raw.split(" ", 1)[1])
        return sorted(set(values), key=len, reverse=True)

    def redact(self, value: Any) -> Any:
        """Return *value* with signer-owned credential values redacted."""
        secrets_to_redact = self._redaction_values()

        def _redact(obj: Any) -> Any:
            if isinstance(obj, dict):
                return {k: _redact(v) for k, v in obj.items()}
            if isinstance(obj, list):
                return [_redact(v) for v in obj]
            if isinstance(obj, tuple):
                return tuple(_redact(v) for v in obj)
            if isinstance(obj, str):
                redacted = obj
                for secret_value in secrets_to_redact:
                    if secret_value:
                        redacted = redacted.replace(secret_value, "[REDACTED]")
                return redacted
            return obj

        return _redact(value)


#: Marks a ciphertext sealed with associated data. Base64 never contains ':', so
#: entries written before the binding are still recognised -- and stripping the
#: marker from a bound entry only makes it fail authentication.
_BOUND_PREFIX = "v2:"
_COOKIE_AAD = b'{"hydra_vault":2,"cookies":true}'


def _secret_aad(key_name: str, metadata: Any) -> bytes:
    """What a secret is sealed to: its name and its whole scope."""
    return json.dumps(
        {"hydra_vault": 2, "name": key_name, "scope": metadata or {}},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")


def _write_private_json(path: str, document: Dict[str, Any]) -> None:
    """Replace *path* atomically with *document*, readable by its owner only."""
    target = os.path.realpath(path)  # keep a symlinked vault a symlink
    directory = os.path.dirname(target)
    os.makedirs(directory, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".vault-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), 0o600)
            json.dump(document, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temporary)


def _derive_key_id(key: bytes) -> str:
    """Return a non-secret HMAC-SHA256 tag for ``key``.

    The tag uniquely identifies a key without revealing any key material.
    Using HMAC (keyed with the constant ``b"key_id"``) instead of a plain
    SHA256 prevents a rainbow-table lookup even though the tag is not secret.
    """
    tag = hmac.new(b"key_id", key, hashlib.sha256).digest()
    return base64.b64encode(tag).decode("ascii")


def _derive_key_from_passphrase(
    passphrase: str,
    salt: bytes,
    n: Optional[int] = None,
) -> bytes:
    """Derive a 32-byte AES key from *passphrase* using scrypt.

    Parameters
    ----------
    passphrase:
        The human-supplied passphrase.  Must be non-empty.
    salt:
        A random 32-byte salt (generated by the caller on first use and
        persisted alongside the vault file).
    n:
        scrypt N parameter (cost factor).  Defaults to the module-level
        ``_SCRYPT_N`` constant (overridable via ``HYDRA_VAULT_SCRYPT_N``).
        Callers may pass a lower value for testing.  Must be a power of 2.
    """
    if not passphrase:
        raise ValueError("Passphrase must be a non-empty string.")
    effective_n = n if n is not None else _SCRYPT_N
    return hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=salt,
        n=effective_n,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )


# Public names for the primitives ``core.safety.vault`` reuses.
derive_key_from_passphrase = _derive_key_from_passphrase
derive_key_id = _derive_key_id
write_private_json = _write_private_json


class SecurityVault:
    """AES-256-GCM secret store with encrypted cookie isolation.

    See module-level docstring for key durability semantics.
    """

    COOKIE_ISOLATION_ENABLED: bool = True

    # ------------------------------------------------------------------
    # Construction helpers
    # ------------------------------------------------------------------

    @classmethod
    def from_passphrase(
        cls,
        passphrase: str,
        *,
        salt: Optional[bytes] = None,
        salt_path: Optional[str] = None,
        storage_path: Optional[str] = None,
        use_keychain: bool = False,
        scrypt_n: Optional[int] = None,
    ) -> "SecurityVault":
        """Create (or load) a vault whose key is derived from *passphrase*.

        The 32-byte scrypt salt is persisted at *salt_path* (defaults to
        ``<storage_path>.salt`` when *storage_path* is given) so the key can
        be re-derived on subsequent calls.  The passphrase itself is NEVER
        written to disk.

        Parameters
        ----------
        passphrase:
            Human-readable secret.  Must have at least 8 characters to guard
            against trivially low-entropy inputs.
        salt:
            Optional existing salt (bytes).  When ``None`` a fresh 32-byte
            random salt is generated (first-time setup) or loaded from
            *salt_path*.
        salt_path:
            Where to persist the salt.  If ``None`` and *storage_path* is set,
            defaults to ``<storage_path>.salt``.
        storage_path:
            Forwarded to the :class:`SecurityVault` constructor.
        use_keychain:
            Forward to the constructor for OS-keychain integration.

        Returns
        -------
        SecurityVault
            A fully initialised vault instance.
        """
        if len(passphrase) < 8:
            raise ValueError(
                "Passphrase must be at least 8 characters to provide adequate "
                "entropy for the scrypt KDF."
            )

        # Resolve the salt file path.
        resolved_salt_path: Optional[str] = salt_path
        if resolved_salt_path is None and storage_path is not None:
            resolved_salt_path = storage_path + ".salt"

        if salt is None:
            # Try to load an existing salt from disk.
            if resolved_salt_path and os.path.exists(resolved_salt_path):
                with open(resolved_salt_path, "rb") as fh:
                    salt = fh.read()
                logger.info(
                    "Head 6: Loaded existing scrypt salt from %s", resolved_salt_path
                )
            else:
                # First-time setup — generate a fresh salt.
                salt = secrets.token_bytes(32)
                if resolved_salt_path:
                    os.makedirs(
                        os.path.dirname(os.path.abspath(resolved_salt_path)),
                        exist_ok=True,
                    )
                    with open(resolved_salt_path, "wb") as fh:
                        fh.write(salt)
                    logger.info(
                        "Head 6: Generated and persisted new scrypt salt to %s",
                        resolved_salt_path,
                    )

        derived_key = _derive_key_from_passphrase(passphrase, salt, n=scrypt_n)
        return cls(
            key=derived_key,
            storage_path=storage_path,
            use_keychain=use_keychain,
        )

    # ------------------------------------------------------------------
    # __init__
    # ------------------------------------------------------------------

    def __init__(
        self,
        key: Optional[Union[bytes, str]] = None,
        storage_path: Optional[str] = None,
        use_keychain: bool = False,
        keychain_account: Optional[str] = None,
    ):
        """Initialise the vault.

        Parameters
        ----------
        key:
            Optional 32-byte AES key.  When omitted the env var
            ``HYDRA_VAULT_KEY`` is checked.
        storage_path:
            Path to the JSON vault file.  Without a durable key the vault
            falls back to in-memory-only mode (``storage_path`` is set to
            ``None``).
        use_keychain:
            When ``True`` and the ``keyring`` package is installed, the vault
            key is stored in / loaded from the OS keychain.  The ``key``
            argument (if supplied) is stored to the keychain on first use.
        keychain_account:
            Account name used for the keychain entry.  Defaults to
            ``"default"`` when ``None``.
        """
        self._keychain_account = keychain_account or "default"

        # Resolve durable key from argument, keychain, or environment variable.
        durable_key: Optional[bytes] = self._resolve_key(
            explicit_key=key,
            use_keychain=use_keychain,
        )

        if durable_key is None and storage_path is not None:
            # No durable key available but persistent storage was requested.
            logger.warning(
                "Head 6: SecurityVault created with storage_path=%r but no "
                "durable key was provided (key arg is None and HYDRA_VAULT_KEY "
                "env var is unset).  Generating an ephemeral key would make "
                "persisted data unreadable after process exit.  Falling back "
                "to in-memory-only mode (storage_path is being ignored).  "
                "Set HYDRA_VAULT_KEY or pass a key= argument to enable "
                "persistent storage.",
                storage_path,
            )
            storage_path = None  # Disable persistence for this instance.

        # At this point we have a durable key *or* no storage path (in-memory).
        if durable_key is not None:
            self.key: bytes = durable_key
        else:
            # In-memory mode: ephemeral key is fine because nothing is persisted.
            self.key = AESGCM.generate_key(bit_length=256)

        self.storage_path = storage_path
        self.aesgcm = AESGCM(self.key)
        self.store: Dict[str, str] = {}
        self.secret_metadata: Dict[str, Dict[str, Any]] = {}
        self.session_cookies: Dict[str, Any] = {}
        # Opaque handle_id -> {"key_name", "domain", "field_role"}. The
        # authoritative scope record for :meth:`resolve_handle` -- deliberately
        # NOT derived from whatever a caller's ``SecretHandle`` instance claims,
        # so a hand-constructed ``SecretHandle`` can never spoof a wider scope
        # than the one it was minted with. In-memory only; handles do not
        # survive process restarts (callers must re-mint after reload).
        self._handles: Dict[str, Dict[str, Any]] = {}

        # Key identity & versioning — loaded (and validated) in _load_from_disk.
        self._key_id: str = _derive_key_id(self.key)
        self._key_version: int = 1

        self._load_from_disk()

    # ------------------------------------------------------------------
    # Key resolution helpers
    # ------------------------------------------------------------------

    def _resolve_key(
        self,
        explicit_key: Optional[Any],
        use_keychain: bool,
    ) -> Optional[bytes]:
        """Return the best available durable key or ``None``."""
        if explicit_key:
            if isinstance(explicit_key, str):
                explicit_key = base64.b64decode(explicit_key)
            # If keychain is enabled, persist the explicit key so future
            # instances can load it without the caller supplying it again.
            if use_keychain and not _KEYRING_AVAILABLE:
                logger.warning(
                    "Head 6: use_keychain=True but the 'keyring' package is "
                    "not installed.  Falling back to env-var / manual key "
                    "management.  Install 'keyring' to enable keychain support."
                )
            if use_keychain and _KEYRING_AVAILABLE:
                try:
                    existing = _keyring_lib.get_password(
                        _KEYCHAIN_SERVICE, self._keychain_account
                    )
                    if existing is None:
                        _keyring_lib.set_password(
                            _KEYCHAIN_SERVICE,
                            self._keychain_account,
                            base64.b64encode(explicit_key).decode("ascii"),
                        )
                        logger.info(
                            "Head 6: Stored vault key in OS keychain "
                            "(account=%r)", self._keychain_account
                        )
                except Exception as exc:  # pragma: no cover
                    logger.warning(
                        "Head 6: Failed to store key in OS keychain: %s", exc
                    )
            return explicit_key

        # Try OS keychain.
        if use_keychain:
            if not _KEYRING_AVAILABLE:
                logger.warning(
                    "Head 6: use_keychain=True but the 'keyring' package is "
                    "not installed.  Falling back to env-var / manual key "
                    "management.  Install 'keyring' to enable keychain support."
                )
            else:
                try:
                    stored_b64 = _keyring_lib.get_password(
                        _KEYCHAIN_SERVICE, self._keychain_account
                    )
                    if stored_b64:
                        key_bytes = base64.b64decode(stored_b64)
                        logger.info(
                            "Head 6: Loaded vault key from OS keychain "
                            "(account=%r)", self._keychain_account
                        )
                        return key_bytes
                except Exception as exc:  # pragma: no cover
                    logger.warning(
                        "Head 6: Failed to load key from OS keychain: %s", exc
                    )

        # Try environment variable.
        env_key = os.environ.get("HYDRA_VAULT_KEY")
        if env_key:
            return base64.b64decode(env_key)

        return None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _seal(self, plaintext: bytes, aad: bytes) -> str:
        nonce = os.urandom(12)
        ciphertext = self.aesgcm.encrypt(nonce, plaintext, aad)
        return _BOUND_PREFIX + base64.b64encode(nonce + ciphertext).decode("utf-8")

    def _unseal(self, payload: str, aad: bytes) -> bytes:
        """Decrypt a bound payload, or one written before binding existed."""
        bound = payload.startswith(_BOUND_PREFIX)
        raw = base64.b64decode(payload[len(_BOUND_PREFIX):] if bound else payload)
        return self.aesgcm.decrypt(raw[:12], raw[12:], aad if bound else None)

    def _encrypt_blob(self, data: Any) -> str:
        """Serialize *data* to JSON, encrypt it, and return a base64 string."""
        return self._seal(json.dumps(data).encode("utf-8"), _COOKIE_AAD)

    def _decrypt_blob(self, encoded: str) -> Any:
        """Decode and decrypt a blob produced by :meth:`_encrypt_blob`."""
        return json.loads(self._unseal(encoded, _COOKIE_AAD).decode("utf-8"))

    # ------------------------------------------------------------------
    # Disk I/O
    # ------------------------------------------------------------------

    def _load_from_disk(self):
        if self.storage_path and os.path.exists(self.storage_path):
            try:
                with open(self.storage_path, "r") as f:
                    data = json.load(f)
                if isinstance(data, dict) and "secrets" in data:
                    # Validate key identity before attempting any decryption.
                    stored_key_id = data.get("key_id")
                    if stored_key_id is not None and stored_key_id != self._key_id:
                        raise VaultKeyMismatchError(
                            f"The supplied key does not match the vault file at "
                            f"{self.storage_path!r}.  Stored key_id="
                            f"{stored_key_id!r}, current key_id={self._key_id!r}.  "
                            "Provide the correct key or use rotate_key() to "
                            "re-encrypt the vault."
                        )
                    # Load key_version if present.
                    self._key_version = data.get("key_version", 1)

                    self.store = data["secrets"]
                    metadata = data.get("secret_metadata", {})
                    self.secret_metadata = metadata if isinstance(metadata, dict) else {}
                    raw_cookies = data.get("cookies")
                    cookies_ok = True
                    if raw_cookies is not None:
                        cookies_ok = self._load_cookies_field(raw_cookies)
                else:
                    # Very old format: bare dict of secrets, no metadata.
                    self.store = data
                    self.secret_metadata = {}
                    raw_cookies, cookies_ok = None, True
                self._bind_old_entries(raw_cookies, cookies_ok)
            except VaultKeyMismatchError:
                raise
            except Exception as e:
                logger.error(
                    "Head 6: Failed to load vault from %s: %s",
                    self.storage_path,
                    e,
                )

    def _bind_old_entries(self, raw_cookies: Any, cookies_ok: bool) -> None:
        """Bind entries written without associated data to their scope and save.

        Only when every entry decrypts: rewriting after a failure (a wrong key
        on a file with no key_id) would stamp the wrong key onto the file.
        """
        old = [
            name for name, payload in self.store.items()
            if isinstance(payload, str) and not payload.startswith(_BOUND_PREFIX)
        ]
        old_cookies = isinstance(raw_cookies, str) and not raw_cookies.startswith(_BOUND_PREFIX)
        if not (old or old_cookies) or not cookies_ok:
            return
        failed = False
        for name in old:
            aad = _secret_aad(name, self.secret_metadata.get(name))
            try:
                self.store[name] = self._seal(self._unseal(self.store[name], aad), aad)
            except Exception as exc:  # noqa: BLE001 - leave the entry as it was
                logger.warning("Head 6: cannot upgrade secret %r (%s).", name, type(exc).__name__)
                failed = True
        if not failed:
            self._save_to_disk()
            logger.info("Head 6: bound stored secrets to their scope in %s", self.storage_path)

    def _load_cookies_field(self, raw_cookies: Any) -> bool:
        """Decode the cookies field from disk, handling both encrypted (new) and
        plaintext (legacy) formats. False when the field could not be read."""
        if isinstance(raw_cookies, str):
            # New format: encrypted blob (base64-encoded nonce+ciphertext).
            try:
                self.session_cookies = self._decrypt_blob(raw_cookies)
                return True
            except Exception as exc:
                logger.warning(
                    "Head 6: Failed to decrypt cookie blob (%s); attempting "
                    "legacy plaintext fallback.  Re-save the vault with a "
                    "durable key to silence this warning.",
                    exc,
                )
                # Fall through to plaintext interpretation below.

        # Legacy format: cookies stored as a plain JSON object / list.
        if isinstance(raw_cookies, dict):
            logger.warning(
                "Head 6: Loaded cookies from legacy plaintext format.  "
                "Cookies will be encrypted on next save."
            )
            self.session_cookies = raw_cookies
            return True
        logger.warning(
            "Head 6: Unrecognised cookie field format (%s); ignoring.",
            type(raw_cookies).__name__,
        )
        return False

    def _save_to_disk(self):
        if self.storage_path:
            try:
                _write_private_json(
                    self.storage_path,
                    {
                        "secrets": self.store,
                        "secret_metadata": self.secret_metadata,
                        "cookies": self._encrypt_blob(self.session_cookies),
                        "key_id": self._key_id,
                        "key_version": self._key_version,
                    },
                )
            except Exception as e:
                logger.error(
                    "Head 6: Failed to save vault to %s: %s",
                    self.storage_path,
                    e,
                )

    # ------------------------------------------------------------------
    # Public API — key rotation
    # ------------------------------------------------------------------

    def rotate_key(self, new_key: bytes) -> None:
        """Re-encrypt all secrets and cookies under *new_key*.

        After rotation the vault file (if any) is immediately updated so the
        new key is required on the next load.  The ``key_version`` counter is
        incremented.

        Parameters
        ----------
        new_key:
            A 32-byte AES-256 key.  Must differ from the current key (a
            :class:`ValueError` is raised otherwise to prevent no-op calls
            that might mask bugs).
        """
        if new_key == self.key:
            raise ValueError(
                "rotate_key() called with the same key — rotation is a no-op.  "
                "Supply a genuinely new key."
            )
        if len(new_key) != 32:
            raise ValueError(
                f"rotate_key() requires a 32-byte key; got {len(new_key)} bytes."
            )

        new_aesgcm = AESGCM(new_key)
        plaintexts: Dict[str, bytes] = {}
        for secret_name, payload in self.store.items():
            aad = _secret_aad(secret_name, self.secret_metadata.get(secret_name))
            try:
                plaintexts[secret_name] = self._unseal(payload, aad)
            except Exception as exc:
                raise RuntimeError(
                    f"rotate_key: failed to decrypt existing secret {secret_name!r}: "
                    f"{exc}"
                ) from exc

        # Swap in the new key material, then re-seal each secret under it.
        self.key = new_key
        self.aesgcm = new_aesgcm
        self._key_id = _derive_key_id(new_key)
        self._key_version += 1
        self.store = {
            name: self._seal(value, _secret_aad(name, self.secret_metadata.get(name)))
            for name, value in plaintexts.items()
        }

        # Persist immediately if we have a storage path.
        self._save_to_disk()
        logger.info(
            "Head 6: Key rotated — new key_id=%s, key_version=%d",
            self._key_id,
            self._key_version,
        )

    # ------------------------------------------------------------------
    # Public read-only properties (key metadata, no secrets exposed)
    # ------------------------------------------------------------------

    @property
    def key_id(self) -> str:
        """Non-secret identifier for the current encryption key."""
        return self._key_id

    @property
    def key_version(self) -> int:
        """Monotonically increasing rotation counter (starts at 1)."""
        return self._key_version

    # ------------------------------------------------------------------
    # OS Keychain helpers (public, for testing / tooling)
    # ------------------------------------------------------------------

    @staticmethod
    def keychain_available() -> bool:
        """Return ``True`` if the ``keyring`` package is importable."""
        return _KEYRING_AVAILABLE

    def store_key_in_keychain(self, account: Optional[str] = None) -> bool:
        """Persist the current key in the OS keychain.

        Returns ``True`` on success, ``False`` when ``keyring`` is unavailable.
        """
        if not _KEYRING_AVAILABLE:
            logger.warning(
                "Head 6: store_key_in_keychain() called but 'keyring' is not "
                "installed."
            )
            return False
        acct = account or self._keychain_account
        try:
            _keyring_lib.set_password(
                _KEYCHAIN_SERVICE,
                acct,
                base64.b64encode(self.key).decode("ascii"),
            )
            logger.info(
                "Head 6: Vault key stored in OS keychain (account=%r)", acct
            )
            return True
        except Exception as exc:  # pragma: no cover
            logger.warning(
                "Head 6: Failed to store key in OS keychain: %s", exc
            )
            return False

    def load_key_from_keychain(self, account: Optional[str] = None) -> Optional[bytes]:
        """Load a key from the OS keychain (does NOT replace the live key).

        Returns the raw key bytes or ``None`` when unavailable.
        """
        if not _KEYRING_AVAILABLE:
            return None
        acct = account or self._keychain_account
        try:
            stored_b64 = _keyring_lib.get_password(_KEYCHAIN_SERVICE, acct)
            if stored_b64:
                return base64.b64decode(stored_b64)
        except Exception as exc:  # pragma: no cover
            logger.warning(
                "Head 6: Failed to load key from OS keychain: %s", exc
            )
        return None

    # ------------------------------------------------------------------
    # Secret scope helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _coerce_utc_datetime(value: Any) -> datetime:
        if isinstance(value, datetime):
            dt = value
        elif isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
        elif isinstance(value, str):
            raw = value.strip()
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            dt = datetime.fromisoformat(raw)
        else:
            raise TypeError(f"Unsupported expiry value type: {type(value).__name__}")
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _normalize_domain(value: Any) -> str:
        raw = str(value).strip().lower().rstrip(".")
        if not raw:
            return ""
        parsed = urlparse(raw if "://" in raw else f"//{raw}")
        host = parsed.hostname or raw.split("/", 1)[0].split(":", 1)[0]
        return host.lower().rstrip(".")

    @staticmethod
    def _normalize_path(value: Any) -> str:
        raw = str(value or "/").strip() or "/"
        parsed = urlparse(raw)
        path = parsed.path if parsed.scheme or parsed.netloc else raw
        if not path.startswith("/"):
            path = "/" + path
        return path or "/"

    @classmethod
    def _domain_matches(cls, requested: str, allowed: str) -> bool:
        requested_domain = cls._normalize_domain(requested)
        allowed_domain = cls._normalize_domain(allowed)
        if not requested_domain or not allowed_domain:
            return False
        return requested_domain == allowed_domain or requested_domain.endswith(
            "." + allowed_domain
        )

    @classmethod
    def _path_matches(cls, requested: str, allowed: str) -> bool:
        requested_path = cls._normalize_path(requested)
        allowed_path = cls._normalize_path(allowed).rstrip("/") or "/"
        if allowed_path == "/":
            return True
        return requested_path == allowed_path or requested_path.startswith(
            allowed_path + "/"
        )

    @classmethod
    def _request_scope(
        cls,
        *,
        url: Optional[str] = None,
        domain: Optional[str] = None,
        path: Optional[str] = None,
        tool: Optional[str] = None,
        session: Optional[str] = None,
    ) -> Dict[str, str]:
        requested: Dict[str, str] = {}
        if url:
            parsed = urlparse(str(url))
            if parsed.hostname:
                requested["domain"] = parsed.hostname.lower().rstrip(".")
            requested["path"] = parsed.path or "/"
        if domain is not None:
            requested["domain"] = cls._normalize_domain(domain)
        if path is not None:
            requested["path"] = cls._normalize_path(path)
        if tool is not None:
            requested["tool"] = str(tool)
        if session is not None:
            requested["session"] = str(session)
        return requested

    @classmethod
    def _build_secret_metadata(
        cls,
        *,
        scope: Optional[Dict[str, Any]] = None,
        domain: Optional[str] = None,
        path: Optional[str] = None,
        tool: Optional[str] = None,
        session: Optional[str] = None,
        expires_at: Optional[Any] = None,
        ttl_seconds: Optional[float] = None,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        metadata: Dict[str, Any] = dict(scope or {})
        if domain is not None:
            metadata["domain"] = domain
        if path is not None:
            metadata["path"] = path
        if tool is not None:
            metadata["tool"] = tool
        if session is not None:
            metadata["session"] = session
        if expires_at is not None:
            metadata["expires_at"] = expires_at
        if ttl_seconds is not None:
            base = now or datetime.now(timezone.utc)
            metadata["expires_at"] = base + timedelta(seconds=float(ttl_seconds))

        cleaned: Dict[str, Any] = {}
        if metadata.get("domain") is not None:
            domain_value = cls._normalize_domain(metadata["domain"])
            if domain_value:
                cleaned["domain"] = domain_value
        if metadata.get("path") is not None:
            cleaned["path"] = cls._normalize_path(metadata["path"])
        if metadata.get("tool") is not None:
            cleaned["tool"] = str(metadata["tool"])
        if metadata.get("session") is not None:
            cleaned["session"] = str(metadata["session"])
        if metadata.get("placement") is not None:
            placement = str(metadata["placement"]).strip().lower()
            if placement in {"cookie", "header"}:
                cleaned["placement"] = placement
        if metadata.get("header") is not None:
            header = str(metadata["header"]).strip()
            if header:
                cleaned["header"] = header
        if metadata.get("expires_at") is not None:
            cleaned["expires_at"] = cls._coerce_utc_datetime(
                metadata["expires_at"]
            ).isoformat()
        return cleaned

    def _assert_secret_scope(
        self,
        key_name: str,
        *,
        url: Optional[str] = None,
        domain: Optional[str] = None,
        path: Optional[str] = None,
        tool: Optional[str] = None,
        session: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> None:
        metadata = self.secret_metadata.get(key_name) or {}
        expires_at = metadata.get("expires_at")
        if expires_at is not None:
            expiry = self._coerce_utc_datetime(expires_at)
            check_time = now or datetime.now(timezone.utc)
            if check_time.tzinfo is None:
                check_time = check_time.replace(tzinfo=timezone.utc)
            else:
                check_time = check_time.astimezone(timezone.utc)
            if check_time >= expiry:
                raise SecretExpiredError(f"Secret {key_name!r} has expired.")

        requested = self._request_scope(
            url=url,
            domain=domain,
            path=path,
            tool=tool,
            session=session,
        )
        for field in ("session", "tool"):
            allowed = metadata.get(field)
            if allowed is None:
                continue
            if requested.get(field) != str(allowed):
                raise SecretScopeError(
                    f"Secret {key_name!r} is not allowed for this {field}."
                )

        allowed_domain = metadata.get("domain")
        if allowed_domain is not None:
            requested_domain = requested.get("domain")
            if requested_domain is None or not self._domain_matches(
                requested_domain, str(allowed_domain)
            ):
                raise SecretScopeError(
                    f"Secret {key_name!r} is not allowed for this domain."
                )

        allowed_path = metadata.get("path")
        if allowed_path is not None:
            requested_path = requested.get("path")
            if requested_path is None or not self._path_matches(
                requested_path, str(allowed_path)
            ):
                raise SecretScopeError(
                    f"Secret {key_name!r} is not allowed for this path."
                )

    def is_secret_allowed(
        self,
        key_name: str,
        *,
        url: Optional[str] = None,
        domain: Optional[str] = None,
        path: Optional[str] = None,
        tool: Optional[str] = None,
        session: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> bool:
        """Return whether a secret can be used for the supplied scope."""
        if key_name not in self.store:
            return False
        try:
            self._assert_secret_scope(
                key_name,
                url=url,
                domain=domain,
                path=path,
                tool=tool,
                session=session,
                now=now,
            )
            return True
        except SecretScopeError:
            return False

    def get_secret_metadata(self, key_name: str) -> Dict[str, Any]:
        """Return redaction-safe scope metadata for *key_name*."""
        if key_name not in self.store:
            raise KeyError(f"Secret '{key_name}' not found in vault.")
        return dict(self.secret_metadata.get(key_name, {}))

    def clear_expired_secrets(
        self,
        *,
        now: Optional[datetime] = None,
    ) -> List[str]:
        """Remove expired secrets and return their key names."""
        check_time = now or datetime.now(timezone.utc)
        if check_time.tzinfo is None:
            check_time = check_time.replace(tzinfo=timezone.utc)
        else:
            check_time = check_time.astimezone(timezone.utc)

        removed: List[str] = []
        for key_name, metadata in list(self.secret_metadata.items()):
            expires_at = metadata.get("expires_at") if isinstance(metadata, dict) else None
            if expires_at is None:
                continue
            if check_time >= self._coerce_utc_datetime(expires_at):
                self.store.pop(key_name, None)
                self.secret_metadata.pop(key_name, None)
                removed.append(key_name)
        if removed:
            self._save_to_disk()
        return removed

    # ------------------------------------------------------------------
    # Public API — secrets
    # ------------------------------------------------------------------

    def set_secret(
        self,
        key_name: str,
        secret_value: str,
        *,
        scope: Optional[Dict[str, Any]] = None,
        domain: Optional[str] = None,
        path: Optional[str] = None,
        tool: Optional[str] = None,
        session: Optional[str] = None,
        expires_at: Optional[Any] = None,
        ttl_seconds: Optional[float] = None,
        now: Optional[datetime] = None,
    ):
        """Encrypts and stores a secret in the vault."""
        logger.info("Head 6: Storing and encrypting secret for '%s'", key_name)
        metadata = self._build_secret_metadata(
            scope=scope,
            domain=domain,
            path=path,
            tool=tool,
            session=session,
            expires_at=expires_at,
            ttl_seconds=ttl_seconds,
            now=now,
        )
        self.store[key_name] = self._seal(
            secret_value.encode("utf-8"), _secret_aad(key_name, metadata)
        )
        if metadata:
            self.secret_metadata[key_name] = metadata
        else:
            self.secret_metadata.pop(key_name, None)
        self._save_to_disk()

    def get_secret(
        self,
        key_name: str,
        *,
        url: Optional[str] = None,
        domain: Optional[str] = None,
        path: Optional[str] = None,
        tool: Optional[str] = None,
        session: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> str:
        """Decrypts and returns a secret from the vault."""
        if key_name not in self.store:
            raise KeyError(f"Secret '{key_name}' not found in vault.")
        self._assert_secret_scope(
            key_name,
            url=url,
            domain=domain,
            path=path,
            tool=tool,
            session=session,
            now=now,
        )

        try:
            decrypted = self._unseal(
                self.store[key_name],
                _secret_aad(key_name, self.secret_metadata.get(key_name)),
            )
        except InvalidTag as exc:
            raise SecretIntegrityError(
                f"Secret {key_name!r} does not match its stored name and scope; "
                "the vault file was changed outside Hydra. Store the secret again."
            ) from exc
        return decrypted.decode("utf-8")

    async def use_secret_async(
        self,
        key_name: str,
        callback: Callable[[str], Awaitable[Any]],
        **scope: Any,
    ) -> Any:
        """Use one scoped plaintext secret inside a bounded async callback.

        This is the H6 boundary for protocols that require a credential in a
        request body rather than a signable header (for example CAPTCHA
        provider ``clientKey`` fields). The value is never returned, logged,
        or placed in a descriptor; only the callback result crosses H6.
        """
        secret_value = self.get_secret(key_name, **scope)
        try:
            return await callback(secret_value)
        finally:
            del secret_value

    async def use_transient_secret_bundle_async(
        self,
        values: Mapping[str, bytearray],
        user_agent: Optional[bytearray],
        callback: Callable[[Mapping[str, str], Optional[str]], Awaitable[Any]],
    ) -> Any:
        """Consume provider output inside H6 and invalidate it after one callback.

        Challenge responses are credentials too: tokens and session-bound
        cookies must never become orchestration data. The backing bytearrays
        are zeroed even when the browser mutation fails or is cancelled, and
        the callback's mapping becomes empty as soon as the callback returns.
        """
        plaintext = {
            str(name): bytes(value).decode("utf-8")
            for name, value in values.items()
        }
        plaintext_user_agent = (
            bytes(user_agent).decode("utf-8") if user_agent is not None else None
        )
        try:
            return await callback(
                MappingProxyType(plaintext),
                plaintext_user_agent,
            )
        finally:
            for value in values.values():
                for index in range(len(value)):
                    value[index] = 0
            if user_agent is not None:
                for index in range(len(user_agent)):
                    user_agent[index] = 0
            for name in list(plaintext):
                plaintext[name] = ""
            plaintext.clear()
            plaintext_user_agent = None

    def use_credentials(
        self,
        scope: Dict[str, Any],
        callback: Callable[[RequestSigner], Any],
    ) -> Any:
        """Run *callback* with a scoped :class:`RequestSigner`.

        Parameters
        ----------
        scope:
            Scope dict containing any of ``url``, ``domain``, ``path``,
            ``tool``, or ``session``. Credentials outside this scope are not
            attached, and attempts to sign another domain/path raise
            :class:`SecretScopeError`.
        callback:
            Callable that receives a signer. The callback should call signer
            methods such as ``sign_headers`` rather than requesting plaintext
            secret values.

        Returns
        -------
        Any
            The callback return value.

        Raises
        ------
        TypeError
            If *callback* is not callable.
        SecretScopeError
            Propagated when the signer is asked to attach credentials outside
            their permitted scope.

        Example
        -------
        >>> vault.use_credentials({"url": "https://example.com/api"}, lambda s: s.sign_headers("https://example.com/api"))
        {'Authorization': 'Bearer ...'}
        """
        if not callable(callback):
            raise TypeError("callback must be callable")
        signer = RequestSigner(self, scope or {})
        return callback(signer)

    def secret_handle(
        self,
        key_name: str,
        *,
        domain: Optional[str] = None,
        field_role: Optional[str] = None,
        path: Optional[str] = None,
        tool: Optional[str] = None,
        session: Optional[str] = None,
    ) -> SecretHandle:
        """Mint an opaque :class:`SecretHandle` referencing a stored secret.

        The returned handle carries only an unguessable ``handle_id`` plus
        the non-secret ``domain``/``field_role`` hints supplied here -- never
        the secret's plaintext value, and never the raw ``key_name``. It is
        safe to embed in an :class:`InjectionDescriptor`, a log line, or a
        trace.

        Args:
            key_name: The vault key (as passed to :meth:`set_secret`) the
                handle should reference.
            domain: Optional non-secret scope hint describing where the
                secret is meant to be used.
            field_role: Optional non-secret scope hint (e.g. ``"password"``).
            path: Optional additional scope context (not exposed on the
                returned dataclass) recorded so :meth:`resolve_handle` can
                re-assert the *same* path scope :meth:`get_secret` would --
                used internally by :meth:`inject_secret` so routing a secret
                through a handle never weakens existing scope enforcement.
            tool: Optional additional scope context, see *path*.
            session: Optional additional scope context, see *path*.

        Returns:
            A frozen :class:`SecretHandle`.

        Raises:
            KeyError: If *key_name* is not present in the vault.
        """
        if key_name not in self.store:
            raise KeyError(f"Secret '{key_name}' not found in vault.")
        handle_id = secrets.token_urlsafe(24)
        self._handles[handle_id] = {
            "key_name": key_name,
            "domain": domain,
            "field_role": field_role,
            "path": path,
            "tool": tool,
            "session": session,
        }
        return SecretHandle(handle_id=handle_id, domain=domain, field_role=field_role)

    def resolve_handle(self, handle: SecretHandle) -> str:
        """Resolve *handle* to its plaintext secret value.

        Internal, Head-6-only: this is the single place a :class:`SecretHandle`
        is ever turned back into plaintext. The intended (and only sanctioned)
        caller outside this module is
        :meth:`hydra_aci.heads.head5_camouflage.BiometricCamouflage.execute_injection`,
        which must resolve, type, and discard the value within one call --
        never log it, return it, or store it beyond local scope.

        Note that the handle's own ``domain``/``field_role`` fields are
        informational hints only; scope enforcement uses the authoritative
        record captured in this vault instance at :meth:`secret_handle` mint
        time (including any ``path``/``tool``/``session`` context supplied to
        :meth:`secret_handle`, even though those are not exposed on the
        dataclass itself), so a hand-constructed ``SecretHandle`` cannot
        widen its own scope.

        Args:
            handle: A :class:`SecretHandle` previously returned by
                :meth:`secret_handle` on this vault instance.

        Returns:
            The plaintext secret value.

        Raises:
            TypeError: If *handle* is not a :class:`SecretHandle`.
            KeyError: If *handle* is unknown to this vault instance (never
                minted here, or the vault was recreated since it was minted).
        """
        if not isinstance(handle, SecretHandle):
            raise TypeError("resolve_handle requires a SecretHandle")
        record = self._handles.get(handle.handle_id)
        if record is None:
            raise KeyError("Unknown or expired secret handle.")
        return self.get_secret(
            record["key_name"],
            domain=record.get("domain"),
            path=record.get("path"),
            tool=record.get("tool"),
            session=record.get("session"),
        )

    async def inject_secret(
        self,
        page,
        selector: str,
        key_name: str,
        camouflage=None,
        *,
        session_id: Optional[str] = None,
        url: Optional[str] = None,
        domain: Optional[str] = None,
        path: Optional[str] = None,
        tool: Optional[str] = None,
    ):
        """Injects a secret into a DOM element exclusively through Head 5.

        This method never touches the DOM itself, and it never hands a
        plaintext secret value to anything outside this vault. Instead it:

        1. Validates the requested scope (domain/path/tool/session/expiry)
           -- exactly the checks :meth:`get_secret` would perform -- without
           decrypting the value yet.
        2. Mints a short-lived :class:`SecretHandle` (carrying the same
           domain/path/tool/session scope context, so routing through the
           handle can never see *more* than :meth:`get_secret` would allow)
           and wraps it in an :class:`InjectionDescriptor` -- an opaque
           ``handle_id`` plus a selector hint. Neither can ever hold the
           plaintext value.
        3. Delegates the actual DOM write to
           ``camouflage.execute_injection(page, descriptor, self)``. That is
           the *only* place the plaintext secret is ever resolved (via
           :meth:`resolve_handle`), and it lives only for the duration of
           that one call, typed via ``human_type(..., is_secret=True)``.

        If *camouflage* is ``None`` or does not implement
        ``execute_injection``, this method fails closed by raising
        :class:`SecretInjectionUnavailableError` -- it never falls back to a
        raw ``element.evaluate`` DOM write of the plaintext secret.

        Raises
        ------
        KeyError
            If *key_name* is not present in the vault.
        SecretScopeError
            If the requested scope does not match the secret's stored scope.
        SecretExpiredError
            If the secret has expired.
        SecretInjectionUnavailableError
            If no Head-5 ``execute_injection``-capable camouflage is
            supplied.
        """
        if camouflage is None or not callable(
            getattr(camouflage, "execute_injection", None)
        ):
            raise SecretInjectionUnavailableError(
                "SecurityVault.inject_secret requires a Head-5 camouflage "
                "instance implementing execute_injection(); refusing to "
                "fall back to a raw plaintext DOM write."
            )

        logger.info(
            "Head 6: Delegating secret injection to Head 5 for element: %s",
            selector,
        )

        if key_name not in self.store:
            raise KeyError(f"Secret '{key_name}' not found in vault.")

        page_url = url
        if page_url is None:
            page_url = getattr(page, "url", None)

        # Validate scope up front (same checks get_secret performs) without
        # decrypting -- the plaintext is only ever resolved inside Head 5's
        # execute_injection, immediately before typing.
        self._assert_secret_scope(
            key_name,
            url=page_url,
            domain=domain,
            path=path,
            tool=tool,
            session=session_id,
        )

        handle = self.secret_handle(
            key_name,
            domain=domain,
            path=path,
            tool=tool,
            session=session_id,
        )
        descriptor = InjectionDescriptor(
            handle_id=handle.handle_id,
            selector_hint=selector,
            field_role="",
        )
        try:
            await camouflage.execute_injection(page, descriptor, self)
            logger.info("Head 6: Securely injected secret for '%s' via Head 5.", key_name)
        finally:
            # Single-use handle -- discard once the injection attempt (success
            # or failure) has completed.
            self._handles.pop(handle.handle_id, None)

    # ------------------------------------------------------------------
    # Public API — cookie isolation
    # ------------------------------------------------------------------

    # -- Cookie scoping -------------------------------------------------
    #
    # A browser context is shared across every domain a run touches, so its
    # cookie jar is a MIXTURE. Anything Head 6 hands out for replay against
    # ONE origin therefore has to be narrowed to the cookies that origin is
    # actually entitled to -- otherwise site A is shown site B's session.
    #
    # The matching rules are delegated to `http.cookiejar` rather than
    # hand-rolled. It implements domain-match, path-match, `Secure` and
    # expiry once and correctly, including the distinctions a hand-rolled
    # matcher reliably gets wrong (`example.com` vs `notexample.com` vs
    # `.example.com`, and host-only vs domain cookies).
    #
    # WHAT IS AND IS NOT IMPLEMENTED, explicitly:
    #   * domain-match (host-only and leading-dot forms)  -- stdlib
    #   * path-match                                       -- stdlib
    #   * `Secure` (withheld from a non-https URL)         -- stdlib
    #   * expiry                                           -- stdlib
    #   * NOT the public-suffix list. `http.cookiejar` has no PSL, so a
    #     cookie the browser already accepted for `.co.uk` would still be
    #     matched here. That is a *set-time* defence the browser has already
    #     applied before these cookies exist; this is a *send-time* filter
    #     and does not weaken it.
    #   * NOT `SameSite`. It governs whether a BROWSER attaches a cookie to
    #     a cross-site request; these are first-party server-side replays
    #     with no initiating site, so there is no correct value to enforce
    #     and inventing one would drop working session cookies.
    #   * NOT `HttpOnly`. It keeps a cookie away from page JavaScript, not
    #     away from an HTTP request -- an HttpOnly cookie belongs in a
    #     Cookie header. Withholding it would break exactly the session
    #     cookies this path exists to replay.

    @staticmethod
    def _cookiejar_host(domain: Any, fallback_host: str) -> tuple:
        """Return ``(domain, domain_specified)`` in ``http.cookiejar`` terms."""
        raw = str(domain or "").strip().lower().rstrip(".")
        if not raw:
            # No domain attribute at all: an unscoped cookie belongs to the
            # host that would receive it. Hand-built cookie dicts (test
            # doubles, callers composing a jar by hand) omit this key, and
            # they must not silently vanish.
            raw = fallback_host
            specified = False
        else:
            specified = raw.startswith(".")
        host = raw.lstrip(".")
        if not host:
            return "", False
        if ":" in host:
            # IPv6 literal. `http.cookiejar.request_host` keeps the brackets
            # (it strips only a trailing ":port"), while `urlparse().hostname`
            # drops them -- so normalise to the bracketed form or the two
            # sides never compare equal. An address is always host-only.
            host = host if host.startswith("[") else f"[{host}]"
            specified = False
        # `http.cookiejar.eff_request_host` appends ".local" to a dotless
        # request host, so bare "localhost" becomes "localhost.local". The
        # cookie side has to be munged identically or every loopback cookie
        # -- including this repo's own refapp -- would be dropped. Hosts that
        # already contain a dot (including bare IPs) are untouched.
        if "." not in host:
            host += ".local"
        return ("." + host if specified else host), specified

    @classmethod
    def _as_cookiejar_cookie(cls, cookie: Dict[str, Any], fallback_host: str):
        """Model one Playwright-shaped cookie dict as a stdlib cookie."""
        name = str(cookie.get("name", "")).strip()
        if not name:
            return None
        domain, domain_specified = cls._cookiejar_host(
            cookie.get("domain"), fallback_host
        )
        if not domain:
            return None
        path = str(cookie.get("path") or "/").strip() or "/"
        if not path.startswith("/"):
            path = "/" + path
        expires = cookie.get("expires")
        try:
            expires = int(float(expires)) if expires is not None else None
        except (TypeError, ValueError):
            expires = None
        if expires is not None and expires < 0:
            expires = None  # Playwright spells "session cookie" as -1.
        return _cookiejar.Cookie(
            version=0,
            name=name,
            value=str(cookie.get("value", "")),
            port=None,
            port_specified=False,
            domain=domain,
            domain_specified=domain_specified,
            domain_initial_dot=domain_specified,
            path=path,
            path_specified=True,
            secure=bool(cookie.get("secure", False)),
            expires=expires,
            discard=expires is None,
            comment=None,
            comment_url=None,
            rest={},
        )

    @classmethod
    def _cookie_applies_to_url(
        cls, cookie: Dict[str, Any], url: str, fallback_host: str
    ) -> bool:
        """True when a compliant client would send *cookie* to *url*."""
        jar_cookie = cls._as_cookiejar_cookie(cookie, fallback_host)
        if jar_cookie is None:
            return False
        # One jar per cookie, so the answer is per-cookie rather than a
        # composed header that duplicate names would make ambiguous. The
        # policy is built per call: `add_cookie_header` stamps `_now` onto
        # it, so a shared instance would be mutable state across sessions.
        # `DomainStrictNonDomain` is what makes a host-only cookie -- the
        # form Playwright returns WITHOUT a leading dot -- refuse to travel
        # to a subdomain.
        jar = _cookiejar.CookieJar(
            policy=_cookiejar.DefaultCookiePolicy(
                strict_ns_domain=_cookiejar.DefaultCookiePolicy.DomainStrictNonDomain
            )
        )
        jar.set_cookie(jar_cookie)
        request = _UrlRequest(url)
        jar.add_cookie_header(request)
        return bool(request.get_header("Cookie"))

    @classmethod
    def _cookies_applicable_to_url(
        cls, cookies: Any, url: Any
    ) -> Optional[List[Dict[str, Any]]]:
        """The subset of *cookies* a compliant client would send to *url*.

        Returns ``None`` -- distinct from an empty list -- when *url* is not
        an http(s) URL and no scoping decision can honestly be made. Callers
        decide what an unscopeable URL means for them; it is never silently
        treated as "everything applies".
        """
        try:
            parsed = urlparse(str(url or ""))
        except Exception:
            return None
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        host = parsed.hostname.lower()

        applicable: List[Dict[str, Any]] = []
        for cookie in cookies or []:
            if not isinstance(cookie, dict):
                continue
            try:
                applies = cls._cookie_applies_to_url(cookie, str(url), host)
            except Exception as exc:
                # A cookie that cannot be modelled cannot be shown to be in
                # scope, so it is withheld. Name only -- never the value.
                logger.debug(
                    "Head 6: Withholding unmodellable cookie %r: %s",
                    str(cookie.get("name", ""))[:64],
                    exc,
                )
                continue
            if applies:
                applicable.append(cookie)
        return applicable

    async def isolate_cookies(
        self,
        page,
        session_id: str,
        *,
        url: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Capture the session's cookies; return only those in scope for *url*.

        TWO different jars, deliberately:

        * ``self.session_cookies[session_id]`` keeps the FULL context jar,
          because :meth:`restore_cookies` puts it back into a browser context
          it came from. That is not a disclosure, and a federated login's
          identity-provider cookies live on another registrable domain by
          design -- narrowing what is restored would log the session out.
        * The RETURN value is scoped to *url* (defaulting to the page's own
          URL), because that is what LEAVES Head 6.
          ``auth.sessions._promote_cookies_to_signer`` joins it into a single
          ``Cookie`` header and vaults it against ONE domain, so every cookie
          in it is a cookie that domain is about to be shown.

        When no usable URL is available the unscoped jar is returned with a
        warning rather than an empty list: an empty jar would be
        indistinguishable from a clean logout, and silence is the one
        outcome worse than the leak.
        """
        logger.info("Head 6: Isolating cookies for session '%s'", session_id)
        cookies = await page.context.cookies()
        self.session_cookies[session_id] = cookies

        scope_url = url if url is not None else getattr(page, "url", None)
        applicable = self._cookies_applicable_to_url(cookies, scope_url)
        if applicable is None:
            logger.warning(
                "Head 6: No usable http(s) URL to scope session '%s' cookies "
                "against; returning the whole context jar unscoped. Pass "
                "url= to scope it.",
                session_id,
            )
            return cookies

        total = len(cookies or [])
        if len(applicable) != total:
            logger.info(
                "Head 6: Scoped session '%s' cookies to its own origin "
                "(%d of %d apply).",
                session_id,
                len(applicable),
                total,
            )
        return applicable

    @staticmethod
    def _sanitize_cookie_part(value: Any) -> str:
        return str(value).replace("\r", "").replace("\n", "")

    async def cookie_header_for_url(
        self,
        page,
        url: str,
        *,
        session_id: Optional[str] = None,
    ) -> str:
        """Return a Cookie header for cookies Playwright would send to *url*.

        Cookie values stay inside Head 6 and the executor boundary. Callers get
        only the final HTTP header string; no values are logged or surfaced to
        tool schemas/traces.

        The ``urls`` argument asks the browser to filter, but the result is
        re-filtered here regardless. Two paths reach this code with an
        UNFILTERED jar: the ``TypeError`` fallback below, and any context
        whose ``cookies()`` accepts a URL and ignores it. Composing that jar
        into one header hands every domain's cookies to a single origin, so
        the scoping is enforced on this side rather than trusted from the
        driver.
        """
        logger.info("Head 6: Preparing browser cookies for direct API replay")
        try:
            cookies = await page.context.cookies(url)
        except TypeError:
            cookies = await page.context.cookies()
        except Exception as exc:
            logger.debug("Head 6: Could not read browser cookies for API replay: %s", exc)
            return ""

        if session_id:
            self.session_cookies[session_id] = cookies

        applicable = self._cookies_applicable_to_url(cookies, url)
        if applicable is None:
            # Fail CLOSED here, unlike `isolate_cookies`: a header is a thing
            # about to be SENT. An unauthenticated request fails visibly; a
            # header composed for a URL we cannot scope leaks silently.
            logger.warning(
                "Head 6: Refusing to compose a Cookie header for a "
                "non-http(s) URL (scheme %r).",
                urlparse(str(url or "")).scheme,
            )
            return ""

        pairs: List[str] = []
        for cookie in applicable:
            name = self._sanitize_cookie_part(cookie.get("name", "")).strip()
            if not name:
                continue
            value = self._sanitize_cookie_part(cookie.get("value", ""))
            pairs.append(f"{name}={value}")
        return "; ".join(pairs)

    async def restore_cookies(self, page, session_id: str) -> bool:
        if session_id not in self.session_cookies:
            logger.warning(
                "Head 6: No cookies found for session '%s'", session_id
            )
            return False
        cookies = self.session_cookies[session_id]
        await page.context.add_cookies(cookies)
        logger.info("Head 6: Restored cookies for session '%s'", session_id)
        return True

    def clear_session_cookies(self, session_id: str):
        if session_id in self.session_cookies:
            del self.session_cookies[session_id]
            logger.info("Head 6: Cleared cookies for session '%s'", session_id)
