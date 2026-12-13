"""Tests for structured_logging.py secret-redaction (Task B9 / P2-5).

Covers:
- A log call carrying a ``password`` field emits ``[REDACTED]``.
- A log call carrying an ``authorization`` field emits ``[REDACTED]``.
- Non-sensitive fields pass through unchanged.
- Nested dict values whose keys match sensitive patterns are redacted.
- Nested list values are traversed and any sensitive dicts inside are redacted.
- The ``redact_secrets`` helper is also tested directly for thoroughness.
- All sensitive key fragments defined in ``_SENSITIVE_KEY_FRAGMENTS`` are exercised.
- The schema_version / timestamp / level fields of the JSON Lines output are unaffected.
"""
import json
import logging
import io

from hydra_aci.structured_logging import (
    StructuredJsonFormatter,
    redact_secrets,
    _SENSITIVE_KEY_FRAGMENTS,
    _is_sensitive_key,
    log_hydra_event,
    log_structured,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_logger(name: str = "test.redaction") -> tuple[logging.Logger, io.StringIO]:
    """Return a logger + StringIO stream wired with StructuredJsonFormatter."""
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(StructuredJsonFormatter())
    logger = logging.getLogger(name)
    logger.handlers = [handler]
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    return logger, buf


def _last_entry(buf: io.StringIO) -> dict:
    """Parse the last JSON line written to *buf*."""
    buf.seek(0)
    lines = [ln.strip() for ln in buf.getvalue().splitlines() if ln.strip()]
    assert lines, "No log output captured"
    return json.loads(lines[-1])


# ---------------------------------------------------------------------------
# redact_secrets unit tests
# ---------------------------------------------------------------------------

class TestRedactSecretsHelper:
    def test_password_key_is_redacted(self):
        result = redact_secrets({"password": "hunter2", "user": "alice"})
        assert result["password"] == "[REDACTED]"
        assert result["user"] == "alice"

    def test_authorization_key_is_redacted(self):
        result = redact_secrets({"authorization": "Bearer tok123"})
        assert result["authorization"] == "[REDACTED]"

    def test_token_key_is_redacted(self):
        result = redact_secrets({"access_token": "abcdef"})
        assert result["access_token"] == "[REDACTED]"

    def test_secret_key_is_redacted(self):
        result = redact_secrets({"client_secret": "xyz"})
        assert result["client_secret"] == "[REDACTED]"

    def test_api_key_fragment_is_redacted(self):
        result = redact_secrets({"api_key": "sk-123"})
        assert result["api_key"] == "[REDACTED]"

    def test_apikey_fragment_is_redacted(self):
        result = redact_secrets({"apikey": "sk-456"})
        assert result["apikey"] == "[REDACTED]"

    def test_x_api_key_fragment_is_redacted(self):
        result = redact_secrets({"x-api-key": "my-key"})
        assert result["x-api-key"] == "[REDACTED]"

    def test_cookie_key_is_redacted(self):
        result = redact_secrets({"cookie": "session=abc"})
        assert result["cookie"] == "[REDACTED]"

    def test_set_cookie_fragment_is_redacted(self):
        result = redact_secrets({"set-cookie": "id=1; Path=/"})
        assert result["set-cookie"] == "[REDACTED]"

    def test_vault_key_is_redacted(self):
        result = redact_secrets({"vault_key": "supersecret"})
        assert result["vault_key"] == "[REDACTED]"

    def test_non_sensitive_fields_pass_through(self):
        data = {"url": "https://example.com", "status": 200, "latency_ms": 42}
        assert redact_secrets(data) == data

    def test_nested_dict_sensitive_key_is_redacted(self):
        data = {
            "request": {
                "headers": {
                    "Authorization": "Bearer secret-token",
                    "Content-Type": "application/json",
                },
                "body": "{}",
            }
        }
        result = redact_secrets(data)
        assert result["request"]["headers"]["Authorization"] == "[REDACTED]"
        assert result["request"]["headers"]["Content-Type"] == "application/json"
        assert result["request"]["body"] == "{}"

    def test_nested_list_is_traversed(self):
        data = {
            "items": [
                {"token": "abc", "name": "item1"},
                {"name": "item2", "value": 99},
            ]
        }
        result = redact_secrets(data)
        assert result["items"][0]["token"] == "[REDACTED]"
        assert result["items"][0]["name"] == "item1"
        assert result["items"][1]["value"] == 99

    def test_scalar_value_passes_through(self):
        assert redact_secrets("plain string") == "plain string"
        assert redact_secrets(42) == 42
        assert redact_secrets(None) is None

    def test_does_not_mutate_original(self):
        original = {"password": "secret"}
        redact_secrets(original)
        assert original["password"] == "secret"

    def test_case_insensitive_key_matching(self):
        """Key matching must be case-insensitive (e.g. PASSWORD, Token, AUTHORIZATION)."""
        result = redact_secrets({"PASSWORD": "val1", "Token": "val2", "AUTHORIZATION": "val3"})
        assert result["PASSWORD"] == "[REDACTED]"
        assert result["Token"] == "[REDACTED]"
        assert result["AUTHORIZATION"] == "[REDACTED]"

    def test_all_sensitive_fragments_covered(self):
        """Every fragment in _SENSITIVE_KEY_FRAGMENTS should trigger redaction."""
        for fragment in _SENSITIVE_KEY_FRAGMENTS:
            key = f"my_{fragment}_field"
            result = redact_secrets({key: "should-be-redacted"})
            assert result[key] == "[REDACTED]", (
                f"Fragment '{fragment}' did not trigger redaction for key '{key}'"
            )


class TestIsSensitiveKey:
    def test_exact_match(self):
        assert _is_sensitive_key("password") is True

    def test_substring_match(self):
        assert _is_sensitive_key("user_password_field") is True

    def test_non_sensitive(self):
        assert _is_sensitive_key("username") is False

    def test_empty_string(self):
        assert _is_sensitive_key("") is False


# ---------------------------------------------------------------------------
# StructuredJsonFormatter integration tests
# ---------------------------------------------------------------------------

class TestStructuredFormatterRedaction:
    def test_password_field_in_extra_is_redacted(self):
        """Extra field 'password' must appear as [REDACTED] in JSON output."""
        logger, buf = _make_logger("test.password")
        log_structured(logger, "info", "user login", password="hunter2", username="alice")
        entry = _last_entry(buf)
        assert entry["extra"]["password"] == "[REDACTED]"
        assert entry["extra"]["username"] == "alice"

    def test_authorization_field_is_redacted(self):
        """Extra field 'authorization' must appear as [REDACTED] in JSON output."""
        logger, buf = _make_logger("test.auth")
        log_structured(logger, "info", "api call", authorization="Bearer tok-xyz", endpoint="/v1/data")
        entry = _last_entry(buf)
        assert entry["extra"]["authorization"] == "[REDACTED]"
        assert entry["extra"]["endpoint"] == "/v1/data"

    def test_token_field_is_redacted(self):
        """Extra field containing 'token' in its name must be redacted."""
        logger, buf = _make_logger("test.token")
        log_structured(logger, "debug", "token refresh", access_token="abc123", user_id="u42")
        entry = _last_entry(buf)
        assert entry["extra"]["access_token"] == "[REDACTED]"
        assert entry["extra"]["user_id"] == "u42"

    def test_api_key_field_is_redacted(self):
        """Extra field 'api_key' must be redacted."""
        logger, buf = _make_logger("test.apikey")
        log_structured(logger, "warning", "rate limit", api_key="sk-9999", retries=3)
        entry = _last_entry(buf)
        assert entry["extra"]["api_key"] == "[REDACTED]"
        assert entry["extra"]["retries"] == 3

    def test_non_sensitive_fields_pass_through_in_formatter(self):
        """Non-sensitive extra fields must reach the log output unchanged."""
        logger, buf = _make_logger("test.nonsensitive")
        log_structured(logger, "info", "request", url="https://example.com", status=200)
        entry = _last_entry(buf)
        assert entry["extra"]["url"] == "https://example.com"
        assert entry["extra"]["status"] == 200

    def test_nested_dict_in_extra_is_redacted(self):
        """A nested dict inside extra with a sensitive key must be redacted recursively."""
        logger, buf = _make_logger("test.nested")
        log_structured(
            logger,
            "info",
            "outbound request",
            headers={"Authorization": "Bearer s3cr3t", "Content-Type": "application/json"},
            path="/api/resource",
        )
        entry = _last_entry(buf)
        assert entry["extra"]["headers"]["Authorization"] == "[REDACTED]"
        assert entry["extra"]["headers"]["Content-Type"] == "application/json"
        assert entry["extra"]["path"] == "/api/resource"

    def test_nested_list_in_extra_is_traversed(self):
        """A list inside extra containing dicts with sensitive keys must be redacted."""
        logger, buf = _make_logger("test.list")
        log_structured(
            logger,
            "info",
            "batch ops",
            ops=[
                {"token": "tok1", "action": "read"},
                {"action": "write", "resource": "/data"},
            ],
        )
        entry = _last_entry(buf)
        assert entry["extra"]["ops"][0]["token"] == "[REDACTED]"
        assert entry["extra"]["ops"][0]["action"] == "read"
        assert entry["extra"]["ops"][1]["resource"] == "/data"

    def test_json_lines_schema_intact(self):
        """Redaction must not remove or alter standard schema fields."""
        logger, buf = _make_logger("test.schema")
        log_structured(logger, "info", "schema check", password="secret")
        entry = _last_entry(buf)
        assert entry["schema_version"] == "2.0.0"
        assert "timestamp" in entry
        assert entry["level"] == "INFO"
        assert entry["logger"] == "test.schema"
        assert entry["message"] == "schema check"
        assert "hostname" in entry

    def test_no_sensitive_keys_no_extra_key(self):
        """When no extra fields are provided, 'extra' key must be absent."""
        logger, buf = _make_logger("test.noextra")
        logger.info("bare message")
        entry = _last_entry(buf)
        assert "extra" not in entry

    def test_secret_value_absent_from_raw_json_string(self):
        """The raw secret value must not appear anywhere in the emitted JSON string."""
        logger, buf = _make_logger("test.rawstring")
        secret_value = "SUPER_SECRET_VALUE_THAT_MUST_NOT_APPEAR"
        log_structured(logger, "error", "something failed", password=secret_value)
        buf.seek(0)
        raw_output = buf.getvalue()
        assert secret_value not in raw_output

    def test_cookie_header_is_redacted(self):
        """HTTP Cookie headers included as extra must be redacted."""
        logger, buf = _make_logger("test.cookie")
        log_structured(logger, "info", "http request", cookie="session=abc123; csrf=xyz", path="/home")
        entry = _last_entry(buf)
        assert entry["extra"]["cookie"] == "[REDACTED]"
        assert entry["extra"]["path"] == "/home"

    def test_vault_key_is_redacted_in_log(self):
        """Fields named vault_key must be redacted in log output."""
        logger, buf = _make_logger("test.vault")
        log_structured(logger, "critical", "vault init", vault_key="pbkdf2-derived-key")
        entry = _last_entry(buf)
        assert entry["extra"]["vault_key"] == "[REDACTED]"


class TestHydraEventSchema:
    def test_log_hydra_event_emits_required_contract(self):
        logger, buf = _make_logger("test.hydra_event")
        log_hydra_event(
            logger,
            "info",
            head="H3",
            op="observe_xhr",
            session_id="session-123",
            outcome="success",
            duration_ms=12.5,
            capability_id="example_com.search",
            surface="xhr",
        )

        entry = _last_entry(buf)

        assert entry["message"] == "H3.observe_xhr success"
        assert entry["session_id"] == "session-123"
        assert entry["extra"]["head"] == "H3"
        assert entry["extra"]["op"] == "observe_xhr"
        assert entry["extra"]["session_id"] == "session-123"
        assert entry["extra"]["capability_id"] == "example_com.search"
        assert entry["extra"]["outcome"] == "success"
        assert entry["extra"]["duration_ms"] == 12.5
        assert entry["extra"]["redacted"] is True
        assert entry["extra"]["surface"] == "xhr"

    def test_log_hydra_event_redacts_secret_extras(self):
        logger, buf = _make_logger("test.hydra_event_secret")
        secret = "Bearer SHOULD_NOT_LEAK"

        log_hydra_event(
            logger,
            "warning",
            head="H6",
            op="inject_credentials",
            session_id="session-123",
            outcome="success",
            duration_ms=4,
            authorization=secret,
            nested={"cookie": "session=abc"},
        )

        raw_output = buf.getvalue()
        entry = _last_entry(buf)

        assert secret not in raw_output
        assert entry["extra"]["authorization"] == "[REDACTED]"
        assert entry["extra"]["nested"]["cookie"] == "[REDACTED]"
        assert entry["extra"]["redacted"] is True

    def test_log_hydra_event_rejects_empty_contract_fields(self):
        logger, _buf = _make_logger("test.hydra_event_invalid")

        for field_name in ("head", "op", "session_id", "outcome"):
            kwargs = {
                "head": "H1",
                "op": "discover",
                "session_id": "session-123",
                "outcome": "success",
                "duration_ms": 1,
            }
            kwargs[field_name] = ""
            try:
                log_hydra_event(logger, "info", **kwargs)
            except ValueError as exc:
                assert field_name in str(exc)
            else:
                raise AssertionError(f"{field_name} should be required")

    def test_log_hydra_event_rejects_negative_duration(self):
        logger, _buf = _make_logger("test.hydra_event_bad_duration")

        try:
            log_hydra_event(
                logger,
                "info",
                head="kernel",
                op="transition",
                session_id="session-123",
                outcome="success",
                duration_ms=-1,
            )
        except ValueError as exc:
            assert "duration_ms" in str(exc)
        else:
            raise AssertionError("negative durations should be rejected")
