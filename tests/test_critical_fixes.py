import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from hydra_aci.action_executor import ActionExecutor
from hydra_aci.heads.head8_archive import KnowledgeArchive
from hydra_aci.sdk import HydraSDK


class TestActionExecutorSensitivity:
    def test_is_sensitive_field_password(self):
        assert ActionExecutor._is_sensitive_field("password") is True

    def test_is_sensitive_field_api_key(self):
        assert ActionExecutor._is_sensitive_field("api_key") is True

    def test_is_sensitive_field_token(self):
        assert ActionExecutor._is_sensitive_field("token") is True

    def test_is_sensitive_field_ssn(self):
        assert ActionExecutor._is_sensitive_field("ssn") is True

    def test_is_sensitive_field_credit_card(self):
        assert ActionExecutor._is_sensitive_field("credit_card_number") is True

    def test_is_sensitive_field_normal(self):
        assert ActionExecutor._is_sensitive_field("search_query") is False

    def test_is_sensitive_field_first_name(self):
        assert ActionExecutor._is_sensitive_field("first_name") is False

    def test_is_sensitive_field_with_hyphens(self):
        assert ActionExecutor._is_sensitive_field("api-key") is True

    def test_is_sensitive_field_with_spaces(self):
        assert ActionExecutor._is_sensitive_field("access key") is True


class TestDriftDetection:
    def test_check_drift_detects_change(self, tmp_path):
        archive = KnowledgeArchive(db_path=str(tmp_path / "test.db"))
        archive.save_profile("example.com", "hash_v1", {}, [], [])
        assert archive.check_drift("example.com", "hash_v2") is True

    def test_check_drift_no_change(self, tmp_path):
        archive = KnowledgeArchive(db_path=str(tmp_path / "test.db"))
        archive.save_profile("example.com", "hash_v1", {}, [], [])
        assert archive.check_drift("example.com", "hash_v1") is False

    def test_check_drift_new_domain(self, tmp_path):
        archive = KnowledgeArchive(db_path=str(tmp_path / "test.db"))
        assert archive.check_drift("unknown.com", "hash_any") is True

    @pytest.mark.asyncio
    async def test_check_cache_does_not_compare_cached_fingerprint_to_itself(self, tmp_path):
        config = MagicMock()
        config.archive_db_path = str(tmp_path / "test.db")
        config.session_ttl_seconds = 3600
        config.screenshots_dir = tmp_path
        config.vault_key = None
        config.hitl_interactive = False
        config.sniffer_max_calls = 1000
        config.capsolver_api_key = None
        config.twocaptcha_api_key = None

        sdk = HydraSDK(config=config)
        sdk.archive.save_profile("example.com", "hash_v1", {}, [
            {"name": "click_login", "description": "Click login", "parameters": {"type": "object"}, "meta": {"action": "click"}}
        ], [])

        with patch.object(sdk.archive, "check_drift", side_effect=AssertionError("no fresh fingerprint")) as drift_mock:
            result = await sdk._check_cache("example.com")

        assert result is not None
        drift_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_check_cache_returns_none_on_fresh_drift(self, tmp_path):
        config = MagicMock()
        config.archive_db_path = str(tmp_path / "test.db")
        config.session_ttl_seconds = 3600
        config.screenshots_dir = tmp_path
        config.vault_key = None
        config.hitl_interactive = False
        config.sniffer_max_calls = 1000
        config.capsolver_api_key = None
        config.twocaptcha_api_key = None

        sdk = HydraSDK(config=config)
        sdk.archive.save_profile("example.com", "hash_v1", {}, [
            {"name": "click_login", "description": "Click login", "parameters": {"type": "object"}, "meta": {"action": "click"}}
        ], [])
        fresh_tree = {"role": "RootWebArea", "children": []}

        with patch.object(sdk.archive, "check_drift", return_value=True) as drift_mock:
            result = await sdk._check_cache(
                "example.com",
                current_fingerprint="hash_v2",
                current_axtree=fresh_tree,
            )

        assert result is None
        drift_mock.assert_called_once_with("example.com", "hash_v2", fresh_tree)

    @pytest.mark.asyncio
    async def test_check_cache_returns_none_when_no_profile(self, tmp_path):
        config = MagicMock()
        config.archive_db_path = str(tmp_path / "test.db")
        config.session_ttl_seconds = 3600
        config.screenshots_dir = tmp_path
        config.vault_key = None
        config.hitl_interactive = False
        config.sniffer_max_calls = 1000
        config.capsolver_api_key = None
        config.twocaptcha_api_key = None

        sdk = HydraSDK(config=config)
        result = await sdk._check_cache("nonexistent.com")
        assert result is None

    @pytest.mark.asyncio
    async def test_background_crawl_routes_navigation_through_sdk_governance(self, tmp_path):
        archive = KnowledgeArchive(db_path=str(tmp_path / "test.db"))
        page = MagicMock()
        page.goto = AsyncMock()

        enclave = MagicMock()
        enclave.start = AsyncMock(return_value=page)
        session = {"enclave": enclave}

        sdk = MagicMock()
        sdk.kernel.create_session = AsyncMock(return_value=session)
        sdk.kernel.delete_session = AsyncMock(return_value=True)
        sdk._execute_browser_navigation = AsyncMock(return_value={"success": True})
        sdk.compiler.compile_tree = AsyncMock(return_value={"fingerprint": "fresh-fingerprint"})

        result = await archive.background_crawl(sdk, domains=["example.com"])

        assert result == {"example.com": True}
        page.goto.assert_not_called()
        sdk._execute_browser_navigation.assert_awaited_once()
        args = sdk._execute_browser_navigation.await_args.args
        assert args[0] is page
        assert args[2] == "https://example.com"


class TestVaultIntegration:
    def test_vault_encrypt_decrypt(self):
        from hydra_aci.heads.head6_vault import SecurityVault
        vault = SecurityVault()
        vault.set_secret("test_key", "my_secret_value")
        assert vault.get_secret("test_key") == "my_secret_value"

    def test_vault_missing_key_raises(self):
        from hydra_aci.heads.head6_vault import SecurityVault
        vault = SecurityVault()
        with pytest.raises(KeyError):
            vault.get_secret("nonexistent_key")

    def test_vault_overwrite(self):
        from hydra_aci.heads.head6_vault import SecurityVault
        vault = SecurityVault()
        vault.set_secret("test_key", "value1")
        vault.set_secret("test_key", "value2")
        assert vault.get_secret("test_key") == "value2"
