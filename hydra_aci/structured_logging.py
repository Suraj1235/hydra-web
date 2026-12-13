import json
import logging
import re
import socket
from datetime import datetime, timezone
from numbers import Real
from typing import Any, Dict, Iterable, Set

from .audit.redaction import redact_sensitive

SCHEMA_VERSION = "2.0.0"

_STANDARD_LOG_ATTRS = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime"}

# Lowercased key substrings that indicate a credential/secret field.
# Any dict key whose lowercased name contains one of these will have its value
# replaced with "[REDACTED]" before the log entry is serialised.
_SENSITIVE_KEY_FRAGMENTS: Set[str] = {
    "authorization",
    "cookie",
    "set-cookie",
    "token",
    "secret",
    "password",
    "api_key",
    "apikey",
    "x-api-key",
    "vault_key",
}


def _is_sensitive_key(key: str) -> bool:
    """Return True if *key* matches any known sensitive-field pattern."""
    lower = key.lower()
    if lower == "tokenizer" or re.search(
        r"(?:^|[_-])token[_-](?:count|usage|budget|limit)(?:$|[_-])", lower
    ):
        return False
    return any(fragment in lower for fragment in _SENSITIVE_KEY_FRAGMENTS)


def redact_secrets(value: Any, *, secret_values: Iterable[str] = ()) -> Any:
    """Recursively redact sensitive values from dicts and lists.

    For every dict encountered (at any nesting depth), keys whose lowercased
    name contains a fragment from *_SENSITIVE_KEY_FRAGMENTS* have their value
    replaced with the string ``"[REDACTED]"``.  Non-sensitive keys and all
    non-dict, non-list values pass through unchanged.

    The function does not mutate the original object; it always returns a new
    structure.
    """
    known = {str(item) for item in secret_values if item is not None}

    def collect(item: Any) -> None:
        if isinstance(item, dict):
            for key, child in item.items():
                if _is_sensitive_key(str(key)) and isinstance(child, (str, bytes)):
                    candidate = child.decode(errors="replace") if isinstance(child, bytes) else child
                    if len(candidate) >= 4:
                        known.add(candidate)
                collect(child)
        elif isinstance(item, (list, tuple, set, frozenset)):
            for child in item:
                collect(child)

    def mark(item: Any) -> Any:
        if isinstance(item, dict):
            return {
                key: "[REDACTED]" if _is_sensitive_key(str(key)) else mark(child)
                for key, child in item.items()
            }
        if isinstance(item, (list, tuple, set, frozenset)):
            return [mark(child) for child in item]
        return item

    collect(value)
    return redact_sensitive(mark(value), secret_values=known)


class StructuredJsonFormatter(logging.Formatter):
    """Formats log records as structured JSON Lines for machine-parseable telemetry."""

    def format(self, record: logging.LogRecord) -> str:
        log_entry: Dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }

        if hasattr(record, "session_id"):
            log_entry["session_id"] = record.__dict__["session_id"]
        if hasattr(record, "trace_id"):
            log_entry["trace_id"] = record.__dict__["trace_id"]
        log_entry["hostname"] = socket.gethostname()

        if record.exc_info and record.exc_info[0] is not None:
            log_entry["exception"] = self.formatException(record.exc_info)

        extra_fields = {
            k: v for k, v in record.__dict__.items()
            if k not in _STANDARD_LOG_ATTRS
        }
        if extra_fields:
            log_entry["extra"] = extra_fields

        return json.dumps(redact_secrets(log_entry), default=str)


_VALID_LEVELS = {"debug", "info", "warning", "error", "critical"}

def log_structured(logger: logging.Logger, level: str, message: str, **kwargs: Any) -> None:
    """Emits a structured log record with arbitrary key-value pairs attached."""
    if level not in _VALID_LEVELS:
        raise ValueError(f"Invalid log level '{level}'. Must be one of: {', '.join(sorted(_VALID_LEVELS))}")
    exc_info = kwargs.pop("exc_info", None)
    getattr(logger, level)(message, extra=kwargs, exc_info=exc_info)


def _require_non_empty_string(field_name: str, value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")


def log_hydra_event(
    logger: logging.Logger,
    level: str,
    *,
    head: str,
    op: str,
    session_id: str,
    outcome: str,
    duration_ms: Real,
    capability_id: str | None = None,
    message: str | None = None,
    **metadata: Any,
) -> None:
    """Emit Hydra's canonical per-head operation event.

    The contract is intentionally small so Kernel, Heads 1-8, MCP resources,
    and H8 memory can consume the same event shape. Sensitive metadata is still
    redacted by ``StructuredJsonFormatter`` before serialization.
    """
    if level not in _VALID_LEVELS:
        raise ValueError(f"Invalid log level '{level}'. Must be one of: {', '.join(sorted(_VALID_LEVELS))}")
    _require_non_empty_string("head", head)
    _require_non_empty_string("op", op)
    _require_non_empty_string("session_id", session_id)
    _require_non_empty_string("outcome", outcome)
    if isinstance(duration_ms, bool) or not isinstance(duration_ms, Real) or duration_ms < 0:
        raise ValueError("duration_ms must be a non-negative number")
    if capability_id is not None:
        _require_non_empty_string("capability_id", capability_id)

    event = dict(metadata)
    event.update(
        {
            "head": head,
            "op": op,
            "session_id": session_id,
            "outcome": outcome,
            "duration_ms": duration_ms,
            "redacted": True,
        }
    )
    if capability_id is not None:
        event["capability_id"] = capability_id

    log_structured(
        logger,
        level,
        message or f"{head}.{op} {outcome}",
        **event,
    )


def setup_structured_logging(level: str = "INFO") -> None:
    """Configures the hydra logger hierarchy to use StructuredJsonFormatter.

    Call once at application startup. After this, all hydra_aci.* loggers
    emit JSON Lines suitable for ingestion into Loki, ELK, Datadog, etc.
    """
    # "hydra_aci", not "hydra": every module logs via `logging.getLogger(__name__)`,
    # which puts them under the `hydra_aci.*` hierarchy. Configuring "hydra" left
    # all of them untouched, so this function silently did nothing to the loggers
    # it exists to configure.
    hydra_logger = logging.getLogger("hydra_aci")
    hydra_logger.setLevel(getattr(logging, level.upper(), logging.INFO))

    if not any(isinstance(h, logging.StreamHandler) for h in hydra_logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(StructuredJsonFormatter())
        hydra_logger.addHandler(handler)

    hydra_logger.propagate = False
