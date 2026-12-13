"""Tests for HydraConfig hardening: secret redaction, authorized-use gating, and env overrides.

Covers plan items P0-6, P1-5, P4-3.
"""
import os
import pytest
from pathlib import Path
from unittest.mock import patch

import platformdirs

from hydra_aci.config import HydraConfig, default_archive_path, default_data_dir


# ---------------------------------------------------------------------------
# P0-6: Secret fields must not appear in repr
# ---------------------------------------------------------------------------

class TestSecretReprRedaction:
    """repr() of HydraConfig must never expose secret field values."""

    def test_vault_key_absent_from_repr(self):
        secret = "SUPER_SECRET_VAULT_KEY_VALUE"
        cfg = HydraConfig(vault_key=secret)
        assert secret not in repr(cfg)

    def test_capsolver_api_key_absent_from_repr(self):
        secret = "CAPSOLVER_SECRET_12345"
        cfg = HydraConfig(capsolver_api_key=secret)
        assert secret not in repr(cfg)

    def test_twocaptcha_api_key_absent_from_repr(self):
        secret = "TWOCAPTCHA_SECRET_67890"
        cfg = HydraConfig(twocaptcha_api_key=secret)
        assert secret not in repr(cfg)

    def test_all_secrets_absent_from_repr_simultaneously(self):
        vault = "vault_sentinel"
        capsolver = "capsolver_sentinel"
        twocaptcha = "twocaptcha_sentinel"
        cfg = HydraConfig(
            vault_key=vault,
            capsolver_api_key=capsolver,
            twocaptcha_api_key=twocaptcha,
        )
        r = repr(cfg)
        assert vault not in r
        assert capsolver not in r
        assert twocaptcha not in r

    def test_repr_still_shows_non_secret_field(self):
        cfg = HydraConfig(log_level="DEBUG")
        assert "log_level" in repr(cfg)


# ---------------------------------------------------------------------------
# P4-3: is_capability_allowed — authorized-use gating and domain allowlist
# ---------------------------------------------------------------------------

class TestIsCapabilityAllowed:
    """is_capability_allowed enforces authorized_use flag and optional domain allowlist."""

    def test_returns_false_by_default(self):
        cfg = HydraConfig()
        assert cfg.is_capability_allowed("example.com") is False

    def test_returns_false_when_authorized_use_false_with_domain_listed(self):
        cfg = HydraConfig(authorized_use=False, authorized_domains=["example.com"])
        assert cfg.is_capability_allowed("example.com") is False

    def test_returns_true_when_authorized_use_true_no_allowlist(self):
        cfg = HydraConfig(authorized_use=True)
        assert cfg.is_capability_allowed("any-domain.com") is True

    def test_returns_true_when_authorized_use_true_domain_in_allowlist(self):
        cfg = HydraConfig(authorized_use=True, authorized_domains=["allowed.com", "also-allowed.com"])
        assert cfg.is_capability_allowed("allowed.com") is True
        assert cfg.is_capability_allowed("also-allowed.com") is True

    def test_returns_false_when_authorized_use_true_domain_not_in_allowlist(self):
        cfg = HydraConfig(authorized_use=True, authorized_domains=["allowed.com"])
        assert cfg.is_capability_allowed("not-allowed.com") is False

    def test_empty_allowlist_behaves_as_no_restriction(self):
        """An empty authorized_domains list with authorized_use=True allows any domain."""
        cfg = HydraConfig(authorized_use=True, authorized_domains=[])
        assert cfg.is_capability_allowed("anything.io") is True

    def test_domain_must_match_exactly(self):
        """Subdomain does not match parent domain in the allowlist."""
        cfg = HydraConfig(authorized_use=True, authorized_domains=["example.com"])
        assert cfg.is_capability_allowed("sub.example.com") is False


# ---------------------------------------------------------------------------
# Env overrides for authorized_use and authorized_domains
# ---------------------------------------------------------------------------

