"""A 4xx JSON body is a refusal, not structured content.

`_from_api` (fetch_ladder.py:1298-1326) checks the content-type and that the
body parses as JSON, and **never checks `response.status_code`**. It stamps the
status into provenance and returns the payload as `FetchResult.data`.

`_from_static` already has this guard (fetch_ladder.py:1382-1388) and
`status_is_servable` (data/provenance.py:164-188) is the named owner of the
rule -- its own docstring calls it "ONE owner for a rule two paths need" and
names this exact case: *"a GitHub `403 {"message": "API rate limit exceeded"}`
... never masquerades as a goal-sufficient result."* A third path needs it and
does not call it, so this reuses the owner rather than adding a second check.

MEASURED LIVE before writing this (the premise, not a theory):

    GET https://api.github.com/user            -> 401, application/json
        ladder.fetch_structured -> method='api' status=401
        data={"message": "Requires authentication", ...}   SERVED AS CONTENT

    GET https://api.github.com/repos/python/cpython -> 200, real data (control)

BLAST RADIUS MEASURED: all four `fetch_structured` consumers already handle a
`None` decline -- `orchestrator.py:528` (`result is not None`), `:1155`
(`if structured else None`), `sdk.py:2623` (`structured is not None and ...`),
`sdk.py:2691` (`if fetch_result is None ... return None`). `sdk.py` even
re-checks `_direct_fetch_status_ok` downstream, so the rung is currently LESS
strict than the mount path consuming it, while the two orchestrator callers have
no re-check at all.

⚠ A MISSING status stays servable. The cache rung carries no status (it is a
re-probe-verified snapshot) and the reader proxy stamps its own 200 -- that is
`status_is_servable`'s documented contract and this must not narrow it.
"""

from __future__ import annotations

import pytest

from hydra_aci.data.fetch_ladder import FetchLadder


class _Response:
    """The shape `_get_raw` returns: status, headers, text, url."""

    def __init__(self, status: int, body: str, ctype: str = "application/json"):
        self.status_code = status
        self.text = body
        self.url = "https://api.example.com/thing"
        self.headers = {"content-type": ctype}


async def _call(ladder: FetchLadder, url: str):
    """`_from_api` is keyword-only after `url` (fetch_ladder.py:1272-1281).
    Checked, not assumed -- guessing it cost a test run."""
    return await ladder._from_api(
        url, sdk=None, session_id=None, want="markdown",
        schema=None, authenticated=False, _shared={},
    )


def _ladder_returning(response) -> FetchLadder:
    ladder = FetchLadder()

    async def _stub(_url, _sdk, _shared):
        return response

    ladder._get_raw = _stub  # type: ignore[assignment]
    return ladder


@pytest.mark.asyncio
async def test_a_401_json_refusal_is_declined() -> None:
    """THE DEFECT, in the exact shape GitHub returns."""
    body = '{"message": "Requires authentication", "status": "401"}'
    ladder = _ladder_returning(_Response(401, body))
    assert await _call(ladder, "https://api.github.com/user") is None


@pytest.mark.asyncio
async def test_a_403_rate_limit_body_is_declined() -> None:
    """The case `status_is_servable`'s own docstring names."""
    body = '{"message": "API rate limit exceeded for 1.2.3.4"}'
    ladder = _ladder_returning(_Response(403, body))
    assert await _call(ladder, "https://api.github.com/repos/x/y") is None


@pytest.mark.asyncio
async def test_a_500_json_error_is_declined() -> None:
    ladder = _ladder_returning(_Response(500, '{"error": "internal"}'))
    assert await _call(ladder, "https://api.example.com/x") is None


@pytest.mark.asyncio
async def test_a_200_json_body_is_still_served() -> None:
    """THE CONTROL. This rung is the structured-first fast path; breaking it
    would cost far more than the defect."""
    ladder = _ladder_returning(_Response(200, '{"full_name": "python/cpython"}'))
    result = await _call(ladder, "https://api.github.com/repos/python/cpython")
    assert result is not None
    assert result.data == {"full_name": "python/cpython"}
    assert result.provenance.method == "api"


@pytest.mark.asyncio
async def test_a_204_and_299_are_served() -> None:
    """The bound is 2xx, not literally 200."""
    for status in (204, 299):
        ladder = _ladder_returning(_Response(status, '{"ok": true}'))
        assert await _call(ladder, "https://api.example.com/x") is not None


@pytest.mark.asyncio
async def test_a_missing_status_is_still_served() -> None:
    """`status_is_servable`'s documented contract: absence is servable, because
    the cache rung carries no status. This fix must not narrow that."""

    class _NoStatus(_Response):
        def __init__(self):
            super().__init__(200, '{"ok": true}')
            self.status_code = None

    ladder = _ladder_returning(_NoStatus())
    assert await _call(ladder, "https://api.example.com/x") is not None
