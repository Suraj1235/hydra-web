"""A walled mount substituted a different SITE while the same one was readable.

MEASURED end-to-end on the WebVoyager Cambridge Dictionary tasks:

    sdk.mount('https://dictionary.cambridge.org/dictionary/english/serendipity')
    -> BrowserNavigationError: ... returned HTTP 403

    FetchLadder().fetch(same url)
    -> 36,739 chars, method=reader_proxy, status=200, real dictionary content

The browser is refused by Cloudflare; the BROWSERLESS ladder is not. But the
recovery chain for a walled mount runs:

    1. alternate destinations (a different site)
    2. _api_fallback_for_wall  (a different site)
    3. profile escalation      (the same site, but needs a configured profile)

Nothing tries the plain browserless read of THE SITE THE GOAL NAMED. So the run
answered a question about Cambridge Dictionary from `api.dictionaryapi.dev` --
correctly attributed, and still not what was asked for. Its definition of
"serendipity" was the general-dictionary one ("the occurrence and development of
events by chance in a happy or beneficial way") rather than Cambridge's ("the
fact of finding interesting or valuable things by chance").

Reading the requested site browserlessly is strictly better than answering from
a substitute, and it is cheaper than both the alternates and the profile
browser: one ladder call, nothing configured.

Deliberately reuses `_run_result_from_api_fallback` -- the same composition,
attribution and grounding the API fallback already goes through. The only new
thing is the attempt, placed before the substitution.
"""
from __future__ import annotations

import asyncio

from hydra_aci.runtime import orchestrator as orch

CAMBRIDGE = "https://dictionary.cambridge.org/dictionary/english/serendipity"
REAL = (
    "serendipity noun UK /ˌser.ənˈdɪp.ə.ti/ US /ˌser.ənˈdɪp.ə.t̬i/ "
    "the fact of finding interesting or valuable things by chance. "
) * 40  # comfortably longer than a block page
BLOCK = "Please enable cookies. Sorry, you have been blocked. " * 8


class _Ladder:
    def __init__(self, markdown: str):
        self._markdown = markdown
        self.asked: list = []

    async def fetch_document(self, url, sdk=None, authenticated=False, **kw):
        self.asked.append(url)
        return type("R", (), {"markdown": self._markdown, "links": []})()


class _SDK:
    def __init__(self, markdown: str):
        self.ladder = _Ladder(markdown)

    def _get_fetch_ladder(self):
        return self.ladder


def _read(markdown: str):
    sdk = _SDK(markdown)
    got = asyncio.run(orch._browserless_read_of_same_site(sdk, CAMBRIDGE))
    return sdk, got


def test_the_helper_exists():
    assert hasattr(orch, "_browserless_read_of_same_site"), (
        "a walled mount has no way to read the site it was actually asked for"
    )


def test_a_readable_site_is_served_from_the_same_url():
    """THE REGRESSION -- the browser is walled, the ladder is not."""
    sdk, got = _read(REAL)
    assert got is not None, "the browserless read of the named site was not attempted"
    assert got["args"]["url"] == CAMBRIDGE, "it read a different url"
    assert "finding interesting or valuable things by chance" in got["content"]
    assert sdk.ladder.asked == [CAMBRIDGE]


def test_the_result_has_the_shape_the_composer_expects():
    """Reuses the API-fallback composition, so it must match that contract."""
    _, got = _read(REAL)
    for key in ("tool", "status", "success", "executed", "args", "content"):
        assert key in got, f"missing {key}"
    assert got["success"] is True
    assert got["tool"] == "read_web_page"


def test_another_block_page_is_not_accepted():
    """The ladder can itself return a wall at HTTP 200. Substituting one block
    page for another would be worse than the API fallback it pre-empts."""
    _, got = _read(BLOCK)
    assert got is None


def test_an_empty_read_is_not_accepted():
    _, got = _read("")
    assert got is None


def test_a_missing_url_is_not_attempted():
    sdk = _SDK(REAL)
    assert asyncio.run(orch._browserless_read_of_same_site(sdk, "")) is None
    assert sdk.ladder.asked == []


def test_a_raising_ladder_is_not_fatal():
    """A walled mount is already a degraded path; the recovery must not raise."""

    class _Boom:
        def _get_fetch_ladder(self):
            raise RuntimeError("no ladder")

    assert asyncio.run(orch._browserless_read_of_same_site(_Boom(), CAMBRIDGE)) is None


def test_it_is_tried_before_substituting_a_different_site():
    """Ordering is the whole point: reading the site the goal NAMED must be
    attempted before any fallback to a different one."""
    import inspect

    src = inspect.getsource(orch.HydraOrchestrator._run_one_destination)
    same = src.find("_browserless_read_of_same_site")
    api = src.find("_api_fallback_for_wall")
    assert same != -1, "the same-site read is not wired into the walled path"
    assert api != -1
    assert same < api, (
        "the different-site API fallback is tried before reading the site the "
        "goal actually named"
    )
