"""Why a write did not go ahead. Every one of these means nothing was sent."""

from __future__ import annotations

from ..ports import SignInRequired
from ..schema import AccountLease, EffectEntry, PauseReason

__all__ = ["AccountBusy", "AlreadySent", "ApprovalError", "ConstraintBroken", "NeedsSignIn", "NeedsValue",
           "UnsourcedValue", "VariantMismatch", "WriteRefused"]


class WriteRefused(RuntimeError):
    """Nothing was sent. ``ask`` says what would let it go ahead, if anything would."""

    ask: PauseReason | None = None

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class NeedsSignIn(WriteRefused, SignInRequired):
    """The site asks for the person's sign-in before this write can be prepared."""

    ask = PauseReason.AUTHENTICATION

    def __init__(self, url: str) -> None:
        super().__init__(f"sign in at {url} first")
        self.url = url


class NeedsValue(WriteRefused):
    """A required value has no source; only the person can give it, and it is never invented."""

    ask = PauseReason.CLARIFICATION

    def __init__(self, names: tuple[str, ...]) -> None:
        super().__init__(f"needs your value for {', '.join(names)}")
        self.names = names


class UnsourcedValue(WriteRefused):
    """A value claims a source its parameter does not allow (§17.3)."""


class ConstraintBroken(WriteRefused):
    """The prepared write breaks one of the person's limits (§14.11.6)."""

    def __init__(self, violations: tuple[str, ...]) -> None:
        super().__init__("; ".join(violations))
        self.violations = violations


class VariantMismatch(WriteRefused):
    """The prepared write is not the item, date or quantity the goal named (§17.3.4)."""

    def __init__(self, mismatches: tuple[str, ...]) -> None:
        super().__init__("; ".join(mismatches))
        self.mismatches = mismatches


class AlreadySent(WriteRefused):
    """The ledger already holds this exact write; it is never sent twice."""

    def __init__(self, entry: EffectEntry) -> None:
        super().__init__(f"this write was already sent at {entry.at:%H:%M} UTC ({entry.state.value}); not sent again")
        self.entry = entry


class AccountBusy(WriteRefused):
    """Another task holds the account's write lease."""

    def __init__(self, site: str, holder: AccountLease | None) -> None:
        who = f"task {holder.task} has held it since {holder.acquired_at:%H:%M} UTC" if holder else "others are queued"
        super().__init__(f"the account on {site} is busy: {who}")
        self.holder = holder


class ApprovalError(WriteRefused):
    """No standing yes for exactly this write."""
