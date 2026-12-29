"""Static proof that every fake implements its port: ``mypy`` checks these lines.

A port signature that changes without its fake changing fails type checking.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .. import ports
    from . import io, state

    def _check(clock: state.FakeClock, ids: state.SequentialIds, sink: state.RecordingSink,
               store: state.MemoryStore, kernel: state.MemoryKernel, leases: state.MemoryLeases,
               limiter: state.MemoryRateLimiter, gate: io.ScriptedGate, egress: io.FakeEgress,
               page: io.FakePage, host: io.FakeBrowserHost, model: io.FakeModelProvider,
               extractor: io.FakeExtractor, retriever: io.FakeRetriever, person: io.FakePauseChannel,
               vault: io.FakeVault, verifier: io.ScriptedVerifier, executor: io.ScriptedExecutor) -> None:
        _clock: ports.Clock = clock
        _ids: ports.IdSource = ids
        _sink: ports.EventSink = sink
        _store: ports.Store = store
        _kernel: ports.Kernel = kernel
        _leases: ports.LeaseTable = leases
        _limiter: ports.RateLimiter = limiter
        _gate: ports.RequestGate = gate
        _egress: ports.Egress = egress
        _page: ports.Page = page
        _host: ports.BrowserHost = host
        _model: ports.ModelProvider = model
        _extractor: ports.Extractor = extractor
        _retriever: ports.Retriever = retriever
        _person: ports.PauseChannel = person
        _vault: ports.SecretVault = vault
        _verifier: ports.Verifier = verifier
        _executor: ports.Executor = executor
        _callers: ports.CallerStore = store
        _servers: ports.ServerStore = store
