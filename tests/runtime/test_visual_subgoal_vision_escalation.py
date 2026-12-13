"""Hermetic regression test modelling the LIVE C22 visual-sub-goal failure.

Before the fix, a run whose only verified evidence was a captured image (a
screenshot .path) could never derive a textual answer from it: there was no
vision entry point anywhere in the repo, so the visual sub-goal could not take
its canonical path. These tests exercise the orchestrator escalation site
(``_derive_answer_from_image`` + ``_last_image_evidence_path``) fully
hermetically -- no network, no browser -- with ``async_call_llm_vision`` stubbed.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import hydra_aci.llm_policy as policy
from hydra_aci.runtime.orchestrator import (
    HydraOrchestrator,
    _last_image_evidence_path,
)


def _screenshot_history(image_path: str) -> list[dict]:
    """A history whose last verified step is a screenshot with a saved .path
    and NO extractable text (exactly the visual-sub-goal evidence shape)."""
    return [
        {
            "status": "completed",
            "success": True,
            "tool": "screenshot",
            "output": {"path": image_path},
            "result": {"path": image_path},
            "trace": [
                {
                    "action": "screenshot",
                    "result": {"path": image_path},
                    "status": "success",
                }
            ],
        }
    ]


def test_last_image_evidence_path_finds_screenshot_path(tmp_path) -> None:
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG-bytes")
    history = _screenshot_history(str(img))
    assert _last_image_evidence_path(history) == str(img)


def test_last_image_evidence_path_ignores_failed_and_textual_steps() -> None:
    # A failed screenshot step and a plain text step both yield no image path.
    assert _last_image_evidence_path([]) is None
    assert (
        _last_image_evidence_path(
            [{"status": "failed", "trace": [{"action": "screenshot", "result": {"path": "x.png"}}]}]
        )
        is None
    )
    assert (
        _last_image_evidence_path(
            [{"status": "completed", "success": True, "trace": [{"action": "extract_content", "result": {"content": "hi"}}]}]
        )
        is None
    )


@pytest.mark.asyncio
async def test_vision_escalation_derives_answer_from_screenshot(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-canary")
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG-real-bytes")

    seen: dict = {}

    async def fake_vision(prompt, image_bytes, mime_type="image/png", *, vault=None):
        seen.update(prompt=prompt, image_bytes=image_bytes, mime_type=mime_type, vault=vault)
        return "  The dial reads 42.  "

    monkeypatch.setattr(policy, "async_call_llm_vision", fake_vision)

    sentinel_vault = object()
    orch = HydraOrchestrator(SimpleNamespace(vault=sentinel_vault))  # type: ignore[arg-type]
    answer = await orch._derive_answer_from_image(
        "What number does the dial read?", _screenshot_history(str(img))
    )

    assert answer == "The dial reads 42."
    # The captured image bytes and its mime were passed through, and the H6
    # vault was threaded so the key stays JIT inside H6.
    assert seen["image_bytes"] == b"\x89PNG-real-bytes"
    assert seen["mime_type"] == "image/png"
    assert seen["vault"] is sentinel_vault
    assert "What number does the dial read?" in seen["prompt"]


@pytest.mark.asyncio
async def test_vision_escalation_noop_without_gemini_key(monkeypatch, tmp_path) -> None:
    # Baseline (local OCR) stays: with no gemini key the visual sub-goal simply
    # remains answerless and NO vision call is attempted.
    for key in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HYDRA_LLM_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    img = tmp_path / "shot.png"
    img.write_bytes(b"data")

    called = False

    async def fake_vision(*args, **kwargs):
        nonlocal called
        called = True
        return "should-not-run"

    monkeypatch.setattr(policy, "async_call_llm_vision", fake_vision)
    orch = HydraOrchestrator(SimpleNamespace(vault=None))  # type: ignore[arg-type]
    answer = await orch._derive_answer_from_image("q", _screenshot_history(str(img)))

    assert answer is None
    assert called is False


@pytest.mark.asyncio
async def test_vision_escalation_noop_when_no_image_evidence(monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-canary")
    called = False

    async def fake_vision(*args, **kwargs):
        nonlocal called
        called = True
        return "x"

    monkeypatch.setattr(policy, "async_call_llm_vision", fake_vision)
    orch = HydraOrchestrator(SimpleNamespace(vault=None))  # type: ignore[arg-type]
    history = [
        {"status": "completed", "success": True, "trace": [{"action": "extract_content", "result": {"content": "text"}}]}
    ]
    assert await orch._derive_answer_from_image("q", history) is None
    assert called is False
