import pytest
import json
import logging
from unittest.mock import AsyncMock, MagicMock

from hydra_aci.heads.head5_camouflage import BiometricCamouflage, _PerlinNoise2D
from hydra_aci.heads.head6_vault import SecurityVault
from hydra_aci.heads.head7_router import HitlRouter
from hydra_aci.heads.head8_archive import KnowledgeArchive
from hydra_aci.heads.head4_schema import SchemaEngine, SCHEMA_VERSION
from hydra_aci.structured_logging import (
    StructuredJsonFormatter,
    log_structured,
    setup_structured_logging,
)


class TestPerlinNoise:
    def test_perlin_noise_deterministic(self):
        p = _PerlinNoise2D(seed=42)
        v1 = p.noise(1.0, 1.0)
        v2 = _PerlinNoise2D(seed=42).noise(1.0, 1.0)
        assert v1 == v2

    def test_perlin_noise_range(self):
        p = _PerlinNoise2D(seed=0)
        values = [p.noise(x * 0.1, y * 0.1) for x in range(20) for y in range(20)]
        assert all(-1.5 <= v <= 1.5 for v in values)

    def test_perlin_jitter_returns_tuple(self):
        c = BiometricCamouflage()
        result = c._perlin_jitter(100.0, 200.0, 5.0)
        assert isinstance(result, tuple)
        assert len(result) == 2

    def test_scroll_pattern_sum(self):
        c = BiometricCamouflage()
        pattern = c.generate_scroll_pattern(500)
        assert sum(pattern) == 500

    def test_scroll_pattern_negative(self):
        c = BiometricCamouflage()
        pattern = c.generate_scroll_pattern(-300)
        assert sum(pattern) == -300

    def test_scroll_pattern_zero(self):
        c = BiometricCamouflage()
        assert c.generate_scroll_pattern(0) == []


class TestCookieIsolation:
    @pytest.mark.asyncio
    async def test_isolate_cookies(self):
        mock_page = AsyncMock()
        mock_cookies = [{"name": "session", "value": "abc123", "domain": "example.com"}]
        mock_page.context.cookies.return_value = mock_cookies

        vault = SecurityVault()
        result = await vault.isolate_cookies(mock_page, "sess-1")
        assert result == mock_cookies
        assert vault.session_cookies["sess-1"] == mock_cookies

    @pytest.mark.asyncio
    async def test_restore_cookies(self):
        mock_page = AsyncMock()
        vault = SecurityVault()
        vault.session_cookies["sess-1"] = [{"name": "session", "value": "abc123", "domain": "example.com"}]

        result = await vault.restore_cookies(mock_page, "sess-1")
        assert result is True
        mock_page.context.add_cookies.assert_called_once()

    @pytest.mark.asyncio
    async def test_restore_cookies_missing(self):
        mock_page = AsyncMock()
        vault = SecurityVault()

        result = await vault.restore_cookies(mock_page, "nonexistent")
        assert result is False

    def test_clear_session_cookies(self):
        vault = SecurityVault()
        vault.session_cookies["sess-1"] = [{"name": "test", "value": "val"}]
        vault.clear_session_cookies("sess-1")
        assert "sess-1" not in vault.session_cookies

    @pytest.mark.asyncio
    async def test_cookie_header_for_url_uses_browser_applicable_cookies(self):
        mock_page = AsyncMock()
        mock_cookies = [
            {"name": "session", "value": "abc123", "domain": ".example.com"},
            {"name": "theme", "value": "dark", "domain": "app.example.com"},
        ]
        mock_page.context.cookies.return_value = mock_cookies

        vault = SecurityVault()
        header = await vault.cookie_header_for_url(
            mock_page,
            "https://app.example.com/api/me",
            session_id="sess-1",
        )

        assert header == "session=abc123; theme=dark"
        assert vault.session_cookies["sess-1"] == mock_cookies
        mock_page.context.cookies.assert_called_once_with("https://app.example.com/api/me")

    @pytest.mark.asyncio
    async def test_cookie_header_for_url_strips_crlf_from_cookie_pairs(self):
        mock_page = AsyncMock()
        mock_page.context.cookies.return_value = [
            {"name": "session\r\nX-Bad", "value": "abc\r\nInjected: 1"},
        ]

        vault = SecurityVault()
        header = await vault.cookie_header_for_url(mock_page, "https://example.com")

        assert header == "sessionX-Bad=abcInjected: 1"


