"""Records to stored text and back, refusing secrets and oversize payloads first.

Why here, not at each call: every record written to disk passes through
:meth:`Codec.encode`, so "the store refuses secret-looking payloads from any
caller" (§15.8, SAF-31) holds for every table by construction, and the same
place seals payloads when the store has a key. Logs name the path and reason,
never the value.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Final, TypeVar

from ..schema import SchemaModel, SecretValueError, canonical_json, find_secrets
from ..schema import constants
from .crypto import RecordCipher
from .errors import RecordRefused

logger = logging.getLogger("hydra_aci.core.store")

_KIB: Final = 1024
MAX_BYTES: Final[dict[str, int]] = {
    "capability": constants.DESCRIPTOR_MAX_BYTES,
    "mapping": 4 * _KIB,
    "profile": 2048 * _KIB,
    "task": 64 * _KIB,
    "node": 1024 * _KIB,
    "evidence": 256 * _KIB,
    "effect": 64 * _KIB,
    "constraints": 256 * _KIB,
    "checkpoint": 4096 * _KIB,
    "pause": 256 * _KIB,
    "result": 4096 * _KIB,
    "row": 64 * _KIB,
    "caller": 64 * _KIB,
    "server": 1024 * _KIB,
}

M = TypeVar("M", bound=SchemaModel)


class Codec:
    """One store's encoding: canonical JSON, checked, then sealed if there is a key."""

    def __init__(self, cipher: RecordCipher | None = None) -> None:
        self.cipher = cipher

    def encode(self, kind: str, value: Any) -> str:
        """The stored text of a model or JSON value, or a refusal."""

        data = value.to_dict() if isinstance(value, SchemaModel) else value
        findings = find_secrets(data)
        if findings:
            logger.warning("refused a %s record: %s", kind,
                           "; ".join(f"{f.reason} at {f.path}" for f in findings[:5]))
            raise SecretValueError(findings)
        raw = canonical_json(data)
        limit = MAX_BYTES[kind]
        if len(raw) > limit:
            logger.warning("refused a %s record of %d bytes (limit %d)", kind, len(raw), limit)
            raise RecordRefused(f"a {kind} record of {len(raw)} bytes exceeds {limit}")
        return self.seal(kind, raw.decode("utf-8"))

    def seal(self, kind: str, text: str) -> str:
        return text if self.cipher is None else self.cipher.seal(kind, text)

    def text(self, kind: str, stored: str) -> str:
        return stored if self.cipher is None else self.cipher.unseal(kind, stored)

    def json(self, kind: str, stored: str) -> Any:
        return json.loads(self.text(kind, stored))

    def decode(self, model: type[M], kind: str, stored: str) -> M:
        return model.model_validate(self.json(kind, stored))

    def lookup(self, value: str) -> str:
        """A value matched in ``WHERE``: itself, or its keyed hash when the store is sealed."""

        return value if self.cipher is None else self.cipher.index(value)
