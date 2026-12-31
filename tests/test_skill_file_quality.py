"""The harness-facing SKILL.md must teach the things that measurably go wrong."""
from __future__ import annotations

from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "claude-plugin" / "skills" / "hydra-operator" / "SKILL.md"


def _text() -> str:
    return SKILL.read_text(encoding="utf-8").lower()


def test_skill_file_exists_with_frontmatter():
    raw = SKILL.read_text(encoding="utf-8")
    assert raw.startswith("---"), "a skill needs YAML frontmatter"
    assert "name: hydra-operator" in raw
    assert "description:" in raw


def test_it_teaches_comparing_across_sources():
    t = _text()
    assert "compare" in t
    assert "more than one" in t or "second source" in t


def test_it_distinguishes_a_repeat_read_from_a_different_source():
    """The anti-thrash rule must not read as 'never read twice'."""
    t = _text()
    assert "different source" in t or "different site" in t or "another source" in t


def test_it_teaches_not_to_thrash_a_block():
    t = _text()
    assert "blocked" in t and "do not retry" in t


def test_it_still_covers_the_safety_contract():
    """Nothing added may displace the handback rules."""
    t = _text()
    assert "needs_confirmation" in t
    assert "verbatim" in t
    for secret in ("password", "mfa", "token"):
        assert secret in t


def test_it_stays_a_system_prompt_not_a_manual():
    """Length costs on every call -- keep it tight."""
    lines = SKILL.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 120, f"skill grew to {len(lines)} lines"