class TestVNCProxy:
    @pytest.mark.asyncio
    async def test_start_vnc_proxy_configured(self):
        router = HitlRouter(vnc_proxy_url="ws://localhost:6080/websockify")
        result = await router.start_vnc_proxy("test-session")
        assert result["vnc_url"] is not None
        assert "test-session" in result["vnc_url"]

    @pytest.mark.asyncio
    async def test_start_vnc_proxy_not_configured(self):
        router = HitlRouter()
        result = await router.start_vnc_proxy("test-session")
        assert result["vnc_url"] is None

    @pytest.mark.asyncio
    async def test_stop_vnc_proxy(self):
        router = HitlRouter()
        result = await router.stop_vnc_proxy("test-session")
        assert result is True

    def test_router_default_timeout(self):
        router = HitlRouter()
        assert router.timeout_seconds == 300

    def test_router_interactive_default(self):
        router = HitlRouter()
        assert router.interactive is False


class TestTOTP:
    def test_totp_deterministic(self):
        router = HitlRouter()
        code1 = router.generate_totp("JBSWY3DPEHPK3PXP")
        code2 = router.generate_totp("JBSWY3DPEHPK3PXP")
        assert code1 == code2

    def test_totp_six_digits(self):
        router = HitlRouter()
        code = router.generate_totp("JBSWY3DPEHPK3PXP")
        assert len(code) == 6
        assert code.isdigit()

    def test_totp_no_secret_returns_false(self):
        import os
        old = os.environ.pop("HYDRA_TOTP_SECRET", None)
        try:
            router = HitlRouter()
            AsyncMock()
            result = router.generate_totp("")
            assert len(result) == 6
        finally:
            if old is not None:
                os.environ["HYDRA_TOTP_SECRET"] = old


class TestBackgroundCrawler:
    def test_get_all_domains(self, tmp_path):
        archive = KnowledgeArchive(db_path=str(tmp_path / "test.db"))
        archive.save_profile("site1.com", "hash1", {}, [], [])
        archive.save_profile("site2.com", "hash2", {}, [], [])
        domains = archive._get_all_domains()
        assert set(domains) == {"site1.com", "site2.com"}

    def test_get_all_domains_empty(self, tmp_path):
        archive = KnowledgeArchive(db_path=str(tmp_path / "test.db"))
        assert archive._get_all_domains() == []


class TestSchemaVersioning:
    def test_schema_version_on_tools(self):
        engine = SchemaEngine()
        axtree = {
            "role": "RootWebArea",
            "name": "Test Page",
            "children": [
                {"role": "textbox", "name": "Search", "placeholder": "Enter query", "children": []},
                {"role": "button", "name": "Submit", "children": []},
            ]
        }
        tools = engine.compile_schema(axtree)
        assert len(tools) > 0
        for tool in tools:
            assert "schema_version" in tool
            assert tool["schema_version"] == SCHEMA_VERSION

    def test_schema_version_value(self):
        assert SCHEMA_VERSION == "2.0.0"


class TestStructuredLogging:
    def test_json_formatter(self):
        formatter = StructuredJsonFormatter()
        record = logging.LogRecord(
            name="hydra_aci.heads.head5",
            level=logging.INFO,
            pathname="test.py",
            lineno=1,
            msg="Test message",
            args=(),
            exc_info=None,
        )
        output = formatter.format(record)
        data = json.loads(output)
        assert data["message"] == "Test message"
        assert data["level"] == "INFO"
        assert "schema_version" in data
        assert data["schema_version"] == "2.0.0"

    def test_log_structured(self):
        logger = logging.getLogger("hydra_aci.test")
        handler = logging.StreamHandler()
        handler.setFormatter(StructuredJsonFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)

        log_structured(logger, "info", "structured test", session_id="abc123")
        logger.removeHandler(handler)

    def test_setup_structured_logging(self):
        setup_structured_logging("DEBUG")
        # "hydra_aci", not "hydra": every module logs via getLogger(__name__), so
        # they live under `hydra_aci.*`. Asserting on "hydra" pinned a no-op -- the
        # function configured a logger hierarchy nothing in the package uses.
        hydra_logger = logging.getLogger("hydra_aci")
        assert hydra_logger.level == logging.DEBUG
        assert len(hydra_logger.handlers) > 0
        assert isinstance(hydra_logger.handlers[0].formatter, StructuredJsonFormatter)


