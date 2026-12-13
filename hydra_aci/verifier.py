import asyncio
import inspect
import json
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Coroutine, Dict, List, Optional, Tuple, cast
from urllib.parse import urljoin

from .capabilities import normalize_output_schema
from .heads.head3_sniffer import infer_schema_single
from .side_effects import SideEffect, classify_http_operation

if TYPE_CHECKING:
    from .runtime.probe_types import ProbeObservation


def _run_maybe_async(value: Any) -> Any:
    """Run ``value`` to completion if it is awaitable, else return it as-is.

    ``CompiledCapabilityVerifier.verify_compiled`` is declared synchronously
    (Task 8 Wave 0 contract), but the real out-of-browser execution path it
    reuses -- ``ActionExecutor.execute`` -- is ``async def``. This bridges
    the two the same way ``heads.head3_sniffer.NetworkSniffer.
    _consume_listener_result`` already bridges async test doubles into a
    sync call site: run inline via ``asyncio.run`` when no loop is already
    running on this thread, otherwise run the coroutine to completion on a
    dedicated helper thread so a caller with a running event loop (e.g. an
    async test) is never blocked by a nested ``asyncio.run``.
    """

    if not inspect.isawaitable(value):
        return value

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # ``inspect.isawaitable`` is a TypeGuard[Awaitable[Any]] in typeshed,
        # but ``asyncio.run`` requires a Coroutine specifically. The narrowed
        # ``Awaitable[Any]`` is a type-checking-only mismatch here (this
        # bridge is only ever called with the ``async def`` coroutines
        # produced by ``ActionExecutor.execute`` and friends) -- cast rather
        # than change runtime behavior.
        return asyncio.run(cast(Coroutine[Any, Any, Any], value))

    result: Dict[str, Any] = {}

    def _runner() -> None:
        try:
            result["value"] = asyncio.run(cast(Coroutine[Any, Any, Any], value))
        except BaseException as exc:  # noqa: BLE001 - re-raised on caller thread
            result["error"] = exc

    thread = threading.Thread(target=_runner)
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result.get("value")


def _status_class(status_code: int) -> int:
    """Return the HTTP status class (2 for 2xx, 4 for 4xx, ...)."""

    return status_code // 100


def _schemas_equivalent(
    observed_schema: Optional[Dict[str, Any]],
    fresh_schema: Optional[Dict[str, Any]],
) -> Tuple[bool, str]:
    """Structural-equivalence rule for compile-time replay verification.

    ``observed_schema`` is the JSON Schema H3 built from the live browser
    observation; ``fresh_schema`` is inferred from a single out-of-browser
    replay response. Equivalence requires every field named in
    ``observed_schema["required"]`` to appear in ``fresh_schema``'s
    properties with a matching top-level JSON ``type``. Extra fields the
    fresh reply introduces (required or optional) are accepted as harmless
    single-sample drift and never fail the check; a required field that is
    missing, or present with an incompatible type, always fails it. A
    ``None`` observed schema (no body was ever observed) has nothing to
    contradict, so it is trivially equivalent to anything.
    """

    if observed_schema is None:
        return True, "no response schema was observed; nothing to contradict"

    if fresh_schema is None:
        return (
            False,
            "replay returned no parseable JSON body where a response schema "
            "was observed",
        )

    observed_type = observed_schema.get("type")
    fresh_type = fresh_schema.get("type")
    if observed_type and fresh_type and observed_type != fresh_type:
        return (
            False,
            f"top-level type drift: observed {observed_type!r}, replay {fresh_type!r}",
        )

    required = observed_schema.get("required") or []
    observed_properties = observed_schema.get("properties") or {}
    fresh_properties = fresh_schema.get("properties") or {}
    for key in required:
        if key not in fresh_properties:
            return False, f"required field {key!r} is missing from the replay response"
        observed_field_type = (observed_properties.get(key) or {}).get("type")
        fresh_field_type = (fresh_properties.get(key) or {}).get("type")
        if observed_field_type and fresh_field_type and observed_field_type != fresh_field_type:
            return (
                False,
                f"required field {key!r} type drift: observed {observed_field_type!r}, "
                f"replay {fresh_field_type!r}",
            )

    return True, "replay response schema is structurally equivalent to the observation"


@dataclass(frozen=True)
class TraceVerificationResult:
    status: str
    passed: Optional[bool]
    reason: str
    evidence: List[str] = field(default_factory=list)


