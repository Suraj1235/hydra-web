"""Typed errors, distinct from run statuses (§22: they name the field or value)."""

from __future__ import annotations


class HydraError(Exception):
    """Base of the core API's errors; ``field`` names what was wrong."""

    code = "error"

    def __init__(self, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


class UnknownCapability(HydraError):
    code = "unknown_capability"


class IllTypedArgument(HydraError):
    code = "ill_typed_argument"


class BudgetExhaustedError(HydraError):
    code = "budget_exhausted"


class RevokedServer(HydraError):
    code = "revoked_server"


class ExpiredPause(HydraError):
    code = "expired_pause"


class GrantRefused(HydraError):
    """A caller asked beyond its grant; callers get a refusal, not a pause (BUILD)."""

    code = "grant_refused"
