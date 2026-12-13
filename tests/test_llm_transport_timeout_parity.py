"""The API driver pathway must not be given a tighter transport timeout than the
keyless one.

PATHWAY ASYMMETRY, measured: `_call_openai` defaulted to a 20s httpx timeout while
`_call_claude_code` defaults to 120s (HYDRA_CLAUDE_TIMEOUT). On a realistic
12,579-char board prompt the FIRST call to Kimi-K2.7-Code took 9.2s on one run and
27.6s on another -- so the 20s default kills a legitimate heavy turn outright. httpx
then raises, the decision dies, and the agent loop sees a dead step: exactly the
"Kimi fails where claude-code succeeds" shape, with no per-class cause.

Only the FIRST call was affected: the escalated retry already used max(timeout, 60).

A longer transport timeout is safe here specifically because the agent loop now clamps
each driver await to the wall budget that remains (the c6a4e00 fix), so a slow or hung
endpoint can no longer consume a run's whole budget -- the loop stops on its own typed
terminal and keeps partial progress. Without that clamp this change would have been
reckless; with it, the transport timeout should reflect how long a real heavy turn
takes rather than being the thing that truncates it.
"""
from __future__ import annotations

import os

from hydra_aci import llm_policy


def _openai_default_timeout() -> float:
    """The default httpx timeout `_call_openai` would use with no override.

    Saves and restores EVERY env var it touches. The first version set
    HYDRA_LLM_BASE_URL without cleanup and leaked it into the rest of the session,
    which changed backend routing and broke an unrelated precedence test -- a test
    that pollutes global state is worse than no test.
    """
    saved_timeout = os.environ.pop("HYDRA_LLM_TIMEOUT", None)
    saved_base = os.environ.get("HYDRA_LLM_BASE_URL")
    try:
        captured: dict = {}

        class _Resp:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "model": "m",
                    "usage": {},
                    "choices": [
                        {"message": {"content": '{"tool":"read_page","args":{}}'},
                         "finish_reason": "stop"}
                    ],
                }

        import httpx

        real_post = httpx.post

        def fake_post(url, json=None, headers=None, timeout=None):
            captured["timeout"] = timeout
            return _Resp()

        httpx.post = fake_post
        try:
            os.environ["HYDRA_LLM_BASE_URL"] = "https://example.test/v1/chat/completions"
            llm_policy._call_openai("k", "prompt")
        finally:
            httpx.post = real_post
        return float(captured["timeout"])
    finally:
        if saved_timeout is not None:
            os.environ["HYDRA_LLM_TIMEOUT"] = saved_timeout
        if saved_base is None:
            os.environ.pop("HYDRA_LLM_BASE_URL", None)
        else:
            os.environ["HYDRA_LLM_BASE_URL"] = saved_base


def test_first_call_timeout_covers_a_real_heavy_turn():
    """27.6s was measured live on a 12,579-char prompt; 20s would have killed it."""
    assert _openai_default_timeout() >= 60.0, (
        "the API path's first call is capped below the measured cost of a heavy "
        "board turn (27.6s live), so legitimate decisions die as transport errors"
    )


def test_api_path_is_not_tighter_than_the_keyless_path():
    """Parity: whatever budget the keyless route gets, the API route should not be
    given dramatically less for the same work."""
    keyless_default = float(os.environ.get("HYDRA_CLAUDE_TIMEOUT", "120"))
    assert _openai_default_timeout() >= keyless_default, (
        "the API pathway is still handed a tighter transport timeout than the "
        "keyless pathway for the identical prompt"
    )


def test_env_override_still_wins(monkeypatch):
    monkeypatch.setenv("HYDRA_LLM_TIMEOUT", "5")
    monkeypatch.setenv("HYDRA_LLM_BASE_URL", "https://example.test/v1/chat/completions")

    captured: dict = {}

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"model": "m", "usage": {}, "choices": [
                {"message": {"content": '{"tool":"read_page","args":{}}'}, "finish_reason": "stop"}]}

    import httpx

    monkeypatch.setattr(
        httpx, "post",
        lambda url, json=None, headers=None, timeout=None: (
            captured.__setitem__("timeout", timeout) or _Resp()
        ),
    )
    llm_policy._call_openai("k", "prompt")
    assert captured["timeout"] == 5.0
