"""What the kernel refuses, beyond an illegal transition (``schema.IllegalTransition``)."""

from __future__ import annotations

from ..schema import AccountLease, AccountRef


class KernelRefused(RuntimeError):
    """An action that may not run (cancelled task, closed browser, stale page)."""


class StaleEpoch(KernelRefused):
    """A handle or descriptor from a page that has since changed (§13.8.5)."""


class CommitInFlight(KernelRefused):
    """A write lease is kept until the commit it covers is read back."""


class LeaseOrderViolation(KernelRefused):
    """Leases are taken by site then account, so no two tasks can deadlock (§13.8.3)."""


class LeaseWaitTimeout(TimeoutError):
    """The wait cap passed; the task ends partial, naming the holder."""

    def __init__(self, account: AccountRef, holder: AccountLease | None) -> None:
        self.account = account
        self.holder = holder
        who = (f"task {holder.task} has held it since {holder.acquired_at:%H:%M} UTC" if holder
               else "another task is queued ahead")
        super().__init__(f"gave up waiting for the account on {account.site}: {who}")


class RateWaitTooLong(KernelRefused):
    """The site's bucket would make the caller wait longer than it allows; nothing was reserved.

    ``seconds`` is how long: :func:`rate_limit_action` says suspend or queue (§13.8.4).
    """

    def __init__(self, site: str, seconds: float) -> None:
        self.site = site
        self.seconds = seconds
        super().__init__(f"{site} asks for {seconds:.0f}s before the next request")


class SlotWaitTimeout(TimeoutError):
    """No device slot (browser context, model call, parallel read) came free in time."""
