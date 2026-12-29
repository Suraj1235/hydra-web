"""Encryption of record payloads at rest (§14.6.4, §19.5).

Why: rows of bills, bookings and statements are among the most sensitive data a
device holds, so record payloads are sealed with the person's key and a copied
store file yields nothing readable. Columns used to find records (ids, sites,
states, times) stay readable; account ids and row keys in the one store are kept
as keyed hashes. Each payload is bound to its kind, so one cannot be swapped
into another table.

The caller supplies the 32-byte key (from the vault or the OS keychain); this
module never creates or stores one.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
from typing import Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .errors import StoreKeyError

_PREFIX: Final = "enc1:"
_NONCE: Final = 12


class RecordCipher:
    """AES-256-GCM for payloads, HMAC-SHA256 for values looked up by equality."""

    def __init__(self, key: bytes) -> None:
        if len(key) != 32:
            raise ValueError("a store key is exactly 32 bytes")
        self._aead = AESGCM(key)
        self._index_key = hmac.new(key, b"hydra-store:index", hashlib.sha256).digest()
        self.key_id = hmac.new(key, b"hydra-store:key-id", hashlib.sha256).hexdigest()[:32]

    def __repr__(self) -> str:
        return f"RecordCipher(key_id={self.key_id})"

    def seal(self, kind: str, text: str) -> str:
        nonce = os.urandom(_NONCE)
        sealed = self._aead.encrypt(nonce, text.encode("utf-8"), kind.encode("utf-8"))
        return _PREFIX + base64.b64encode(nonce + sealed).decode("ascii")

    def unseal(self, kind: str, stored: str) -> str:
        if not stored.startswith(_PREFIX):
            raise StoreKeyError(f"a {kind} record is not sealed; the store was altered")
        try:
            raw = base64.b64decode(stored[len(_PREFIX):], validate=True)
            return self._aead.decrypt(raw[:_NONCE], raw[_NONCE:], kind.encode("utf-8")).decode("utf-8")
        except (InvalidTag, binascii.Error, UnicodeDecodeError, ValueError) as error:
            raise StoreKeyError(f"a {kind} record does not open with this key; the store was altered") from error

    def index(self, value: str) -> str:
        return "h:" + hmac.new(self._index_key, value.encode("utf-8"), hashlib.sha256).hexdigest()
