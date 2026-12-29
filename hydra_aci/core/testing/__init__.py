"""In-memory fakes and record factories for every port in :mod:`hydra_aci.core.ports`.

``state``: clock, ids, event sink, store, kernel, leases, rate limiter.
``io``: gate, egress, page and browser host, model, extractor, retriever,
person, vault, verifier, executor.
``factories``: valid capabilities, elements, values and evidence.
Unit tests only: nothing here touches the network or a browser.
"""

from .factories import make_capability, make_element, make_evidence, make_key, make_param, make_timed
from .io import (FakeBrowserHost, FakeEgress, FakeExtractor, FakeModelProvider, FakePage, FakePauseChannel,
                 FakeRetriever, FakeVault, ScriptedExecutor, ScriptedGate, ScriptedVerifier, option)
from .state import (START, FakeClock, MemoryKernel, MemoryLeases, MemoryRateLimiter, MemoryStore, RecordingSink,
                    SequentialIds)

__all__ = [
    "START", "FakeClock", "SequentialIds", "RecordingSink", "MemoryStore", "MemoryKernel", "MemoryLeases",
    "MemoryRateLimiter", "ScriptedGate", "FakeEgress", "FakePage", "FakeBrowserHost", "FakeModelProvider",
    "FakeExtractor", "FakeRetriever", "FakePauseChannel", "FakeVault", "ScriptedVerifier", "ScriptedExecutor",
    "option", "make_capability", "make_element", "make_evidence", "make_key", "make_param", "make_timed",
]
