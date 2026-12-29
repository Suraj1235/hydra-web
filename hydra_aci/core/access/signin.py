"""The person's signed-in sessions: kept in the vault, offered only to their own origin (§16.3).

Why: the person signs in on their own surface, and what that leaves behind (a
cookie or a token) is all Hydra ever holds. The executor gets a handle, never a
value; the egress layer attaches it to requests for that one origin. An expired
or rejected session is not renewed here: the wall pauses for the person again.
"""

from __future__ import annotations

import hashlib
from datetime import datetime

from pydantic import SecretStr

from ..safety.vault import SecretRefused, Vault
from ..schema import Capability, IdentityMode, origin_of

__all__ = ["SignIns"]


def _name(origin: str) -> str:
    return "session/" + hashlib.sha256(origin.encode("utf-8")).hexdigest()[:24]


class SignIns:
    """One session per origin. Also the executor's ``CredentialProvider``."""

    def __init__(self, vault: Vault) -> None:
        self.vault = vault
        self.checks: dict[str, dict[str, str]] = {}  # origin -> cookies from a self-clearing check, in memory

    def keep(self, url: str, value: SecretStr, *, header: str = "Cookie", expires_at: datetime | None = None) -> str:
        """What the person's sign-in left for ``url``'s origin: a cookie, or with ``header="Authorization"`` a token."""

        origin = origin_of(url)
        return self.vault.store(_name(origin), value, origin=origin, header=header, expires_at=expires_at)

    def handle_at(self, url: str) -> str | None:
        """The session the person holds for ``url``'s origin, if it is still valid."""

        handle = "secret:" + _name(origin_of(url.replace("{", "").replace("}", "")))
        try:
            self.vault.scope_of(handle)
        except SecretRefused:  # not signed in, or the session has expired
            return None
        return handle

    def handle_for(self, capability: Capability) -> str | None:
        """The session for this command's own origin; none for a read made as the agent."""

        binding = capability.binding
        url = getattr(binding, "url", None) or getattr(binding, "endpoint", None) or getattr(binding, "action", None)
        if capability.identity is not IdentityMode.PERSON_SESSION or not url:
            return None
        return self.handle_at(url)
