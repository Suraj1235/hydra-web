"""A Gemini-API model that rejects thinking settings still drives Hydra.

Hydra always sent ``generationConfig.thinkingConfig`` -- ``thinkingBudget: 0``
switches thinking off on Flash models -- on the stated belief that "models that
do not support the field ignore it". MEASURED 2026-10-22: the open-weights
``gemma-4-26b-a4b-it`` served through the same API answers HTTP 400 "Thinking
budget is not supported for this model" to exactly that field, and 200 without
it. So the small-model driver the capability-lift baseline needs could not
drive Hydra at all.

Both request paths (text and vision) now go through one helper: a model that
rejects thinking settings is retried once without them and remembered, so later
calls skip the failing first attempt. The vision path also stops leaking the
API key: it called ``raise_for_status()`` directly, and httpx's message carries
the request URL, which carries ``?key=``.
"""
from __future__ import annotations

import httpx
import pytest

from hydra_aci import llm_policy

SECRET = "AIzaSECRETKEYDONOTLEAK"
REJECT = {"error": {"code": 400, "message": "Thinking budget is not supported for this model.", "status": "INVALID_ARGUMENT"}}
OK = {"candidates": [{"content": {"parts": [{"text": "{\"done\": true}"}]}}], "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2}}


class _Fake:
    def __init__(self, reject_thinking: bool, fail_status: int | None = None):
        self.reject_thinking = reject_thinking
        self.fail_status = fail_status
        self.bodies: list = []

    def __call__(self, url, json=None, timeout=None, **_):
        self.bodies.append(json)
        request = httpx.Request("POST", url)
        if self.fail_status:
            return httpx.Response(self.fail_status, json={"error": {"message": "boom"}}, request=request)
        if self.reject_thinking and "thinkingConfig" in (json or {}).get("generationConfig", {}):
            return httpx.Response(400, json=REJECT, request=request)
        return httpx.Response(200, json=OK, request=request)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    llm_policy._GEMINI_MODELS_WITHOUT_THINKING_CONFIG.clear()
    llm_policy.reset_usage_accumulator()
    yield
    llm_policy._GEMINI_MODELS_WITHOUT_THINKING_CONFIG.clear()


def test_a_model_that_rejects_thinking_settings_is_retried_without_them(monkeypatch):
    monkeypatch.setenv("HYDRA_GEMINI_MODEL", "gemma-4-26b-a4b-it")
    fake = _Fake(reject_thinking=True)
    monkeypatch.setattr(httpx, "post", fake)
    assert llm_policy._call_gemini(SECRET, "drive") == "{\"done\": true}"
    assert len(fake.bodies) == 2
    assert "thinkingConfig" in fake.bodies[0]["generationConfig"]
    assert "thinkingConfig" not in fake.bodies[1]["generationConfig"]
    # only the call that answered is a recorded round-trip
    assert llm_policy.cumulative_usage()["llm_calls"] == 1


def test_the_rejection_is_remembered_so_later_calls_skip_the_failing_attempt(monkeypatch):
    monkeypatch.setenv("HYDRA_GEMINI_MODEL", "gemma-4-26b-a4b-it")
    fake = _Fake(reject_thinking=True)
    monkeypatch.setattr(httpx, "post", fake)
    llm_policy._call_gemini(SECRET, "first")
    fake.bodies.clear()
    llm_policy._call_gemini(SECRET, "second")
    assert len(fake.bodies) == 1 and "thinkingConfig" not in fake.bodies[0]["generationConfig"]


def test_a_flash_model_still_gets_its_thinking_switched_off(monkeypatch):
    monkeypatch.setenv("HYDRA_GEMINI_MODEL", "gemini-2.5-flash")
    fake = _Fake(reject_thinking=False)
    monkeypatch.setattr(httpx, "post", fake)
    llm_policy._call_gemini(SECRET, "drive")
    assert len(fake.bodies) == 1
    assert fake.bodies[0]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}


def test_the_vision_path_handles_the_same_model(monkeypatch):
    monkeypatch.setenv("HYDRA_GEMINI_MODEL", "gemma-4-26b-a4b-it")
    monkeypatch.delenv("HYDRA_GEMINI_VISION_MODEL", raising=False)
    fake = _Fake(reject_thinking=True)
    monkeypatch.setattr(httpx, "post", fake)
    out = llm_policy._call_gemini_vision(SECRET, "look", b"\x89PNG fake", "image/png")
    assert out == "{\"done\": true}"
    assert "thinkingConfig" not in fake.bodies[-1]["generationConfig"]


@pytest.mark.parametrize("path", ["text", "vision"])
def test_a_failed_call_never_puts_the_key_in_the_error(monkeypatch, path):
    monkeypatch.setenv("HYDRA_GEMINI_MODEL", "gemini-2.5-flash")
    monkeypatch.setattr(httpx, "post", _Fake(reject_thinking=False, fail_status=500))
    with pytest.raises(Exception) as exc:
        if path == "text":
            llm_policy._call_gemini(SECRET, "drive")
        else:
            llm_policy._call_gemini_vision(SECRET, "look", b"\x89PNG fake", "image/png")
    assert SECRET not in str(exc.value)
    assert "500" in str(exc.value)