class TestAuthorizedUseEnvOverrides:
    """HYDRA_AUTHORIZED_USE and HYDRA_AUTHORIZED_DOMAINS env vars override defaults."""

    @pytest.mark.parametrize("env_val", ["1", "true", "yes", "on", "True", "YES", "ON"])
    def test_authorized_use_truthy_values(self, env_val):
        with patch.dict(os.environ, {"HYDRA_AUTHORIZED_USE": env_val}, clear=False):
            cfg = HydraConfig()
        assert cfg.authorized_use is True

    @pytest.mark.parametrize("env_val", ["0", "false", "no", "off", "False", "NO"])
    def test_authorized_use_falsy_values(self, env_val):
        with patch.dict(os.environ, {"HYDRA_AUTHORIZED_USE": env_val}, clear=False):
            cfg = HydraConfig()
        assert cfg.authorized_use is False

    def test_authorized_domains_parsed_from_env(self):
        with patch.dict(os.environ, {"HYDRA_AUTHORIZED_DOMAINS": "alpha.com,beta.com, gamma.com "}, clear=False):
            cfg = HydraConfig()
        assert cfg.authorized_domains == ["alpha.com", "beta.com", "gamma.com"]

    def test_authorized_domains_empty_string_ignored(self):
        with patch.dict(os.environ, {"HYDRA_AUTHORIZED_DOMAINS": ""}, clear=False):
            cfg = HydraConfig()
        # Empty env value should not override the default empty list (condition is falsy)
        assert cfg.authorized_domains == []

    def test_is_capability_allowed_via_env(self):
        with patch.dict(
            os.environ,
            {
                "HYDRA_AUTHORIZED_USE": "1",
                "HYDRA_AUTHORIZED_DOMAINS": "trusted.com",
            },
            clear=False,
        ):
            cfg = HydraConfig()
        assert cfg.is_capability_allowed("trusted.com") is True
        assert cfg.is_capability_allowed("untrusted.com") is False


class TestProbeBudgetConfig:
    def test_probe_budget_defaults_are_exposed(self):
        cfg = HydraConfig()

        assert cfg.probe_default_budget_seconds == 30
        assert cfg.probe_default_budget_actions == 20
        assert cfg.probe_default_max_requests == 200
        assert cfg.probe_stop_on_structured_match is True
        assert cfg.probe_min_structured_caps_to_skip == 3

    def test_probe_budget_env_overrides(self):
        with patch.dict(
            os.environ,
            {
                "HYDRA_PROBE_DEFAULT_BUDGET_SECONDS": "12",
                "HYDRA_PROBE_DEFAULT_BUDGET_ACTIONS": "4",
                "HYDRA_PROBE_DEFAULT_MAX_REQUESTS": "22",
                "HYDRA_PROBE_STOP_ON_STRUCTURED_MATCH": "0",
                "HYDRA_PROBE_MIN_STRUCTURED_CAPS_TO_SKIP": "5",
            },
            clear=False,
        ):
            cfg = HydraConfig()

        assert cfg.probe_default_budget_seconds == 12
        assert cfg.probe_default_budget_actions == 4
        assert cfg.probe_default_max_requests == 22
        assert cfg.probe_stop_on_structured_match is False
        assert cfg.probe_min_structured_caps_to_skip == 5


# ---------------------------------------------------------------------------
# Env overrides for compliance fields
# ---------------------------------------------------------------------------

class TestComplianceEnvOverrides:
    def test_respect_robots_default_false(self):
        """Default flipped True -> False deliberately (see hydra_aci/config.py).

        robots.txt addresses CRAWLERS; a Hydra run is a single user-directed visit,
        which is what a browser does -- and no browser, nor browser-use, nor
        Stagehand consults it. Honouring it by default only stopped Hydra reaching
        pages competitors reach, recorded on the live board as a `policy_refusal`.
        The env override below still lets an operator opt back in, and rate limiting
        is unaffected.
        """
        cfg = HydraConfig()
        assert cfg.respect_robots is False

    @pytest.mark.parametrize("env_val,expected", [("0", False), ("false", False), ("1", True), ("yes", True)])
    def test_respect_robots_env_override(self, env_val, expected):
        with patch.dict(os.environ, {"HYDRA_RESPECT_ROBOTS": env_val}, clear=False):
            cfg = HydraConfig()
        assert cfg.respect_robots is expected

    def test_rate_limit_rps_default(self):
        cfg = HydraConfig()
        assert cfg.rate_limit_rps == 1.0

    def test_rate_limit_rps_env_override(self):
        with patch.dict(os.environ, {"HYDRA_RATE_LIMIT_RPS": "2.5"}, clear=False):
            cfg = HydraConfig()
        assert cfg.rate_limit_rps == 2.5

    def test_rate_limit_per_domain_default_true(self):
        cfg = HydraConfig()
        assert cfg.rate_limit_per_domain is True

    def test_rate_limit_per_domain_env_override_false(self):
        with patch.dict(os.environ, {"HYDRA_RATE_LIMIT_PER_DOMAIN": "0"}, clear=False):
            cfg = HydraConfig()
        assert cfg.rate_limit_per_domain is False


# ---------------------------------------------------------------------------
# Env overrides for tunables
# ---------------------------------------------------------------------------

