"""One URL that raises must not throw away the results of all the others.

`watch_pages` fans out over a list of pages and returns a per-URL report --
including a `failed` list, which is the design saying plainly that individual
URLs are expected to fail and be reported. Its docstring promises results are
"never silently dropped".

But the fan-out was:

    results = await asyncio.gather(*(_one(url) for url in watched))

with no `return_exceptions`, and `_one` leaves two calls unguarded:

    previous = self.archive.list_content_versions(...)      # sdk.py
    change   = describe_change(previous[0]["content_text"], ...)

`_capture_page_text` is documented as never raising and its failure is handled
(`ok: False`), so the guarded path is fine. The other two are not: a raise from
either propagates out of `gather` and **the entire call dies**, losing every URL
that already succeeded. Watch 20 pages, have the 7th hit a decode error in a
stored version, and the caller gets an exception instead of 19 good reports and
one honest failure.

This is a public capability -- reachable from the CLI (`commands.py`) and from
MCP as `hydra_watch_pages` -- so the caller is another agent, which is exactly
who cannot re-run 19 page captures to recover one bad row.

⚠ THE BOUND: a URL that succeeds must be reported EXACTLY as before. Turning a
success into a failure to make the fan-out safe would be a far worse trade, and a
failure must never be reported as `ok`.
"""

from __future__ import annotations

import pytest

from hydra_aci import HydraSDK


class _Archive:
    """`list_content_versions` raises for one URL, as a corrupt stored row would."""

    def __init__(self, poison: str = "") -> None:
        self.poison = poison

    def list_content_versions(self, url, tenant=None, limit=1):
        if self.poison and self.poison in url:
            raise RuntimeError("stored version row could not be decoded")
        return []


def _sdk(poison: str = "") -> HydraSDK:
    sdk = object.__new__(HydraSDK)
    sdk.archive = _Archive(poison)
    sdk._archive_tenant = lambda: "t"  # type: ignore[method-assign]

    async def _capture(url, cdp_url=None):
        return {"ok": True, "url": url, "text": f"text of {url}", "render": "static", "error": ""}

    def _record(url, text, render=""):
        return {"first_capture": True, "changed": False,
                "semantic_changed": False, "content_hash": "h"}

    sdk._capture_page_text = _capture  # type: ignore[method-assign]
    sdk._archive_content_version = _record  # type: ignore[method-assign]
    return sdk


URLS = ["https://a.example/1", "https://poison.example/2", "https://c.example/3"]


@pytest.mark.asyncio
async def test_the_other_urls_survive_one_that_raises() -> None:
    """THE DEFECT: one raising URL took the whole batch with it."""
    result = await _sdk(poison="poison.example").watch_pages(URLS)

    assert result["watched"] == 3, result
    assert {r["url"] for r in result["results"]} == set(URLS)


@pytest.mark.asyncio
async def test_the_failing_url_is_reported_as_failed() -> None:
    """The `failed` list is the contract; a raise has to land in it."""
    result = await _sdk(poison="poison.example").watch_pages(URLS)

    assert result["failed"] == ["https://poison.example/2"], result["failed"]


@pytest.mark.asyncio
async def test_the_failure_carries_a_reason() -> None:
    """A failure with no reason is a dead end for the agent that called this."""
    result = await _sdk(poison="poison.example").watch_pages(URLS)
    bad = next(r for r in result["results"] if "poison" in r["url"])

    assert bad["ok"] is False
    assert str(bad.get("error") or "").strip(), bad


@pytest.mark.asyncio
async def test_a_failure_is_never_reported_as_ok() -> None:
    """THE BOUND that matters most: silently counting a failed page as watched
    would be worse than the crash it replaces."""
    result = await _sdk(poison="poison.example").watch_pages(URLS)
    bad = next(r for r in result["results"] if "poison" in r["url"])

    assert bad.get("ok") is not True
    assert bad["url"] not in result["changed"]


@pytest.mark.asyncio
async def test_a_clean_batch_is_unchanged() -> None:
    """The common path must not move."""
    result = await _sdk().watch_pages(URLS)

    assert result["failed"] == []
    assert result["watched"] == 3
    assert all(r["ok"] for r in result["results"])
    assert all(r["first_capture"] for r in result["results"])


@pytest.mark.asyncio
async def test_the_successful_entries_keep_their_shape() -> None:
    """A success next to a failure must look exactly like a success alone."""
    mixed = await _sdk(poison="poison.example").watch_pages(URLS)
    clean = await _sdk().watch_pages(["https://a.example/1"])

    good = next(r for r in mixed["results"] if r["url"] == "https://a.example/1")
    assert set(good) == set(clean["results"][0]), (sorted(good), sorted(clean["results"][0]))
