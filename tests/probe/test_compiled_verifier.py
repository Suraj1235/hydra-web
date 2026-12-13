"""Tests for :class:`hydra_aci.verifier.CompiledCapabilityVerifier`.

``CompiledCapabilityVerifier.verify_compiled`` is the Task 8 keystone: it
re-issues a compiled direct binding *out-of-browser* (``page=None``, the same
execution path ``hydra_aci.sdk._execute_registry_entry`` uses for direct
HTTP/API bindings) and only trusts the promotion if the fresh reply is
structurally equivalent to what H3 observed live in the browser.

These tests are hermetic: they use a lightweight ``_FakeExecutor`` that
implements the same ``async execute(page, meta, arguments, session_id)``
contract as ``hydra_aci.action_executor.ActionExecutor.execute`` (see
``hydra_aci/sdk.py:2965-2967`` -- ``result = await self.executor.execute(page,
meta, arguments, session_id)`` with ``page`` coming from
``getattr(enclave, "page", None)``), so no real browser or network call is
needed to prove the equivalence rule.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional


from hydra_aci.runtime.probe_types import ProbeObservation
from hydra_aci.verifier import CompiledCapabilityVerifier, VerifierResult


class _FakeExecutor:
    """Records every call and returns a canned out-of-browser HTTP result.

    Mirrors ``ActionExecutor.execute``'s return contract:
    ``{"success": bool, "content": str, "status_code": int}`` (see
    ``hydra_aci/action_executor.py:1759-1764``), or ``{"success": False,
    "error": ...}`` on failure.
    """

    def __init__(self, result: Optional[Dict[str, Any]] = None, *, raises: Optional[Exception] = None):
        self._result = result
        self._raises = raises
        self.calls: List[Dict[str, Any]] = []

    async def execute(self, page, meta, arguments, session_id):
        self.calls.append(
            {"page": page, "meta": dict(meta), "arguments": dict(arguments), "session_id": session_id}
        )
        if self._raises is not None:
            raise self._raises
        assert page is None, "verify_compiled must replay out-of-browser (page=None)"
        return self._result


def _observed(**overrides) -> ProbeObservation:
    defaults: Dict[str, Any] = dict(
        method="GET",
        url="https://shop.example/api/products",
        origin="https://shop.example",
        request_schema=None,
        response_schema={
            "type": "object",
            "properties": {"items": {"type": "array"}},
            "required": ["items"],
        },
        status_code=200,
        source_head="H3",
    )
    defaults.update(overrides)
    return ProbeObservation(**defaults)


def test_equivalent_replay_is_trusted():
    """A fresh out-of-browser replay whose JSON body still has the observed
    required field ``items`` (same type) is a verified, trusted promotion."""

    executor = _FakeExecutor(
        {
            "success": True,
            "status_code": 200,
            "content": '{"items": [{"id": 1, "name": "Widget"}]}',
        }
    )
    verifier = CompiledCapabilityVerifier()

    result = verifier.verify_compiled(
        _observed(),
        {"method": "GET", "url_template": "/api/products"},
        executor=executor,
        session_id="session-1",
    )

    assert isinstance(result, VerifierResult)
    assert result.status == "verified"
    assert result.passed is True
    assert result.evidence
    # Replayed out-of-browser: exactly one call, with no page attached.
    assert len(executor.calls) == 1
    assert executor.calls[0]["page"] is None
    assert executor.calls[0]["meta"]["method"] == "GET"
    assert executor.calls[0]["meta"]["url"] == "https://shop.example/api/products"


def test_replay_with_extra_optional_field_is_still_trusted():
    """New fields the fresh reply adds beyond what was observed are
    acceptable drift -- only a *missing or incompatible required* field
    should fail the equivalence check."""

    executor = _FakeExecutor(
        {
            "success": True,
            "status_code": 200,
            "content": '{"items": [], "total_count": 0}',
        }
    )
    verifier = CompiledCapabilityVerifier()

    result = verifier.verify_compiled(
        _observed(),
        {"method": "GET", "url_template": "/api/products"},
        executor=executor,
        session_id="session-1",
    )

    assert result.status == "verified"
    assert result.passed is True


def test_missing_required_field_is_untrusted():
    """The observed schema required ``items``; a replay whose body drops
    that field must never be trusted."""

    executor = _FakeExecutor(
        {
            "success": True,
            "status_code": 200,
            "content": '{"message": "no products configured"}',
        }
    )
    verifier = CompiledCapabilityVerifier()

    result = verifier.verify_compiled(
        _observed(),
        {"method": "GET", "url_template": "/api/products-v2"},
        executor=executor,
        session_id="session-1",
    )

    assert result.status == "schema_mismatch"
    assert result.passed is False


def test_incompatible_required_field_type_is_untrusted():
    """Same key, incompatible type (observed: array: ``items``, replay:
    string) must also fail the equivalence check."""

    executor = _FakeExecutor(
        {
            "success": True,
            "status_code": 200,
            "content": '{"items": "sold out"}',
        }
    )
    verifier = CompiledCapabilityVerifier()

    result = verifier.verify_compiled(
        _observed(),
        {"method": "GET", "url_template": "/api/products"},
        executor=executor,
        session_id="session-1",
    )

    assert result.status == "schema_mismatch"
    assert result.passed is False


def test_login_wall_replay_is_untrusted():
    """A replay that hits a 401/403 authentication wall out-of-browser
    (no cookie jar available) must never be silently promoted."""

    executor = _FakeExecutor(
        {
            "success": False,
            "status_code": 401,
            "content": '{"error": "unauthorized"}',
        }
    )
    verifier = CompiledCapabilityVerifier()

    result = verifier.verify_compiled(
        _observed(),
        {"method": "GET", "url_template": "/api/products"},
        executor=executor,
        session_id="session-1",
    )

    assert result.status == "auth_unavailable"
    assert result.passed is False


def test_error_status_replay_is_untrusted():
    executor = _FakeExecutor({"success": False, "status_code": 500, "error": "boom"})
    verifier = CompiledCapabilityVerifier()

    result = verifier.verify_compiled(
        _observed(),
        {"method": "GET", "url_template": "/api/products"},
        executor=executor,
        session_id="session-1",
    )

    assert result.status == "unreachable"
    assert result.passed is False


def test_executor_exception_is_untrusted():
    executor = _FakeExecutor(raises=RuntimeError("connection reset"))
    verifier = CompiledCapabilityVerifier()

    result = verifier.verify_compiled(
        _observed(),
        {"method": "GET", "url_template": "/api/products"},
        executor=executor,
        session_id="session-1",
    )

    assert result.status == "error"
    assert result.passed is False


def test_never_reissues_a_mutating_binding():
    """A compiled binding classified as mutating (e.g. POST /checkout) must
    be refused before the executor is ever invoked -- the verifier must not
    re-issue a state-changing request just to check its schema."""

    executor = _FakeExecutor({"success": True, "status_code": 200, "content": "{}"})
    verifier = CompiledCapabilityVerifier()

    result = verifier.verify_compiled(
        _observed(method="POST", url="https://shop.example/api/checkout"),
        {"method": "POST", "url_template": "/api/checkout"},
        executor=executor,
        session_id="session-1",
    )

    assert result.status == "error"
    assert result.passed is False
    assert executor.calls == []


def test_no_observed_schema_but_successful_replay_is_verified():
    """When H3 observed a bodyless/no-schema response, a successful,
    matching-status-class replay is verified -- there is nothing to
    structurally contradict."""

    executor = _FakeExecutor({"success": True, "status_code": 204, "content": ""})
    verifier = CompiledCapabilityVerifier()

    result = verifier.verify_compiled(
        _observed(response_schema=None, status_code=204),
        {"method": "GET", "url_template": "/api/ping"},
        executor=executor,
        session_id="session-1",
    )

    assert result.status == "verified"
    assert result.passed is True


def test_status_class_drift_is_untrusted():
    """Observed a 2xx live; replay comes back 3xx/4xx out-of-browser (e.g.
    redirected to a different surface) -- do not trust the promotion."""

    executor = _FakeExecutor({"success": True, "status_code": 404, "content": "{}"})
    verifier = CompiledCapabilityVerifier()

    result = verifier.verify_compiled(
        _observed(),
        {"method": "GET", "url_template": "/api/products"},
        executor=executor,
        session_id="session-1",
    )

    assert result.status == "schema_mismatch"
    assert result.passed is False
