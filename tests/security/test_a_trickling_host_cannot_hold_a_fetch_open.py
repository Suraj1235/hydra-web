"""DOC-43 -- "don't hang forever on a huge/slow document host".

MEASURED PREMISE. ``EgressPolicy.fetch``'s ``timeout=10.0`` is handed straight
to ``httpx.AsyncClient(timeout=...)``, where the read component means "the
longest gap between two chunks", NOT "the longest this request may take". A
host that sends sixteen bytes every two seconds never trips it. Against a local
trickle server that does exactly that, a fetch nominally bounded at 10.0s
returned after **61.3 seconds** -- and 61.3s is only what 30 chunks cost;
the same server sending 30,000 chunks holds the connection for sixteen hours.

That is an unbounded await on a third party's cooperation, in the one code path
(``_fetch_raw_uncached``) that raises the size cap to 32 MB precisely because it
expects large documents.

The bound is stated, not implied: ``EgressPolicy.fetch(total_timeout=...)``.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from hydra_aci.data import fetch_ladder
from hydra_aci.egress import EgressGrant, EgressPolicy


async def _serve_trickle(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Answer 200 and then dribble a chunked body forever-ish.

    Every gap is well under any per-read timeout, which is the whole point:
    the host is never idle long enough to look broken.
    """
    try:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n"
        )
        await writer.drain()
        while True:
            await asyncio.sleep(0.2)
            writer.write(b"10\r\n" + b"x" * 16 + b"\r\n")
            await writer.drain()
    except Exception:  # noqa: BLE001 - the client hanging up is the success path
        pass
    finally:
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


def _loopback_policy() -> EgressPolicy:
    return EgressPolicy(
        grant=EgressGrant.from_values(hosts=["127.0.0.1"], networks=["127.0.0.0/8"])
    )


@pytest.mark.asyncio
async def test_a_trickling_host_cannot_hold_a_fetch_open_past_its_total_bound():
    server = await asyncio.start_server(_serve_trickle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        started = time.monotonic()
        with pytest.raises(Exception) as raised:
            await _loopback_policy().fetch(
                "GET", f"http://127.0.0.1:{port}/slow.pdf", total_timeout=1.5
            )
        elapsed = time.monotonic() - started
    finally:
        server.close()
        await server.wait_closed()

    # The bound is 1.5s; anything under 10s already proves the per-read timeout
    # was not what stopped it, and the generous ceiling keeps a loaded CI box
    # from turning a real bound into a flake.
    assert elapsed < 8.0, f"total_timeout did not bound the request: {elapsed:.1f}s"
    assert "1.5" in str(raised.value) or isinstance(raised.value, asyncio.TimeoutError)


@pytest.mark.asyncio
async def test_the_document_fetch_states_its_own_total_bound():
    """The 32 MB document rung is the path that most needs the bound, and a
    bound that exists but is never passed is not a bound.
    """
    captured: dict[str, object] = {}

    class _Recorder:
        async def fetch(self, method, url, **kwargs):
            captured.update(kwargs)
            raise RuntimeError("stop here -- only the arguments are under test")

    ladder = fetch_ladder.FetchLadder()
    sdk = type("_Sdk", (), {"config": None})()
    ladder._get_egress_policy = lambda _sdk: _Recorder()  # type: ignore[assignment]
    ladder._get_robots_policy = lambda _sdk: type(  # type: ignore[assignment]
        "_R", (), {"allowed": staticmethod(lambda _url: _allow())}
    )()
    ladder._get_rate_limiter = lambda _sdk: type(  # type: ignore[assignment]
        "_L", (), {"acquire": staticmethod(lambda _domain: _allow())}
    )()

    await ladder._fetch_raw_uncached("https://example.com/big.pdf", sdk)

    assert captured["max_bytes"] == fetch_ladder._MAX_DOCUMENT_BYTES
    assert captured["total_timeout"] == fetch_ladder._DOCUMENT_TOTAL_TIMEOUT_SECONDS
    # An explicit number, and one a human can defend -- not "generous".
    assert 30.0 <= float(fetch_ladder._DOCUMENT_TOTAL_TIMEOUT_SECONDS) <= 180.0


async def _allow() -> bool:
    return True