class TestTunablesEnvOverrides:
    def test_default_values(self):
        cfg = HydraConfig()
        assert cfg.api_timeout == 15.0
        assert cfg.api_max_connections == 10
        assert cfg.api_max_keepalive == 5
        assert cfg.click_delay == 0.3
        assert cfg.ws_max_size == 8388608
        assert cfg.ws_ping_interval == 20.0
        assert cfg.scout_timeout_seconds == 5
        # Three, not eight: a raise was tried and reverted because eight blind
        # probes starve a slow host's spec fetch (petstore3: 19 tools -> 0).
        assert cfg.scout_max_concurrent == 3
        assert cfg.scout_max_retries == 1

    def test_api_timeout_env_override(self):
        with patch.dict(os.environ, {"HYDRA_API_TIMEOUT": "30.0"}, clear=False):
            cfg = HydraConfig()
        assert cfg.api_timeout == 30.0

    def test_api_max_connections_env_override(self):
        with patch.dict(os.environ, {"HYDRA_API_MAX_CONNECTIONS": "20"}, clear=False):
            cfg = HydraConfig()
        assert cfg.api_max_connections == 20

    def test_api_max_keepalive_env_override(self):
        with patch.dict(os.environ, {"HYDRA_API_MAX_KEEPALIVE": "3"}, clear=False):
            cfg = HydraConfig()
        assert cfg.api_max_keepalive == 3

    def test_click_delay_env_override(self):
        with patch.dict(os.environ, {"HYDRA_CLICK_DELAY": "0.5"}, clear=False):
            cfg = HydraConfig()
        assert cfg.click_delay == 0.5

    def test_ws_max_size_env_override(self):
        with patch.dict(os.environ, {"HYDRA_WS_MAX_SIZE": "16777216"}, clear=False):
            cfg = HydraConfig()
        assert cfg.ws_max_size == 16777216

    def test_ws_ping_interval_env_override(self):
        with patch.dict(os.environ, {"HYDRA_WS_PING_INTERVAL": "30.0"}, clear=False):
            cfg = HydraConfig()
        assert cfg.ws_ping_interval == 30.0

    def test_scout_budget_env_overrides(self):
        with patch.dict(
            os.environ,
            {
                "HYDRA_SCOUT_TIMEOUT": "8",
                "HYDRA_SCOUT_MAX_CONCURRENT": "4",
                "HYDRA_SCOUT_MAX_RETRIES": "2",
            },
            clear=False,
        ):
            cfg = HydraConfig()

        assert cfg.scout_timeout_seconds == 8
        assert cfg.scout_max_concurrent == 4
        assert cfg.scout_max_retries == 2

    def test_constructor_values_respected(self):
        cfg = HydraConfig(
            api_timeout=5.0,
            api_max_connections=4,
            api_max_keepalive=2,
            click_delay=0.1,
            ws_max_size=1048576,
            ws_ping_interval=10.0,
            scout_timeout_seconds=6,
            scout_max_concurrent=2,
            scout_max_retries=0,
        )
        assert cfg.api_timeout == 5.0
        assert cfg.api_max_connections == 4
        assert cfg.api_max_keepalive == 2
        assert cfg.click_delay == 0.1
        assert cfg.ws_max_size == 1048576
        assert cfg.ws_ping_interval == 10.0
        assert cfg.scout_timeout_seconds == 6
        assert cfg.scout_max_concurrent == 2
        assert cfg.scout_max_retries == 0


# ---------------------------------------------------------------------------
# Task 12 (H8 live web memory): retention / tenancy / freshness knobs
# ---------------------------------------------------------------------------

