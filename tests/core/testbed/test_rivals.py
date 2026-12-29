"""The rival adapters' own logic; no rival product, model or network is needed."""

from __future__ import annotations

from typing import Any

import pytest

from benchmarks.live.tasks import Task
from benchmarks.rivals import firecrawl_local, live
from benchmarks.rivals.rival_common import extract_json, isolate


def test_firecrawl_attempts_only_what_reading_can_do() -> None:
    for task_id in ("read-shop-mug", "extract-portal-bills", "heldout-water-bills", "pub-webmcp-navigator",
                    "blind-vet-dose"):
        assert firecrawl_local.not_attempted(task_id) is None
    for task_id in ("write-shop-mug", "pub-graphql-book", "pub-openapi-renew", "pub-notes-api",
                    "blind-school-absence"):
        assert firecrawl_local.not_attempted(task_id).startswith("not attempted")
    for task_id in ("blind-vet-dose", "blind-school-absence"):
        assert "unknown task" not in (firecrawl_local.not_attempted(task_id) or "")


def test_firecrawl_pages_are_listed_once_with_their_address() -> None:
    page = {"markdown": "Mug CHF 1", "metadata": {"url": "http://shop/"}}
    assert firecrawl_local.page_text([page, page, {"metadata": {}}]) == "## http://shop/\nMug CHF 1"


def test_a_rival_gets_no_credential_from_the_environment(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    before = dict(os.environ)
    monkeypatch.setenv("SOME_TOKEN", "x")
    try:
        isolate(tmp_path)
        assert "SOME_TOKEN" not in os.environ and os.environ["HOME"] == str(tmp_path / "home")
    finally:
        os.environ.clear()
        os.environ.update(before)
    assert extract_json('Done: {"a": 1}.') == {"a": 1}


def test_hosted_answers_are_scored_like_the_live_run() -> None:
    task = Task("t", "https://example.test/", "The price?", lambda get: "51.77")

    def send(method: str, url: str, headers: dict[str, str], body: Any, timeout: float) -> Any:
        assert body["browser_profile"] == "lite" and body["proxy_config"] == {"enabled": False}
        return {"status": "COMPLETED", "result": {"answer": "£51.77"}, "num_of_steps": 2}

    out = live.run_task("tinyfish", task, "k3y", 5, send, read=lambda url: "")
    assert out["passed"] and out["got"] == ["£51.77"]


def test_a_hosted_system_without_its_key_is_skipped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in live.KEYS.values():
        monkeypatch.delenv(name, raising=False)
    live.main([])
    assert capsys.readouterr().out.splitlines() == [
        "firecrawl_cloud: skipped, FIRECRAWL_API_KEY is not set",
        "tinyfish: skipped, TINYFISH_API_KEY is not set",
    ]
