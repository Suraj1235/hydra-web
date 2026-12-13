"""The harness-facing SKILL.md must teach the things that measurably go wrong.

Every assertion below traces to a live failure observed on 2026-08-02, not to a
style preference:

  * a compare-across-platforms goal read ONE page, re-queried it three times and
    gave up while four resolved platforms sat unused -- and the old wording
    ("never repeat an identical read") reads like a reason NOT to open a second
    source;
  * Eventbrite compiled 236 tools with 41 admitted and 195 DROPPED, so "the tool
    I need isn't listed" is routine -- a harness told only that refresh handles
    staleness cannot recover it;
  * github/signup and wine.com answer 403 in ~770 bytes with no captcha widget,
    and travelocity answered 429; retrying those is wasted budget;
  * C26 uploads and downloads real files, which the skill never mentioned.
"""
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


def test_it_explains_that_the_menu_is_truncated():
    t = _text()
    assert "truncat" in t or "did not fit" in t or "dropped" in t


def test_it_says_how_to_recover_a_tool_that_is_missing():
    t = _text()
    assert "hydra_refresh" in t
    assert "query" in t


def test_it_teaches_not_to_thrash_a_door_level_block():
    t = _text()
    assert "403" in t or "429" in t


def test_it_mentions_file_upload_and_download():
    t = _text()
    assert "attachment" in t or "upload" in t
    assert "download" in t


def test_it_still_covers_the_safety_contract():
    """Nothing added may displace the handback rules."""
    t = _text()
    assert "pending_human" in t
    assert "verbatim" in t
    for secret in ("password", "mfa", "token"):
        assert secret in t


def test_it_stays_a_system_prompt_not_a_manual():
    """Length costs on every call -- keep it tight."""
    lines = SKILL.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 120, f"skill grew to {len(lines)} lines"