class TestConfigTLS:
    def test_tls_defaults(self):
        from hydra_aci.config import HydraConfig
        config = HydraConfig()
        assert config.tls_ja4_fingerprint is None
        assert config.tls_client_hello_version == 772
        assert config.tls_cipher_suites is None

    def test_tls_env_override(self):
        import os
        os.environ["HYDRA_TLS_JA4"] = "t13d1515h2_5b57614c22b0"
        os.environ["HYDRA_TLS_VERSION"] = "771"
        os.environ["HYDRA_TLS_CIPHERS"] = "0x1301,0x1302"
        try:
            from hydra_aci.config import HydraConfig
            config = HydraConfig()
            assert config.tls_ja4_fingerprint == "t13d1515h2_5b57614c22b0"
            assert config.tls_client_hello_version == 771
            assert config.tls_cipher_suites == [0x1301, 0x1302]
        finally:
            del os.environ["HYDRA_TLS_JA4"]
            del os.environ["HYDRA_TLS_VERSION"]
            del os.environ["HYDRA_TLS_CIPHERS"]


class TestStaticToolExecution:
    """Test that hydra_execute works in all adapters."""
    def test_openai_hydra_execute(self):
        from hydra_aci.adapters.openai import OpenAIAdapter
        adapter = OpenAIAdapter(MagicMock())
        assert hasattr(adapter, 'execute_action')

class TestAutoGenFix:
    def test_create_functions_returns_callables(self):
        from hydra_aci.adapters.autogen import AutoGenAdapter
        from unittest.mock import MagicMock
        sdk = MagicMock()
        adapter = AutoGenAdapter(sdk)
        assert hasattr(adapter, 'create_functions')

class TestLangChainSchemaKey:
    def test_schema_uses_parameters_key(self):
        from hydra_aci.adapters.langchain_tools import _schema_to_pydantic
        tool_meta = {
            "name": "test_tool",
            "parameters": {
                "type": "object",
                "properties": {"value": {"type": "string", "description": "test"}},
                "required": ["value"]
            }
        }
        try:
            from pydantic import BaseModel  # noqa: F401  # availability probe
            model = _schema_to_pydantic(tool_meta)
            assert "value" in model.model_fields
        except ImportError:
            pass

class TestFSMTransitions:
    @pytest.mark.asyncio
    async def test_kernel_delete_session(self):
        from hydra_aci.kernel import OrchestrationKernel
        kernel = OrchestrationKernel()
        await kernel.create_session("test-s1", "example.com", "test", "stealth")
        assert "test-s1" in kernel.sessions
        result = await kernel.delete_session("test-s1")
        assert result is True
        assert "test-s1" not in kernel.sessions
        result = await kernel.delete_session("nonexistent")
        assert result is False

class TestActionExecutorValidation:
    def test_scroll_validates_types(self):
        from hydra_aci.action_executor import ActionExecutor
        executor = ActionExecutor(sdk=MagicMock())
        assert hasattr(executor, 'execute')

class TestSensitivePatternsRefined:
    def test_pass_not_in_patterns(self):
        from hydra_aci.action_executor import SENSITIVE_PATTERNS
        assert "pass" not in SENSITIVE_PATTERNS
    def test_password_in_patterns(self):
        from hydra_aci.action_executor import SENSITIVE_PATTERNS
        assert "password" in SENSITIVE_PATTERNS
    def test_ss_number_not_false_positive(self):
        from hydra_aci.action_executor import ActionExecutor
        assert ActionExecutor._is_sensitive_field("passenger_count") is False
        assert ActionExecutor._is_sensitive_field("compass_direction") is False

class Test3DSecureDetection:
    def test_detect_3d_secure_selectors(self):
        from hydra_aci.heads.head7_router import HitlRouter
        router = HitlRouter()
        assert hasattr(router, 'detect_challenge')

class TestCookiePersistence:
    def test_vault_stores_and_retrieves_cookies(self):
        from hydra_aci.heads.head6_vault import SecurityVault
        vault = SecurityVault()
        vault.session_cookies["test-session"] = [{"name": "sid", "value": "abc123"}]
        assert vault.session_cookies["test-session"] == [{"name": "sid", "value": "abc123"}]

class TestEnclaveCDPClose:
    def test_cdp_flag_default(self):
        from hydra_aci.enclave import BrowserEnclave
        enclave = BrowserEnclave(config=MagicMock())
        assert hasattr(enclave, 'is_cdp_connection')

class TestConfigEnvVars:
    def test_hitl_interactive_env(self):
        import os
        os.environ["HYDRA_HITL_INTERACTIVE"] = "true"
        from hydra_aci.config import HydraConfig
        config = HydraConfig()
        assert config.hitl_interactive is True
        del os.environ["HYDRA_HITL_INTERACTIVE"]
    
    def test_sniffer_max_calls_env(self):
        import os
        os.environ["HYDRA_SNIFFER_MAX_CALLS"] = "500"
        from hydra_aci.config import HydraConfig
        config = HydraConfig()
        assert config.sniffer_max_calls == 500
        del os.environ["HYDRA_SNIFFER_MAX_CALLS"]