TRACE_SUCCESS_STATUSES = frozenset({"success", "completed"})
"""The words a trace entry uses to say a step WORKED.

The agent loop stamps `"completed" if succeeded else "failed"`
(`orchestrator.py:4790`, `:5033`, `:5381`); other producers stamp `"success"`.
Both mean the step worked, and this file used to accept only the second -- so a
live 7-step run against a real URL, with ZERO real failures, was judged
`passed=False, "trace entry 0 failed"` on its very first entry, and archived
`replay_safe=False`.

Six other consumers (e.g. `orchestrator.py:1983`, `llm_policy.py:3418`) ask the
inverse question, `status == "failed"`. That is right for a steering heuristic
and WRONG here: this gate decides whether a stored sequence may be replayed
against a live site, so an unrecognised future status must fail CLOSED rather
than be waved through. Hence an allow-list widened to the producer's actual
vocabulary, not a deny-list.

One owner because three sites had already drifted from the producer
independently.
"""


class TraceVerifier:
    """Deterministic evidence checks for replay eligibility.

    This verifier is intentionally conservative. It only passes traces that
    contain inspectable output evidence, or explicit verifier metadata emitted
    by a future task-specific verifier. Pure action traces remain unverified.
    """

    _BROWSER_ACTIONS = {
        "navigate",
        "click",
        "type",
        "id_click",
        "select_option",
        "set_input_files",
        "press_key",
        "hover",
        "drag",
        "switch_page",
        "scroll",
        "evaluate_js",
    }
    _COVERED_SOURCES = {
        "openapi",
        "api",
        "graphql",
        "mcp",
        "embedded_app_data",
        "observed_xhr",
        "static_extract",
        "browser_action",
        "browser_probe",
        "replay_trace",
    }
    _COVERED_HEADS = {"H1", "H2", "H3", "H4", "H5", "H8"}
    _COVERED_OPERATIONS = {
        "api_call",
        "browser_action.postconditions",
        "browser_action.url_changed",
        "browser_action.visible_text_changed",
        "extract_content",
        "mcp_call",
        "pdf",
        "screenshot",
        "semantic_extract",
        "static_data_query",
        "visual_mark",
    }
    _UNCOVERED_OPERATIONS = {
        "browser_action.unannotated",
    }
    _COVERAGE_TARGET_RATIO = 0.9

    def coverage(self) -> Dict[str, Any]:
        """Return deterministic replay-verifier coverage metadata.

        The report is intentionally static and conservative: it describes the
        evidence classes this verifier can prove today, not every capability
        Hydra might execute. It is JSON-safe so benchmark reporters, docs, and
        MCP inspection tools can publish it without leaking trace contents.
        """

        covered = len(self._COVERED_OPERATIONS)
        total = covered + len(self._UNCOVERED_OPERATIONS)
        ratio = covered / total if total else 0.0
        return {
            "coverage_ratio": round(ratio, 4),
            "target_ratio": self._COVERAGE_TARGET_RATIO,
            "meets_target": ratio >= self._COVERAGE_TARGET_RATIO,
            "covered_sources": sorted(self._COVERED_SOURCES),
            "covered_heads": sorted(self._COVERED_HEADS),
            "covered_operations": sorted(self._COVERED_OPERATIONS),
            "uncovered_operations": sorted(self._UNCOVERED_OPERATIONS),
        }

    def verify(self, trace: List[Dict[str, Any]]) -> TraceVerificationResult:
        if not trace:
            return TraceVerificationResult(
                status="failed",
                passed=False,
                reason="trace is empty",
            )

        evidence: List[str] = []
        for index, entry in enumerate(trace):
            if not isinstance(entry, dict):
                return TraceVerificationResult(
                    status="failed",
                    passed=False,
                    reason=f"trace entry {index} is not an object",
                )

            if entry.get("status") not in TRACE_SUCCESS_STATUSES:
                return TraceVerificationResult(
                    status="failed",
                    passed=False,
                    reason=f"trace entry {index} failed",
                )

            result = entry.get("result")
            if isinstance(result, dict) and result.get("success") is False:
                return TraceVerificationResult(
                    status="failed",
                    passed=False,
                    reason=f"trace entry {index} result failed",
                )

            explicit = self._explicit_verification(entry)
            if explicit is not None:
                return explicit

            evidence_name = self._evidence_for_entry(entry)
            if evidence_name:
                evidence.append(evidence_name)

        if evidence:
            return TraceVerificationResult(
                status="passed",
                passed=True,
                reason="deterministic evidence found",
                evidence=evidence,
            )

        return TraceVerificationResult(
            status="unverified",
            passed=None,
            reason="no deterministic evidence found",
        )

    @classmethod
    def _explicit_verification(cls, entry: Dict[str, Any]) -> Optional[TraceVerificationResult]:
        for value in (entry.get("verification"), cls._result_value(entry, "verification")):
            if not isinstance(value, dict):
                continue
            status = str(value.get("status") or "").lower()
            reason = str(value.get("reason") or status or "explicit verifier result")
            if status in {"passed", "pass", "ok", "success"}:
                return TraceVerificationResult(
                    status="passed",
                    passed=True,
                    reason=reason,
                    evidence=["explicit.verification"],
                )
            if status in {"failed", "fail", "error", "blocked"}:
                return TraceVerificationResult(
                    status="failed",
                    passed=False,
                    reason=reason,
                )

        for value in (entry.get("verified"), cls._result_value(entry, "verified")):
            if value is True:
                return TraceVerificationResult(
                    status="passed",
                    passed=True,
                    reason="explicit verifier passed",
                    evidence=["explicit.verified"],
                )
            if value is False:
                return TraceVerificationResult(
                    status="failed",
                    passed=False,
                    reason="explicit verifier failed",
                )
        return None

    @classmethod
    def _result_value(cls, entry: Dict[str, Any], key: str) -> Any:
        result = entry.get("result")
        if isinstance(result, dict):
            return result.get(key)
        return None

    @classmethod
    def _evidence_for_entry(cls, entry: Dict[str, Any]) -> Optional[str]:
        action = str(entry.get("action") or "")
        result = entry.get("result")
        if not isinstance(result, dict):
            return None

        if action == "extract_content" and cls._non_empty_text(result.get("content")):
            return "extract_content.content"

        if action == "semantic_extract" and cls._semantic_data_found(result.get("extracted_data")):
            return "semantic_extract.extracted_data"

        if action == "static_data_query":
            if result.get("path"):
                return "static_data_query.path"
            if "data" in result and cls._has_value(result.get("data")):
                return "static_data_query.data"
            if cls._has_value(result.get("matches")):
                return "static_data_query.matches"

        if action == "api_call" and cls._http_success(result):
            return "api_call.status_code"

        if action == "mcp_call" and cls._http_success(result):
            if cls._non_empty_text(result.get("content")) or cls._has_value(result.get("mcp_response")):
                return "mcp_call.response"

        if action == "evaluate_js":
            # _evaluate_js returns its JS value under result['result'] (a count,
            # a scraped string, a boolean...). A genuinely-computed value IS
            # evidence, but a navigation/side-effect JS returns undefined/null,
            # which is not -- and _has_value would wrongly accept the non-empty
            # strings 'undefined'/'null'. Guard against those. (P1.2)
            js_value = result.get("result")
            if cls._has_value(js_value) and str(js_value).strip().lower() not in (
                "undefined", "null", "nan",
            ):
                return "evaluate_js.result"

        if action == "visual_mark" and cls._has_value(result.get("element_map")):
            return "visual_mark.element_map"

        if action in {"screenshot", "pdf"}:
            for key in ("path", "file", "screenshot_path", "pdf_path"):
                if cls._non_empty_text(result.get(key)):
                    return f"{action}.{key}"

        if action in cls._BROWSER_ACTIONS and cls._has_url_change_evidence(result):
            return "browser_action.url_changed"

        if action in cls._BROWSER_ACTIONS and cls._has_visible_text_change_evidence(result):
            return "browser_action.visible_text_changed"

        if action in cls._BROWSER_ACTIONS and cls._has_postcondition_evidence(result):
            return "browser_action.postconditions"

        return None

    @classmethod
    def _has_url_change_evidence(cls, result: Dict[str, Any]) -> bool:
        evidence = result.get("post_action_evidence")
        if not isinstance(evidence, dict):
            return False
        if evidence.get("url_changed") is not True:
            return False
        before_url = evidence.get("before_url")
        after_url = evidence.get("after_url")
        return (
            cls._non_empty_text(before_url)
            and cls._non_empty_text(after_url)
            and before_url != after_url
        )

    @classmethod
    def _has_visible_text_change_evidence(cls, result: Dict[str, Any]) -> bool:
        evidence = result.get("post_action_evidence")
        if not isinstance(evidence, dict):
            return False
        if evidence.get("visible_text_changed") is not True:
            return False
        before_hash = evidence.get("before_text_hash")
        after_hash = evidence.get("after_text_hash")
        if not cls._looks_like_sha256(before_hash) or not cls._looks_like_sha256(after_hash):
            return False
        if before_hash == after_hash:
            return False
        before_length = evidence.get("before_text_length")
        after_length = evidence.get("after_text_length")
        return isinstance(before_length, int) and isinstance(after_length, int)

    @classmethod
    def _has_postcondition_evidence(cls, result: Dict[str, Any]) -> bool:
        evidence = result.get("post_action_evidence")
        if not isinstance(evidence, dict):
            return False
        postconditions = evidence.get("postconditions")
        if not isinstance(postconditions, dict):
            return False
        if str(postconditions.get("status") or "").lower() != "passed":
            return False
        checks = postconditions.get("checks")
        if not isinstance(checks, list) or not checks:
            return False
        for check in checks:
            if not isinstance(check, dict):
                return False
            if check.get("passed") is not True:
                return False
            if not cls._non_empty_text(check.get("type")):
                return False
            selector_hash = check.get("selector_hash")
            if selector_hash is not None and not cls._looks_like_sha256(selector_hash):
                return False
            selector_length = check.get("selector_length")
            if selector_length is not None and not isinstance(selector_length, int):
                return False
        return True

    @staticmethod
    def _looks_like_sha256(value: Any) -> bool:
        if not isinstance(value, str) or len(value) != 64:
            return False
        return all(ch in "0123456789abcdefABCDEF" for ch in value)

    @staticmethod
    def _http_success(result: Dict[str, Any]) -> bool:
        status_code = result.get("status_code")
        if isinstance(status_code, int):
            return 200 <= status_code < 400
        return False

    @classmethod
    def _semantic_data_found(cls, value: Any) -> bool:
        if not isinstance(value, dict):
            return False
        for item in value.values():
            if isinstance(item, str):
                text = item.strip()
                if text and text.lower() != "not found":
                    return True
            elif cls._has_value(item):
                return True
        return False

    @classmethod
    def _has_value(cls, value: Any) -> bool:
        if value is None:
            return False
        if isinstance(value, str):
            return cls._non_empty_text(value)
        if isinstance(value, (list, tuple, set, dict)):
            return len(value) > 0
        return True

    @staticmethod
    def _non_empty_text(value: Any) -> bool:
        return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True)
