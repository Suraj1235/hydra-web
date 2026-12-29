"""Seams learn/ needs that ``ports.py`` does not declare (reported to the lead).

Why local: BUILD.md has modules meet through ``ports`` and ``schema``. Each
Protocol here is the smallest thing the learner needs from another part, so the
wiring can pass the real one and tests can pass a fake.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from ..ports import BrowserHost, CommandStore, Page
from ..schema import Capability, IdentityMode

InputReader = Callable[[str], Mapping[str, Any]]
"""Typed values stated in a goal (``decide.inputs``), read without a model."""


class Registrar(Protocol):
    """Write a command into the store, merged with what already shares its operation."""

    async def __call__(self, capability: Capability, *, store: CommandStore, at: datetime) -> Capability: ...


async def default_register(capability: Capability, *, store: CommandStore, at: datetime) -> Capability:
    """``resolve.register`` (the one merge rule, §11.10.2), loaded on first use."""

    from ..resolve.register import register

    return (await register(capability, store=store, at=at)).capability


@runtime_checkable
class AtomicCommands(Protocol):
    """``store.SqliteStore.update_capability``: read, change and write in one transaction."""

    async def update_capability(self, capability_id: str,
                                change: Callable[[Capability], Capability]) -> Capability | None: ...


class SessionPages(Protocol):
    """A page holding only the identity a command needs and none of a run's warm state (LRN-47)."""

    async def __call__(self, identity: IdentityMode, site: str) -> Page: ...


class PageTruth(Protocol):
    """What the site itself shows for some inputs: the validator's second opinion."""

    async def __call__(self, capability: Capability, args: Mapping[str, Any]) -> str | None:
        """Visible page text, or None when it cannot be obtained read-only."""
        ...


def fresh_pages(host: BrowserHost) -> SessionPages:
    """Fresh sessions from a browser host.

    The host keeps one profile per ``site`` key, so a new key is an empty
    profile. A person-session command keeps the person's own session: that
    identity is exactly what it needs.
    """

    import secrets

    async def open_page(identity: IdentityMode, site: str) -> Page:
        key = site if identity is IdentityMode.PERSON_SESSION else f"{site}~fresh-{secrets.token_hex(6)}"
        return await host.open_page(identity=identity, site=key)

    return open_page
