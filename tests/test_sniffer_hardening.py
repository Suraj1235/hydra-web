"""Tests for Head 3 (NetworkSniffer) hardening — P0-5.

Covers:
- store_credentials_in_vault is a no-op by default (vault.set_secret not called).
- _scrub_headers still replaces Authorization and other sensitive headers with [SCRUBBED].
- infer_schema still works correctly on nested dicts.
- extract_credentials is a no-op by default (returns empty session_id_headers).
- Both credential methods activate only when authorized_use=True is supplied via config.
"""
import logging
from unittest.mock import MagicMock


from hydra_aci.heads.head3_sniffer import NetworkSniffer


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _FakeConfig:
    """Minimal stand-in for HydraConfig."""

    def __init__(self, authorized_use: bool = False):
        self.authorized_use = authorized_use


def _make_sniffer(authorized_use: bool = False, config_provided: bool = True) -> NetworkSniffer:
    if not config_provided:
        return NetworkSniffer()
    return NetworkSniffer(config=_FakeConfig(authorized_use=authorized_use))


# ---------------------------------------------------------------------------
# store_credentials_in_vault — no-op by default
# ---------------------------------------------------------------------------

class TestStoreCredentialsInVaultGating:
    """vault.set_secret must never be called unless authorized_use=True."""

    def test_no_config_does_not_call_vault(self):
        sniffer = NetworkSniffer()  # no config at all
        vault = MagicMock()
        sniffer.store_credentials_in_vault("sess1", vault)
        vault.set_secret.assert_not_called()

    def test_unauthorized_config_does_not_call_vault(self):
        sniffer = _make_sniffer(authorized_use=False)
        vault = MagicMock()
        sniffer.store_credentials_in_vault("sess1", vault)
        vault.set_secret.assert_not_called()

    def test_unauthorized_config_emits_warning(self, caplog):
        sniffer = _make_sniffer(authorized_use=False)
        vault = MagicMock()
        with caplog.at_level(logging.WARNING, logger="hydra_aci.heads.head3"):
            sniffer.store_credentials_in_vault("sess1", vault)
        assert any("credential capture is disabled" in r.message for r in caplog.records)

    def test_authorized_config_calls_vault_when_scrubbed_headers_present(self):
        """With authorized_use=True the method attempts to store — values will
        be [SCRUBBED] because scrubbing happens at capture time, but
        vault.set_secret should be invoked for each matching header."""
        sniffer = _make_sniffer(authorized_use=True)
        # Inject a pre-scrubbed call directly to simulate captured traffic
        sniffer.intercepted_calls = [
            {
                "url": "https://api.example.com/v1/items",
                "path": "/v1/items",
                "method": "GET",
                "headers": {"Authorization": "[SCRUBBED]", "Accept": "application/json"},
                "post_data": None,
                "response": {"status": 200, "body_schema": {"id": "int"}, "headers": {}},
            }
        ]
        vault = MagicMock()
        sniffer.store_credentials_in_vault("sess1", vault)
        # vault.set_secret should have been called at least once
        vault.set_secret.assert_called()
        # The key must include session_id and header name
        call_args = vault.set_secret.call_args[0]
        assert "sess1" in call_args[0]
        assert "Authorization" in call_args[0]


# ---------------------------------------------------------------------------
# extract_credentials — no-op by default
# ---------------------------------------------------------------------------

class TestExtractCredentialsGating:
    def test_no_config_returns_empty(self):
        sniffer = NetworkSniffer()
        result = sniffer.extract_credentials()
        assert result == {"session_id_headers": {}}

    def test_unauthorized_returns_empty(self):
        sniffer = _make_sniffer(authorized_use=False)
        result = sniffer.extract_credentials()
        assert result == {"session_id_headers": {}}

    def test_authorized_returns_scrubbed_values(self):
        sniffer = _make_sniffer(authorized_use=True)
        sniffer.intercepted_calls = [
            {
                "url": "https://api.example.com/data",
                "path": "/data",
                "method": "POST",
                "headers": {"authorization": "[SCRUBBED]", "content-type": "application/json"},
                "post_data": "{}",
                "response": None,
            }
        ]
        result = sniffer.extract_credentials()
        # Values will be [SCRUBBED] because scrubbing is applied at capture time
        assert "authorization" in result["session_id_headers"]
        assert result["session_id_headers"]["authorization"] == "[SCRUBBED]"