class VerifierResult:
    """Result of a compile-time, out-of-browser capability verification.

    Distinct from :class:`TraceVerificationResult`: that type judges a
    *post-hoc* execution trace after the fact; ``VerifierResult`` judges
    whether a *freshly compiled* binding, re-issued with no browser attached,
    produces a response structurally equivalent to what H3 observed live.
    """

    status: str
    """One of ``"verified"``, ``"schema_mismatch"``, ``"unreachable"``,
    ``"auth_unavailable"``, or ``"error"``."""
    passed: Optional[bool]
    reason: str
    evidence: List[str] = field(default_factory=list)


class CompiledCapabilityVerifier:
    """Compile-time verifier for candidate capabilities promoted by the
    Task 8 browser-as-probe loop.

    This is the net-new keystone Task 8 identifies: :class:`TraceVerifier`
    above only proves things about a trace *after* a route already executed.
    Nothing today re-issues a compiled direct binding out-of-browser and
    checks it against H3's live observation *before* promotion. This class
    fills that gap.

    Wave 0 declares the interface only; the Wave-2 "V" agent implements
    ``verify_compiled`` against the hermetic FakePage / real-refapp replay
    fixtures described in the Task 8 grounding notes.
    """

    def verify_compiled(
        self,
        observed: "ProbeObservation",
        compiled_binding: Dict[str, Any],
        executor: Any,
        session_id: str,
    ) -> VerifierResult:
        """Re-issue ``compiled_binding`` out-of-browser and compare responses.

        1. Refuses (fail-closed, ``status="error"``) without ever calling
           ``executor`` if ``compiled_binding`` is not read-only per
           :func:`hydra_aci.side_effects.classify_http_operation` -- this
           verifier must never re-issue a mutating request.
        2. Executes ``compiled_binding`` via ``executor.execute(None, meta,
           {}, session_id)`` -- the exact ``page=None`` call shape
           ``hydra_aci.sdk._execute_registry_entry`` uses for direct HTTP/API
           bindings (``sdk.py:2965-2967``: ``page = getattr(enclave, "page",
           None); result = await self.executor.execute(page, meta,
           arguments, session_id)``).
        3. Infers a JSON Schema for the fresh response body by reusing H3's
           ``infer_schema_single`` (``heads/head3_sniffer.py``) and
           ``capabilities.normalize_output_schema`` -- the same pipeline H3
           itself uses to produce ``observed.response_schema``.
        4. Compares the fresh schema against ``observed.response_schema``.
           Equivalence rule: same HTTP status *class* (2xx/3xx/4xx/5xx) as
           ``observed.status_code`` (when known), and every field name in
           ``observed.response_schema["required"]`` is present in the fresh
           schema's properties with a matching top-level JSON ``type``.
           New fields the fresh reply adds -- required or optional -- are
           accepted as harmless single-sample drift; a required field that
           is missing, or present with an incompatible type, fails the
           check. When ``observed.response_schema`` is ``None`` there is
           nothing to structurally contradict, so a matching status class
           alone is sufficient.

        Args:
            observed: The sanitized H3 observation the binding was compiled
                from.
            compiled_binding: The sanitized inferred binding sketch (method,
                URL template, declared header names, body template) to
                re-issue.
            executor: An out-of-browser executor (``page=None``) capable of
                running ``compiled_binding`` via an async or sync
                ``execute(page, meta, arguments, session_id)`` method.
            session_id: Owning session id, for policy/egress/audit binding.

        Returns:
            A :class:`VerifierResult` describing whether the fresh response
            is structurally equivalent to ``observed.response_schema``.
            Fails closed (``passed=False``) on schema drift, a login wall
            (401/403), an error/unreachable status, or any exception raised
            while replaying.
        """

        method = str(compiled_binding.get("method") or observed.method or "GET").upper()
        url = self._resolve_url(compiled_binding, observed)
        if not url:
            return VerifierResult(
                status="error",
                passed=False,
                reason="compiled binding has no resolvable URL",
            )

        side_effect = classify_http_operation(method, url)
        if side_effect is not SideEffect.READ_ONLY:
            return VerifierResult(
                status="error",
                passed=False,
                reason=(
                    "refusing to re-issue a non-read-only binding "
                    f"({side_effect.value}) during out-of-browser verification"
                ),
            )

        meta = {"action": "api_call", "method": method, "url": url}
        try:
            result = _run_maybe_async(executor.execute(None, meta, {}, session_id))
        except Exception as exc:  # noqa: BLE001 - any replay failure fails closed
            return VerifierResult(
                status="error",
                passed=False,
                reason=f"out-of-browser replay raised {exc.__class__.__name__}: {exc}",
            )

        if not isinstance(result, dict):
            return VerifierResult(
                status="error",
                passed=False,
                reason="executor returned a non-dict result for the replay",
            )

        status_code = result.get("status_code")
        if status_code is None:
            return VerifierResult(
                status="unreachable",
                passed=False,
                reason=f"replay produced no response status: {result.get('error')}",
            )
        if not isinstance(status_code, int):
            return VerifierResult(
                status="error",
                passed=False,
                reason=f"replay returned a non-integer status_code: {status_code!r}",
            )

        if status_code in (401, 403):
            return VerifierResult(
                status="auth_unavailable",
                passed=False,
                reason=(
                    f"out-of-browser replay hit an authentication wall "
                    f"(status {status_code}); no browser session/cookies available"
                ),
            )
        if status_code >= 500:
            return VerifierResult(
                status="unreachable",
                passed=False,
                reason=f"replay endpoint returned server error {status_code}",
            )

        if observed.status_code is not None and _status_class(status_code) != _status_class(
            observed.status_code
        ):
            return VerifierResult(
                status="schema_mismatch",
                passed=False,
                reason=(
                    f"status class drift: observed {observed.status_code}, "
                    f"replay {status_code}"
                ),
            )

        fresh_schema = self._infer_response_schema(result.get("content"))
        equivalent, reason = _schemas_equivalent(observed.response_schema, fresh_schema)
        if not equivalent:
            return VerifierResult(status="schema_mismatch", passed=False, reason=reason)

        evidence = [f"status_code.match:{status_code}"]
        if observed.response_schema is not None:
            evidence.append("response_schema.equivalent")
        return VerifierResult(
            status="verified",
            passed=True,
            reason=reason,
            evidence=evidence,
        )

    @staticmethod
    def _resolve_url(compiled_binding: Dict[str, Any], observed: "ProbeObservation") -> str:
        explicit_url = compiled_binding.get("url")
        if isinstance(explicit_url, str) and explicit_url:
            return explicit_url
        template = compiled_binding.get("url_template")
        if isinstance(template, str) and template:
            if template.startswith("http://") or template.startswith("https://"):
                return template
            base = observed.origin or ""
            return urljoin(base if base.endswith("/") else base + "/", template.lstrip("/"))
        return observed.url or ""

    @staticmethod
    def _infer_response_schema(content: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(content, str) or not content.strip():
            return None
        try:
            parsed = json.loads(content)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        sketch = infer_schema_single(parsed)
        return normalize_output_schema(sketch)
