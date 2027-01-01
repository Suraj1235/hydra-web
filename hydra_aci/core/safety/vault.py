"""Secrets behind handles (§16.3; SAF-24 to SAF-35, SAF-60, SAF-94).

Why: the model and the plan see ``secret:name``, never a value; a value exists
only inside the call that uses it, and only for the exact host, purpose, identity
and time it was stored for (AES-256-GCM; key derivation and 0600 writes in
:mod:`.keys`). A vault file that cannot be read is an error, never an empty vault.

Without a durable key (argument, ``HYDRA_VAULT_KEY``, passphrase or OS keychain
through ``keyring`` when installed) the vault keeps secrets in memory, writes
nothing and says so (:attr:`Vault.persistent`, :attr:`Vault.note`).
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import secrets
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr

from ..ports import Clock
from ..schema import IdentityMode
from ..schema.secrets import _CARD_CANDIDATE, _CARD_NUMBER, _VALUE_PATTERNS, _luhn
from .keys import derive_key_from_passphrase, derive_key_id, write_private_json
from .urls import UnsafeUrl, parse_url

__all__ = ["SecretRefused", "Vault", "VaultCorrupt", "VaultKeyMismatch", "protect_goal"]

HANDLE_PREFIX = "secret:"
_NAME = re.compile(r"^[A-Za-z0-9_./-]{1,200}$")
_HEADER = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_FORMAT = "hydra-vault"
_KEYCHAIN_SERVICE = "hydra-core-vault"
_SCOPE_KEYS = frozenset({"domain", "purposes", "identity", "origin", "path_prefix", "header", "scheme", "expires_at"})


class SecretRefused(PermissionError):
    """Unknown handle, wrong host, purpose or identity, or expired."""


class VaultKeyMismatch(RuntimeError):
    """The file was written with another key; nothing is read or written."""


class VaultCorrupt(RuntimeError):
    """The file cannot be read; it is left untouched."""


def _host(value: str) -> str:
    return value.strip().lower().rstrip(".")


def _keychain_key(account: str) -> bytes | None:
    try:
        import keyring  # type: ignore[import-not-found,unused-ignore]
    except ImportError:
        return None
    try:
        stored = keyring.get_password(_KEYCHAIN_SERVICE, account)
        if stored is None:
            stored = base64.b64encode(AESGCM.generate_key(bit_length=256)).decode("ascii")
            keyring.set_password(_KEYCHAIN_SERVICE, account, stored)
        return base64.b64decode(stored)
    except Exception:  # noqa: BLE001 - a broken keychain means no durable key, said in the note
        return None


class Vault:
    """:class:`hydra_aci.core.ports.SecretVault`, plus HTTP credentials for egress."""

    def __init__(self, path: str | os.PathLike[str] | None = None, *, key: bytes | None = None,
                 clock: Clock | None = None) -> None:
        if key is not None and len(key) != 32:
            raise ValueError("a vault key is exactly 32 bytes")
        self._path = os.fspath(path) if path is not None and key is not None else None
        self._clock: Any = clock
        self._key = key or AESGCM.generate_key(bit_length=256)
        self.note = "" if self._path else (
            "no durable key: secrets are kept in memory and will not survive a restart"
            if key is None else "no vault file: secrets are kept in memory only")
        self._version = 1
        self._entries: dict[str, dict[str, Any]] = {}
        if self._path and os.path.exists(self._path):
            self._load()

    @classmethod
    def open(cls, path: str | os.PathLike[str], *, key: bytes | None = None, passphrase: str | None = None,
             use_keychain: bool = True, clock: Clock | None = None) -> Vault:
        """The persistent vault at ``path`` with the first durable key available."""

        path = os.fspath(path)
        if key is None and os.environ.get("HYDRA_VAULT_KEY"):
            key = base64.b64decode(os.environ["HYDRA_VAULT_KEY"])
        if key is None and passphrase is not None:
            salt_path = path + ".salt"
            if os.path.exists(salt_path):
                with open(salt_path, "rb") as handle:
                    salt = handle.read()
            else:
                salt = secrets.token_bytes(32)
                os.makedirs(os.path.dirname(os.path.abspath(salt_path)), exist_ok=True)
                descriptor = os.open(salt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(salt)
            key = derive_key_from_passphrase(passphrase, salt)
        if key is None and use_keychain:
            key = _keychain_key(os.path.abspath(path))
        return cls(path, key=key, clock=clock)

    @property
    def persistent(self) -> bool:
        return self._path is not None

    @property
    def key_id(self) -> str:
        return derive_key_id(self._key)

    def __repr__(self) -> str:
        return f"Vault(entries={len(self._entries)}, persistent={self.persistent})"

    # --- storage --------------------------------------------------------------

    def _aad(self, name: str, scope: dict[str, Any]) -> bytes:
        return json.dumps({"vault": 1, "name": name, "scope": scope}, sort_keys=True, separators=(",", ":")).encode()

    def _seal(self, name: str, scope: dict[str, Any], value: str) -> str:
        nonce = os.urandom(12)
        sealed = AESGCM(self._key).encrypt(nonce, value.encode("utf-8"), self._aad(name, scope))
        return base64.b64encode(nonce + sealed).decode("ascii")

    def _unseal(self, name: str, entry: dict[str, Any]) -> str:
        try:
            raw = base64.b64decode(entry["sealed"], validate=True)
            return AESGCM(self._key).decrypt(raw[:12], raw[12:], self._aad(name, entry["scope"])).decode("utf-8")
        except (InvalidTag, binascii.Error, KeyError, ValueError) as error:
            raise SecretRefused(f"{HANDLE_PREFIX}{name} does not match its stored scope; store it again") from error

    def _load(self) -> None:
        assert self._path is not None
        try:
            with open(self._path, encoding="utf-8") as handle:
                data = json.load(handle)
            if data["format"] != _FORMAT or data["version"] != 1:
                raise ValueError("unknown format")
            stored_id, entries, version = data["key_id"], data["entries"], int(data["key_version"])
            if not isinstance(entries, dict) or not all(
                    isinstance(e, dict) and isinstance(e.get("scope"), dict) and set(e["scope"]) == _SCOPE_KEYS
                    for e in entries.values()):
                raise ValueError("malformed entries")
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise VaultCorrupt(f"the vault file {self._path} cannot be read ({error}); it was not changed") from error
        if stored_id != self.key_id:
            raise VaultKeyMismatch(f"the key does not match the vault file {self._path}")
        self._entries, self._version = entries, version

    def _save(self) -> None:
        if self._path:
            write_private_json(self._path, {"format": _FORMAT, "version": 1, "key_id": self.key_id,
                                            "key_version": self._version, "entries": self._entries})

    def rotate(self, new_key: bytes) -> None:
        """Re-encrypt every entry under ``new_key`` in one atomic write."""

        if len(new_key) != 32 or new_key == self._key:
            raise ValueError("rotation needs a different 32-byte key")
        values = {name: self._unseal(name, entry) for name, entry in self._entries.items()}
        old = self._key, self._version, self._entries
        self._key, self._version = new_key, self._version + 1
        try:
            self._entries = {name: {"scope": old[2][name]["scope"],
                                    "sealed": self._seal(name, old[2][name]["scope"], value)}
                             for name, value in values.items()}
            self._save()
        except BaseException:
            self._key, self._version, self._entries = old
            raise

    # --- entries --------------------------------------------------------------

    def store(self, name: str, value: str | SecretStr, *, domain: str | None = None,
              purposes: Iterable[str] = ("fill",), identity: IdentityMode = IdentityMode.PERSON_SESSION,
              origin: str | None = None, path_prefix: str = "/", header: str | None = None,
              scheme: str | None = None, expires_at: datetime | None = None) -> str:
        """Store ``value`` and return its handle.

        ``origin`` is the one resource an HTTP token is for (RFC 8707); it
        implies the ``http`` purpose and its host as the domain.
        """

        if not _NAME.match(name):
            raise ValueError("a secret name uses letters, digits, _ . / -")
        text = value.get_secret_value() if isinstance(value, SecretStr) else value
        if not text:
            raise ValueError("an empty secret")
        purposes = sorted(set(purposes))
        if origin is not None:
            parsed = parse_url(origin)
            origin, domain = parsed.origin, parsed.host
            purposes = sorted({*purposes, "http"} - {"fill"})
        # A Cookie header is a session: only ever for one origin (§16.3).
        if header is not None and (not _HEADER.match(header) or header.lower() == "host"
                                   or (header.lower() == "cookie" and origin is None)):
            raise ValueError(f"not a usable header name: {header!r}")
        if expires_at is not None and expires_at.tzinfo is None:
            raise ValueError("expires_at must be timezone-aware")
        scope: dict[str, Any] = {
            "domain": _host(domain) if domain else None, "purposes": purposes, "identity": str(identity),
            "origin": origin, "path_prefix": path_prefix or "/", "header": header, "scheme": scheme,
            "expires_at": expires_at.astimezone(timezone.utc).isoformat() if expires_at else None,
        }
        self._entries[name] = {"scope": scope, "sealed": self._seal(name, scope, text)}
        self._save()
        return f"{HANDLE_PREFIX}{name}"

    def bind(self, handle: str, *, domain: str, purposes: Iterable[str] = ("fill",)) -> None:
        """Give a secret that has no host yet (one found in a goal) its host."""

        name, entry = self._entry(handle)
        if entry["scope"]["domain"] is not None:
            raise SecretRefused(f"{handle} already belongs to {entry['scope']['domain']}")
        value = self._unseal(name, entry)
        scope = {**entry["scope"], "domain": _host(domain), "purposes": sorted(set(purposes))}
        self._entries[name] = {"scope": scope, "sealed": self._seal(name, scope, value)}
        self._save()

    def revoke(self, handle: str) -> bool:
        name = handle.removeprefix(HANDLE_PREFIX)
        removed = self._entries.pop(name, None) is not None
        if removed:
            self._save()
        return removed

    def handles(self) -> list[str]:
        return [f"{HANDLE_PREFIX}{name}" for name in sorted(self._entries)]

    def scope_of(self, handle: str) -> dict[str, Any]:
        """Where a secret may go; never its value."""

        return dict(self._entry(handle)[1]["scope"])

    def _entry(self, handle: str) -> tuple[str, dict[str, Any]]:
        name = handle.split(":", 1)[1] if handle.startswith(("secret:", "vault:")) else handle
        entry = self._entries.get(name)
        if entry is None:
            raise SecretRefused(f"no secret {handle!r}")
        expires = entry["scope"].get("expires_at")
        now = self._clock.now() if self._clock else datetime.now(timezone.utc)
        if expires and now >= datetime.fromisoformat(expires):
            raise SecretRefused(f"{handle} has expired")
        return name, entry

    async def release(self, handle: str, *, domain: str, purpose: str) -> SecretStr:
        """The value, only for its exact host (or origin) and one of its purposes."""

        name, entry = self._entry(handle)
        scope = entry["scope"]
        if purpose not in scope["purposes"]:
            raise SecretRefused(f"{handle} is not for {purpose}")
        if scope["domain"] is None:
            raise SecretRefused(f"{handle} is not bound to a site yet")
        if "://" in domain:
            try:
                parsed = parse_url(domain.rstrip("/"))
            except UnsafeUrl as error:
                raise SecretRefused(str(error)) from error
            matches = parsed.origin == scope["origin"] if scope["origin"] else parsed.host == scope["domain"]
        else:
            matches = _host(domain) == scope["domain"]
        if not matches:
            raise SecretRefused(f"{handle} belongs to {scope['origin'] or scope['domain']}, not {domain}")
        return SecretStr(self._unseal(name, entry))

    def credential(self, handle: str, url: str, identity: IdentityMode) -> tuple[str, SecretStr]:
        """``(header, value)`` to attach to ``url``: exact resource and identity only."""

        name, entry = self._entry(handle)
        scope = entry["scope"]
        try:
            target = parse_url(url)
        except UnsafeUrl as error:
            raise SecretRefused(str(error)) from error
        prefix = scope["path_prefix"].rstrip("/")
        if "http" not in scope["purposes"] or scope["origin"] != target.origin:
            raise SecretRefused(f"{handle} was not issued for {target.origin}")
        if prefix and target.path != prefix and not target.path.startswith(prefix + "/"):
            raise SecretRefused(f"{handle} was not issued for {target.path}")
        if scope["identity"] != str(identity):
            raise SecretRefused(f"{handle} belongs to the {scope['identity']} identity")
        value = self._unseal(name, entry)
        header = scope["header"] or "Authorization"
        prefix_word = scope["scheme"] if scope["scheme"] is not None else ("Bearer" if header == "Authorization" else "")
        return header, SecretStr(f"{prefix_word} {value}" if prefix_word and " " not in value else value)


_PHRASES = (
    re.compile(r"(?i)\b(?:password|passcode|passphrase)\s*(?:is\s+|:\s*|=\s*)([^\s,;]+)"),
    re.compile(r"(?i)\b(?:password|passcode|passphrase)\s+([^\s,;]*\d[^\s,;]*)"),
    re.compile(r"(?i)\b(?:pin|otp|cvv|cvc|one[- ]time code|verification code|security code)\b\s*(?:is\s+|:\s*|=\s*)?(\d{3,8})\b"),
    re.compile(r"(?i)\b(?:api[- ]?key|access token|client secret)\s*(?:is\s+|:\s*|=\s*)([^\s,;]{8,})"),
    # "update the password to 'x'", "change my passcode to abc123": the new value is a secret too
    re.compile(r"(?i)\b(?:password|passcode|passphrase)\s+(?:to|as)\s+['\"\u201c\u2018]([^'\"\u201d\u2019]{1,128})['\"\u201d\u2019]"),
    re.compile(r"(?i)\b(?:password|passcode|passphrase)\s+(?:to|as)\s+([^\s,;'\"]*\d[^\s,;'\"]*?)(?=[.!?]?(?:\s|,|;|$))"),
    re.compile(r"(?i)\b(?:pin|security code)\s+(?:to|as)\s+(\d{3,8})\b"),
)


def protect_goal(goal: str, vault: Vault) -> tuple[str, list[str]]:
    """Move secret-looking strings in the person's goal into the vault before
    anything else sees it (§16.9). Returns the goal with handles, and the handles.

    Each stored secret has no host yet: it is released only after
    :meth:`Vault.bind`.
    """

    spans: list[tuple[int, int]] = []
    for pattern in _PHRASES:
        spans += [match.span(1) for match in pattern.finditer(goal)]
    spans += [match.span() for _, pattern in _VALUE_PATTERNS for match in pattern.finditer(goal)]
    for match in _CARD_CANDIDATE.finditer(goal):
        digits = re.sub(r"\D", "", match.group())
        if _CARD_NUMBER.match(digits) and _luhn(digits):
            spans.append(match.span())
    merged: list[list[int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        elif not goal[start:end].startswith(HANDLE_PREFIX):
            merged.append([start, end])
    handles = []
    out, position = "", 0
    for start, end in merged:
        handle = vault.store(f"goal_{secrets.token_hex(4)}", goal[start:end])
        handles.append(handle)
        out += goal[position:start] + handle
        position = end
    return out + goal[position:], handles
