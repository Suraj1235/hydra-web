"""A block page is not an answer, however much prose it contains.

`ActionExecutor._web_read` checked only `if not markdown.strip()`. So a page that
returns HTTP 403 WITH substantive body text was handed back as
`success: True` content, and Hydra could answer a question from a
"please verify you are human" interstitial.

Measured live (2026-08-03): `GET https://www.g2.com/` returns 403 with 1,704
bytes and 43 visible characters -- enough that `_looks_like_spa` says False, so
the static rung serves it as a normal FetchResult carrying `status=403`. That is
the shape this test encodes. (On stackoverflow.com the 403 body happens to have
zero visible text, so the SPA check catches it by luck -- which is exactly why
the luck should not be relied on.)

The correct rule already exists one module over and is already honoured by the
MOUNT path: `HydraSDK._direct_fetch_status_ok` -- "A *present* status must be
2xx, so a rate-limit/error body ... never masquerades as a goal-sufficient
structured result." This is a consistency fix, reusing that predicate rather
than writing a second one.

A missing status stays servable: the H8 cache rung carries no HTTP status, and
the reader proxy stamps 200 of its own.
"""
from __future__ import annotations

import asyncio

import pytest


class _Provenance:
    def __init__(self, status):
        self.status = status
        self.method = "static"
        self.source_url = "https://www.g2.com/"


class _Result:
    def __init__(self, markdown, status):
        self.markdown = markdown
        self.provenance = _Provenance(status)


def _executor(result):
    from hydra_aci.action_executor import ActionExecutor
    from hydra_aci.sdk import HydraSDK

    sdk = HydraSDK()
    executor = ActionExecutor(sdk)

    class _Ladder:
        async def fetch_document(self, url, *, sdk=None, authenticated=False):
            return result

    sdk._get_fetch_ladder = lambda: _Ladder()  # type: ignore[assignment]
    return executor


def _read(result, url="https://www.g2.com/"):
    return asyncio.run(_executor(result)._web_read({"url": url}))


# the measured g2.com body
_BLOCK_PAGE = "Please enable JS and disable any ad blocker"


def test_a_403_page_with_prose_is_not_readable_content():
    out = _read(_Result(_BLOCK_PAGE, 403))
    assert out["success"] is False, (
        "a 403 block page was returned as content -- Hydra can answer a question "
        "from a 'verify you are human' interstitial"
    )
    assert "no readable content for" in out["error"], (
        "must reuse the existing unrenderable phrasing so the browser escalation "
        "recognises it without an orchestrator change"
    )


@pytest.mark.parametrize("status", [401, 403, 429, 451, 500, 503])
def test_every_non_2xx_status_is_refused(status):
    assert _read(_Result("a body with real words in it", status))["success"] is False


def test_a_status_less_result_is_still_served():
    """The H8 cache rung carries no HTTP status -- it must stay servable."""
    out = _read(_Result("cached prose that answers the goal", None))
    assert out["success"] is True
    assert "cached prose" in out["content"]


def test_a_200_read_is_untouched():
    out = _read(_Result("the real page content", 200))
    assert out["success"] is True
    assert "the real page content" in out["content"]


def test_it_reuses_the_predicate_the_mount_path_already_uses():
    """One rule, not two copies that can drift apart."""
    from hydra_aci.sdk import HydraSDK

    ok = HydraSDK._direct_fetch_status_ok
    assert ok(_Provenance(200)) is True
    assert ok(_Provenance(403)) is False
    assert ok(_Provenance(None)) is True
