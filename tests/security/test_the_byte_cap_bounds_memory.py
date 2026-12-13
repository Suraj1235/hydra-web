"""`max_bytes` discarded bytes it had already paid for.

`_fetch_unbounded` did `bytes(response.content[:limit])` -- and `.content` means
httpx has ALREADY pulled the whole body into memory. So the cap bounded what the
caller was HANDED, never what was allocated. A hostile host could force an
allocation bounded only by `_DOCUMENT_TOTAL_TIMEOUT_SECONDS` times its own
bandwidth, per request, and the static rung asks for a 32 MB cap.

MEASURED LIVE against https://www.python.org/ftp/python/3.12.0/Python-3.12.0.tgz
(~26 MB) with a 1 MB cap, `tracemalloc` peak:

    26 MB body, 1 MB cap   bytes=1,000,000  truncated=True   PEAK=57.4 MB
    robots.txt (control)   bytes=      537  truncated=False  PEAK= 0.2 MB

57.4 MB peak for a 1 MB result -- more than twice the body, because it is
buffered and then copied. This was diagnosed at the CALLER
(`fetch_ladder.py:2531`) which recorded that nothing at that layer could fix it
and named the seam: a streaming read in `_fetch_unbounded`.

THE CONTRACT, and it is deliberately the smallest one that works: when a cap is
given, `_send` reads at most `cap + 1` bytes. The caller's existing truncation
logic -- `body = content[:limit]`, `truncated = len(content) > limit` -- then
keeps working unchanged and keeps reporting truncation honestly, because that
one extra byte is exactly the evidence that there was more. No new signal, no
second owner for the truncation decision.

⚠ THESE TESTS DRIVE REAL httpx VIA `MockTransport`, not a hand-written stub.
A stub that invents `client.stream()` cannot detect that the real API differs --
that is how a previous fix in this repo passed its tests and did nothing.
"""

from __future__ import annotations

import httpx
import pytest

from hydra_aci.egress import EgressPolicy

_URL = "https://example.invalid/big.bin"
_CHUNK = 1_000_000
_CHUNKS = 26  # ~26 MB, the size of the live body above


def _streaming_transport(pulled: list[int], *, chunks: int = _CHUNKS):
    """A real httpx transport whose body is produced lazily, counting chunks."""

    async def _body():
        for index in range(chunks):
            pulled.append(index)
            yield b"x" * _CHUNK

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_body())

    return httpx.MockTransport(_handler)


@pytest.mark.asyncio
async def test_a_capped_read_stops_pulling_the_body() -> None:
    """THE MEASURED CASE: 26 MB pulled to satisfy a 1 MB cap."""
    pulled: list[int] = []
    async with httpx.AsyncClient(transport=_streaming_transport(pulled)) as client:
        response = await EgressPolicy._send(
            client, "GET", _URL, {}, prefer_get=False, max_bytes=1000
        )

    assert len(pulled) <= 2, (
        f"{len(pulled)} MB-sized chunks were pulled off the wire to satisfy a "
        "1000-byte cap"
    )
    assert len(response.content) <= 1001, len(response.content)


@pytest.mark.asyncio
async def test_the_cap_keeps_one_byte_of_evidence_that_there_was_more() -> None:
    """The caller decides truncation with `len(content) > limit`, so a capped
    read must hand back cap+1 when the body is longer -- otherwise a body that
    is exactly the cap becomes indistinguishable from one that was cut."""
    pulled: list[int] = []
    async with httpx.AsyncClient(transport=_streaming_transport(pulled)) as client:
        response = await EgressPolicy._send(
            client, "GET", _URL, {}, prefer_get=False, max_bytes=500
        )

    assert len(response.content) == 501, (
        f"{len(response.content)} bytes back for a 500-byte cap over a longer "
        "body -- the caller can no longer tell it was truncated"
    )


@pytest.mark.asyncio
async def test_a_body_under_the_cap_arrives_whole() -> None:
    """THE CAPABILITY: an ordinary document must be unaffected."""
    payload = b"city,price\nParis,42\n"

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload, headers={"X-Kind": "csv"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        response = await EgressPolicy._send(
            client, "GET", _URL, {}, prefer_get=False, max_bytes=1_000_000
        )

    assert response.content == payload
    assert response.status_code == 200
    assert response.headers.get("X-Kind") == "csv", "headers were lost"


@pytest.mark.asyncio
async def test_no_cap_means_the_old_path_exactly() -> None:
    """THE CONTROL, and it is what proves the test above discriminates: with no
    cap the whole body is pulled, which is both the previous behaviour and what
    every other caller of `_send` still gets."""
    pulled: list[int] = []
    async with httpx.AsyncClient(transport=_streaming_transport(pulled, chunks=4)) as client:
        response = await EgressPolicy._send(
            client, "GET", _URL, {}, prefer_get=False
        )

    assert len(pulled) == 4, f"only {len(pulled)} of 4 chunks pulled with no cap"
    assert len(response.content) == 4 * _CHUNK