# ---------------------------------------------------------------------------
# _scrub_headers — must always replace Authorization with [SCRUBBED]
# ---------------------------------------------------------------------------

class TestScrubHeaders:
    def test_authorization_is_scrubbed(self):
        sniffer = NetworkSniffer()
        headers = {"Authorization": "Bearer supersecret", "Content-Type": "application/json"}
        scrubbed = sniffer._scrub_headers(headers)
        assert scrubbed["Authorization"] == "[SCRUBBED]"
        assert scrubbed["Content-Type"] == "application/json"

    def test_cookie_is_scrubbed(self):
        sniffer = NetworkSniffer()
        headers = {"cookie": "session=abc123", "x-request-id": "foo"}
        scrubbed = sniffer._scrub_headers(headers)
        assert scrubbed["cookie"] == "[SCRUBBED]"
        assert scrubbed["x-request-id"] == "foo"

    def test_x_api_key_is_scrubbed(self):
        sniffer = NetworkSniffer()
        headers = {"X-Api-Key": "key-value", "Accept": "*/*"}
        scrubbed = sniffer._scrub_headers(headers)
        assert scrubbed["X-Api-Key"] == "[SCRUBBED]"

    def test_non_sensitive_headers_pass_through(self):
        sniffer = NetworkSniffer()
        headers = {"Content-Type": "text/html", "Accept-Encoding": "gzip"}
        scrubbed = sniffer._scrub_headers(headers)
        assert scrubbed == headers

    def test_case_insensitive_matching(self):
        sniffer = NetworkSniffer()
        headers = {"AUTHORIZATION": "token abc"}
        scrubbed = sniffer._scrub_headers(headers)
        assert scrubbed["AUTHORIZATION"] == "[SCRUBBED]"


# ---------------------------------------------------------------------------
# infer_schema — must work correctly on nested dicts
# ---------------------------------------------------------------------------

class TestInferSchema:
    def test_flat_dict(self):
        sniffer = NetworkSniffer()
        data = {"id": 1, "name": "Alice", "active": True}
        schema = sniffer.infer_schema(data)
        assert schema == {"id": "int", "name": "str", "active": "bool"}

    def test_nested_dict(self):
        sniffer = NetworkSniffer()
        data = {"user": {"id": 42, "email": "a@b.com"}, "count": 10}
        schema = sniffer.infer_schema(data)
        assert schema == {"user": {"id": "int", "email": "str"}, "count": "int"}

    def test_list_infers_first_element(self):
        sniffer = NetworkSniffer()
        data = [{"id": 1}, {"id": 2}]
        schema = sniffer.infer_schema(data)
        assert schema == [{"id": "int"}]

    def test_empty_list(self):
        sniffer = NetworkSniffer()
        assert sniffer.infer_schema([]) == []

    def test_scalar_types(self):
        sniffer = NetworkSniffer()
        assert sniffer.infer_schema(3.14) == "float"
        assert sniffer.infer_schema("hello") == "str"
        assert sniffer.infer_schema(None) == "NoneType"

    def test_deeply_nested(self):
        sniffer = NetworkSniffer()
        data = {"a": {"b": {"c": 99}}}
        schema = sniffer.infer_schema(data)
        assert schema == {"a": {"b": {"c": "int"}}}


# ---------------------------------------------------------------------------
# Backward-compatibility: NetworkSniffer still works without config kwarg
# ---------------------------------------------------------------------------

class TestBackwardCompatibility:
    def test_instantiate_without_config(self):
        sniffer = NetworkSniffer(max_calls=50)
        assert sniffer.max_calls == 50
        assert sniffer._config is None

    def test_attach_still_registers_listeners(self):
        sniffer = NetworkSniffer()
        page = MagicMock()
        sniffer.attach(page)
        assert page.on.call_count == 2
        calls = {args[0] for args, _ in page.on.call_args_list}
        assert calls == {"request", "response"}
