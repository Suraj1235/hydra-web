"""Contract tests for the persistent MCP connection pool (Task 10 Wave 2).

These describe the pool behavior that kills the process-per-call
anti-pattern in ``hydra_aci.mcp_app_bridge.MCPAppClient``: one supervised
process/handshake per ``(trust identity, auth scope)``, reused across many
calls, with trust re-validated on every checkout and a hard close_all().

The transport layer (``hydra_aci.mcp_client.transports``) is a separate wave
of work and is still a stub, so these tests inject a fake transport factory
("fake spawner") that implements the same surface
(``initialize``/``list_tools``/``call_tool``/``close``, plus the optional
``is_healthy`` hook the pool consults) and counts how many times it is
invoked. This exercises ``ConnectionPool`` in complete isolation from the
real subprocess/wire-protocol implementation.
"""

import pytest

from hydra_aci.mcp_app_bridge import MCPAppSpec
from hydra_aci.mcp_client import ConnectionPool, MCPPoolTrustError
from hydra_aci.trust import MCPTrustStore


class FakeTransport:
    """A fake :class:`~hydra_aci.mcp_client.transports.Transport`.

    Records call counts so tests can assert the pool spawns/initializes at
    most once per live connection, and exposes a settable ``alive`` flag so
    tests can simulate a process dying between calls.
    """

    def __init__(self, spec, decision, *, timeout=8.0):
        self.spec = spec
        self.decision = decision
        self.timeout = timeout
        self.initialize_calls = 0
        self.call_tool_calls = 0
        self.closed = False
        self.alive = True

    async def initialize(self):
        self.initialize_calls += 1
        return {"serverInfo": {"name": self.spec.name}}

    async def list_tools(self):
        return [{"name": "ping", "description": "ping", "inputSchema": {}}]

    async def call_tool(self, name, arguments):
        self.call_tool_calls += 1
        return {"content": [{"type": "text", "text": "pong"}], "isError": False}

    async def close(self):
        self.closed = True

    def is_healthy(self):
        return self.alive and not self.closed


class FakeSpawner:
    """A fake transport factory: records every construction it is asked to do."""

    def __init__(self):
        self.spawn_count = 0
        self.transports = []

    def __call__(self, spec, decision, *, timeout=8.0):
        self.spawn_count += 1
        transport = FakeTransport(spec, decision, timeout=timeout)
        self.transports.append(transport)
        return transport


def _spec(*, args=None):
    return MCPAppSpec(name="counter", command="fake-mcp-server", args=list(args or ["--serve"]))


def _decision(tmp_path, spec):
    store = MCPTrustStore(path=tmp_path / "trust.json")
    return store.approve(spec.trust_subject(), reason="pool fixture")


@pytest.mark.asyncio
async def test_pool_reuses_one_process_and_one_initialize_across_many_calls(tmp_path):
    spec = _spec()
    decision = _decision(tmp_path, spec)
    spawner = FakeSpawner()

    pool = ConnectionPool(transport_factory=spawner)
    first = await pool.get(spec, decision)
    for _ in range(5):
        again = await pool.get(spec, decision)
        assert again is first

    assert spawner.spawn_count == 1
    assert first.transport.initialize_calls == 1

    result = await first.transport.call_tool("ping", {})
    assert result["content"][0]["text"] == "pong"
    assert first.transport.call_tool_calls == 1

    await pool.close_all()


@pytest.mark.asyncio
async def test_pool_get_revalidates_trust_identity_on_every_checkout(tmp_path):
    spec = _spec()
    decision = _decision(tmp_path, spec)
    spawner = FakeSpawner()

    pool = ConnectionPool(transport_factory=spawner)
    await pool.get(spec, decision)
    assert spawner.spawn_count == 1

    drifted_spec = MCPAppSpec(name="counter", command=spec.command, args=[*spec.args, "--extra-flag"])

    with pytest.raises(MCPPoolTrustError):
        await pool.get(drifted_spec, decision)

    # Denial must happen before anything is spawned or reused for the drifted spec.
    assert spawner.spawn_count == 1
    assert len(pool) == 1

    await pool.close_all()


@pytest.mark.asyncio
async def test_pool_close_all_kills_every_pooled_process(tmp_path):
    spec = _spec()
    decision = _decision(tmp_path, spec)
    spawner = FakeSpawner()

    pool = ConnectionPool(transport_factory=spawner)
    connection = await pool.get(spec, decision)

    await pool.close_all()

    assert len(pool) == 0
    assert connection.transport.closed is True
    assert not await connection.is_healthy()


@pytest.mark.asyncio
async def test_pool_separates_connections_by_auth_scope(tmp_path):
    spec = _spec()
    decision = _decision(tmp_path, spec)
    spawner = FakeSpawner()

    pool = ConnectionPool(transport_factory=spawner)
    default_scope = await pool.get(spec, decision)
    other_scope = await pool.get(spec, decision, auth_scope="tenant-b")

    assert default_scope is not other_scope
    assert len(pool) == 2
    assert spawner.spawn_count == 2

    await pool.close_all()


@pytest.mark.asyncio
async def test_pool_restarts_a_dead_connection_on_next_get(tmp_path):
    spec = _spec()
    decision = _decision(tmp_path, spec)
    spawner = FakeSpawner()

    pool = ConnectionPool(transport_factory=spawner)
    first = await pool.get(spec, decision)
    assert spawner.spawn_count == 1

    # Simulate the underlying process dying without the pool being told.
    first.transport.alive = False

    second = await pool.get(spec, decision)

    assert second is not first
    assert spawner.spawn_count == 2
    assert first.transport.closed is True
    assert second.transport.initialize_calls == 1
    assert len(pool) == 1

    await pool.close_all()


@pytest.mark.asyncio
async def test_pool_close_all_closes_every_transport_even_if_one_raises(tmp_path):
    spec = _spec()
    decision = _decision(tmp_path, spec)
    other_decision = _decision(tmp_path, _spec(args=["--serve", "--other"]))
    spawner = FakeSpawner()

    pool = ConnectionPool(transport_factory=spawner)
    await pool.get(spec, decision)
    second_connection = await pool.get(_spec(args=["--serve", "--other"]), other_decision, auth_scope="tenant-b")

    async def _boom():
        raise RuntimeError("close failed")

    spawner.transports[0].close = _boom

    await pool.close_all()

    assert len(pool) == 0
    assert second_connection.transport.closed is True
