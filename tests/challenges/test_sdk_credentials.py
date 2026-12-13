from __future__ import annotations

from hydra_aci.challenges.credentials import provider_secret_name
from hydra_aci.config import HydraConfig
from hydra_aci.llm_policy import llm_secret_name
from hydra_aci.sdk import HydraSDK


def test_sdk_bootstraps_solver_key_into_h6_and_removes_config_copy(tmp_path) -> None:
    # Task 3A: DependencyMode.BUILTIN (the immutable default) now refuses to
    # import a specialized solver-vendor key at all -- this test explicitly
    # opts into AUGMENTED to exercise the legacy import-then-clear mechanic
    # it was written for. See
    # tests/security/test_no_specialized_provider_egress.py for the BUILTIN-
    # mode-refuses coverage.
    config = HydraConfig(
        archive_db_path=tmp_path / "archive.db",
        capsolver_api_key="CAPSOLVER_CANARY",
        dependency_mode="augmented",
    )

    sdk = HydraSDK(config)

    assert sdk.config.capsolver_api_key is None
    assert sdk.vault.get_secret(
        provider_secret_name("capsolver"), tool="captcha:capsolver"
    ) == "CAPSOLVER_CANARY"
    assert sdk.router.vault is sdk.vault
    assert "CAPSOLVER_CANARY" not in repr(sdk.config)


def test_challenge_reliability_controls_load_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("HYDRA_CAPTCHA_PROVIDER_TIMEOUT", "12.5")
    monkeypatch.setenv("HYDRA_CAPTCHA_TOTAL_TIMEOUT", "45")
    monkeypatch.setenv("HYDRA_CAPTCHA_FAILURE_THRESHOLD", "3")
    monkeypatch.setenv("HYDRA_CAPTCHA_COOLDOWN_SECONDS", "9")

    config = HydraConfig()

    assert config.captcha_provider_timeout == 12.5
    assert config.captcha_total_timeout == 45.0
    assert config.captcha_failure_threshold == 3
    assert config.captcha_cooldown_seconds == 9.0


def test_sdk_imports_model_key_into_h6_without_exposing_it(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "MODEL_KEY_CANARY")

    sdk = HydraSDK()

    assert sdk.vault.get_secret(
        llm_secret_name("openai"),
        tool="llm:openai",
    ) == "MODEL_KEY_CANARY"
    assert "MODEL_KEY_CANARY" not in repr(sdk.config)
    assert "MODEL_KEY_CANARY" not in repr(sdk)