class TestArchiveRetentionTenancyFreshnessConfig:
    """archive_max_profile_age_seconds / archive_max_traces_per_domain /
    archive_default_tenant / archive_freshness_ttl_overrides: defaults, env
    overrides, and types. These make KnowledgeArchive.prune()'s existing
    ``getattr(config, name, None) or _DEFAULT_*`` lookups resolve to real
    config values instead of always falling back to the module constant.
    """

    def test_defaults_present_and_typed(self):
        cfg = HydraConfig()
        assert cfg.archive_max_profile_age_seconds == 7 * 24 * 3600
        assert isinstance(cfg.archive_max_profile_age_seconds, int)
        assert cfg.archive_max_traces_per_domain == 500
        assert isinstance(cfg.archive_max_traces_per_domain, int)
        assert cfg.archive_default_tenant == "default"
        assert isinstance(cfg.archive_default_tenant, str)
        assert cfg.archive_freshness_ttl_overrides == {}
        assert isinstance(cfg.archive_freshness_ttl_overrides, dict)

    def test_archive_max_profile_age_seconds_env_override(self):
        with patch.dict(os.environ, {"HYDRA_ARCHIVE_MAX_PROFILE_AGE_SECONDS": "3600"}, clear=False):
            cfg = HydraConfig()
        assert cfg.archive_max_profile_age_seconds == 3600
        assert isinstance(cfg.archive_max_profile_age_seconds, int)

    def test_archive_max_traces_per_domain_env_override(self):
        with patch.dict(os.environ, {"HYDRA_ARCHIVE_MAX_TRACES_PER_DOMAIN": "42"}, clear=False):
            cfg = HydraConfig()
        assert cfg.archive_max_traces_per_domain == 42
        assert isinstance(cfg.archive_max_traces_per_domain, int)

    def test_archive_default_tenant_env_override(self):
        with patch.dict(os.environ, {"HYDRA_ARCHIVE_TENANT": "acme-corp"}, clear=False):
            cfg = HydraConfig()
        assert cfg.archive_default_tenant == "acme-corp"

    def test_archive_default_tenant_legacy_env_alias_still_honored(self):
        with patch.dict(os.environ, {"HYDRA_ARCHIVE_DEFAULT_TENANT": "legacy-tenant"}, clear=False):
            cfg = HydraConfig()
        assert cfg.archive_default_tenant == "legacy-tenant"

    def test_archive_default_tenant_preferred_env_wins_over_legacy_alias(self):
        with patch.dict(
            os.environ,
            {
                "HYDRA_ARCHIVE_TENANT": "preferred-tenant",
                "HYDRA_ARCHIVE_DEFAULT_TENANT": "legacy-tenant",
            },
            clear=False,
        ):
            cfg = HydraConfig()
        assert cfg.archive_default_tenant == "preferred-tenant"

    def test_archive_freshness_ttl_overrides_env_parsed(self):
        with patch.dict(
            os.environ,
            {"HYDRA_ARCHIVE_FRESHNESS_TTL_OVERRIDES": "openapi:600,dom:60"},
            clear=False,
        ):
            cfg = HydraConfig()
        assert cfg.archive_freshness_ttl_overrides == {"openapi": 600, "dom": 60}
        for value in cfg.archive_freshness_ttl_overrides.values():
            assert isinstance(value, int)

    def test_archive_freshness_ttl_overrides_malformed_pairs_skipped(self):
        with patch.dict(
            os.environ,
            {"HYDRA_ARCHIVE_FRESHNESS_TTL_OVERRIDES": "openapi:600, garbage , :nokey, novalue:"},
            clear=False,
        ):
            cfg = HydraConfig()
        assert cfg.archive_freshness_ttl_overrides == {"openapi": 600}

    def test_constructor_values_respected_for_archive_knobs(self):
        cfg = HydraConfig(
            archive_max_profile_age_seconds=99,
            archive_max_traces_per_domain=7,
            archive_default_tenant="ctor-tenant",
            archive_freshness_ttl_overrides={"dom": 15},
        )
        assert cfg.archive_max_profile_age_seconds == 99
        assert cfg.archive_max_traces_per_domain == 7
        assert cfg.archive_default_tenant == "ctor-tenant"
        assert cfg.archive_freshness_ttl_overrides == {"dom": 15}


# ---------------------------------------------------------------------------
# Data-dir relocation: archive_db_path must not default into the CWD.
# ---------------------------------------------------------------------------

class TestArchiveDbPathDataDir:
    """The default archive_db_path must live in a platformdirs user-data dir,
    never in whatever directory the process happens to be launched from —
    HYDRA_ARCHIVE_DB and an explicit constructor arg must still win."""

    def test_default_is_not_in_cwd(self, monkeypatch):
        monkeypatch.delenv("HYDRA_ARCHIVE_DB", raising=False)
        cfg = HydraConfig()
        cwd = Path.cwd().resolve()
        resolved = cfg.archive_db_path.resolve()
        assert resolved != cwd / "hydra_archive.db"
        assert cwd not in resolved.parents

    def test_default_matches_platformdirs_user_data_dir(self, monkeypatch):
        monkeypatch.delenv("HYDRA_ARCHIVE_DB", raising=False)
        cfg = HydraConfig()
        expected_dir = Path(platformdirs.user_data_dir("hydra-aci", appauthor=False))
        assert cfg.archive_db_path.parent == expected_dir
        assert cfg.archive_db_path.name == "archive.db"

    def test_default_data_dir_helper_matches_platformdirs(self):
        assert default_data_dir() == Path(platformdirs.user_data_dir("hydra-aci", appauthor=False))

    def test_default_archive_path_helper(self):
        assert default_archive_path() == default_data_dir() / "archive.db"

    def test_env_override_still_wins_over_relocated_default(self, tmp_path, monkeypatch):
        custom = tmp_path / "custom" / "archive.db"
        monkeypatch.setenv("HYDRA_ARCHIVE_DB", str(custom))
        cfg = HydraConfig()
        assert cfg.archive_db_path == custom

    def test_explicit_constructor_arg_still_wins_over_relocated_default(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HYDRA_ARCHIVE_DB", raising=False)
        explicit = tmp_path / "explicit" / "archive.db"
        cfg = HydraConfig(archive_db_path=explicit)
        assert cfg.archive_db_path == explicit
