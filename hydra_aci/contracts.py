"""Cross-head contract validation helpers for Hydra cohesion tests.

These helpers are intentionally small and dependency-light. They do not route
runtime traffic; they codify the redaction and shape expectations between heads
so tests can prove boundary artifacts are safe to pass onward.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, Mapping

from .structured_logging import redact_secrets
from .capabilities import CapabilityDescriptor


class ContractViolation(AssertionError):
    """Raised when a Hydra head-pair boundary artifact violates its contract."""


def validate_public_capability_descriptor(
    descriptor: CapabilityDescriptor | Mapping[str, Any],
) -> Dict[str, Any]:
    """Validate and serialize the only capability shape allowed across boundaries."""

    try:
        validated = (
            descriptor
            if isinstance(descriptor, CapabilityDescriptor)
            else CapabilityDescriptor.model_validate(descriptor)
        )
        payload = validated.to_public_dict()
    except (TypeError, ValueError) as exc:
        raise ContractViolation(f"invalid public capability descriptor: {exc}") from exc
    _assert_no_sensitive_leak(payload)
    return payload


_SENSITIVE_MARKERS = (
    "HYDRA_CONTRACT_CANARY_SECRET",
    "SHOULD_NOT_LEAK",
    "SUPER_SECRET",
)

_SECRET_KEYS = {
    "authorization",
    "cookie",
    "headers",
    "set-cookie",
    "token",
    "secret",
    "password",
    "api_key",
    "apikey",
    "x-api-key",
    "vault_key",
    "selector",
    "url",
}

_SUPPORTED_PAIRS = {
    ("H1", "H4"),
    ("H2", "H4"),
    ("H3", "H4"),
    ("H5", "H3"),
    ("H7", "kernel"),
    ("H8", "SDK"),
    ("H6", "executor"),
}


def validate_head_pair_contract(
    source_head: str,
    target: str,
    artifact: Mapping[str, Any],
    **context: Any,
) -> Dict[str, Any]:
    """Validate a Hydra cross-head boundary artifact.

    Parameters
    ----------
    source_head:
        Producing head name, such as ``"H1"`` or ``"H8"``.
    target:
        Consuming head or runtime surface, such as ``"H4"`` or ``"SDK"``.
    artifact:
        Redaction-safe boundary payload to validate.
    **context:
        Pair-specific evidence. For example, ``kernel_state`` for H7->kernel.

    Returns
    -------
    dict
        A compact redaction-safe validation report.

    Raises
    ------
    ContractViolation
        If the pair is unsupported, the artifact shape is invalid, or sensitive
        values appear in the boundary payload.
    """
    pair = (source_head, target)
    if pair not in _SUPPORTED_PAIRS:
        raise ContractViolation(f"Unsupported head-pair contract: {source_head}->{target}")
    if not isinstance(artifact, Mapping):
        raise ContractViolation("artifact must be a mapping")

    validators = {
        ("H1", "H4"): _validate_capability_contract,
        ("H2", "H4"): _validate_capability_contract,
        ("H3", "H4"): _validate_capability_contract,
        ("H5", "H3"): _validate_h5_to_h3,
        ("H7", "kernel"): _validate_h7_to_kernel,
        ("H8", "SDK"): _validate_h8_to_sdk,
        ("H6", "executor"): _validate_h6_to_executor,
    }
    validators[pair](source_head, target, artifact, context)
    _assert_no_sensitive_leak(artifact)

    report: Dict[str, Any] = {
        "pair": f"{source_head}->{target}",
        "outcome": "passed",
        "redacted": True,
    }
    if "id" in artifact:
        report["capability_id"] = str(artifact.get("id"))
    if "source_type" in artifact:
        report["source_type"] = str(artifact.get("source_type"))
    if "kernel_state" in context:
        report["kernel_state"] = str(context.get("kernel_state"))
    return redact_secrets(report)


def _validate_capability_contract(
    source_head: str,
    _target: str,
    artifact: Mapping[str, Any],
    _context: Mapping[str, Any],
) -> None:
    required = {
        "id",
        "name",
        "namespace",
        "input_schema",
        "source_type",
        "side_effect",
        "confidence",
        "verifier",
        "fallback_chain",
        "redaction_policy",
        "tool_name",
        "meta",
    }
    missing = sorted(field for field in required if field not in artifact)
    if missing:
        raise ContractViolation(f"capability is missing required fields: {', '.join(missing)}")
    meta = artifact.get("meta")
    if not isinstance(meta, Mapping):
        raise ContractViolation("capability meta must be a mapping")
    if meta.get("source_head") != source_head:
        raise ContractViolation(f"capability source_head must be {source_head}")
    if "identity" not in meta or not isinstance(meta.get("identity"), Mapping):
        raise ContractViolation("capability must carry a redaction-safe identity")
    if source_head == "H1" and artifact.get("source_type") not in {"openapi", "api", "graphql", "mcp", "mcp_manifest", "embedded_app_data", "json_ld", "sitemap"}:
        raise ContractViolation("H1 capability must keep a structured source_type")
    if source_head == "H2" and artifact.get("source_type") not in {"html_form", "html_link", "download", "route_transition", "browser_dom"}:
        raise ContractViolation("H2 capability must keep a DOM/a11y source_type")
    if source_head == "H3" and artifact.get("source_type") != "observed_xhr":
        raise ContractViolation("H3 capability must remain observed_xhr")


def _validate_h5_to_h3(
    _source_head: str,
    _target: str,
    artifact: Mapping[str, Any],
    _context: Mapping[str, Any],
) -> None:
    if artifact.get("redacted") is not True:
        raise ContractViolation("H5->H3 event summary must declare redacted=true")
    if "headers" in artifact or "url" in artifact:
        raise ContractViolation("H5->H3 must pass request summaries, not raw headers or URLs")
    for field in ("runtime", "method", "path_hash", "header_names"):
        if field not in artifact:
            raise ContractViolation(f"H5->H3 summary missing {field}")


def _validate_h7_to_kernel(
    _source_head: str,
    _target: str,
    artifact: Mapping[str, Any],
    context: Mapping[str, Any],
) -> None:
    if artifact.get("redacted") is not True:
        raise ContractViolation("H7->kernel challenge event must declare redacted=true")
    if artifact.get("outcome") not in {"clear", "blocked", "resolved", "timeout"}:
        raise ContractViolation("H7->kernel challenge outcome is invalid")
    if context.get("kernel_state") not in {"discovering", "ingesting", "executing", "teardown"}:
        raise ContractViolation("H7->kernel requires an explicit Kernel-owned FSM state")


def _validate_h8_to_sdk(
    _source_head: str,
    _target: str,
    artifact: Mapping[str, Any],
    _context: Mapping[str, Any],
) -> None:
    if artifact.get("redacted") is not True:
        raise ContractViolation("H8->SDK memory summary must declare redacted=true")
    allowed = {
        "auth_patterns",
        "verified_workflows",
        "crawl_maps",
        "drift_fingerprints",
        "id_maps",
        "redacted",
    }
    unexpected = sorted(str(key) for key in artifact.keys() if key not in allowed)
    if unexpected:
        raise ContractViolation(f"H8->SDK memory summary has unexpected fields: {', '.join(unexpected)}")
    for key in allowed - {"redacted"}:
        if not isinstance(artifact.get(key, 0), int):
            raise ContractViolation(f"H8->SDK memory summary field {key} must be an integer")


def _validate_h6_to_executor(
    _source_head: str,
    _target: str,
    artifact: Mapping[str, Any],
    _context: Mapping[str, Any],
) -> None:
    if artifact.get("redacted") is not True:
        raise ContractViolation("H6->executor artifact must declare redacted=true")
    signer = artifact.get("signer")
    if not isinstance(signer, Mapping):
        raise ContractViolation("H6->executor artifact must include signer metadata")
    if not isinstance(signer.get("credential_count", 0), int):
        raise ContractViolation("H6 signer credential_count must be an integer")
    headers = artifact.get("headers", {})
    if headers and not isinstance(headers, Mapping):
        raise ContractViolation("H6 signed headers must be a mapping")


def _assert_no_sensitive_leak(value: Any) -> None:
    leaks = list(_find_sensitive_paths(value))
    if leaks:
        raise ContractViolation(f"sensitive fields must be redacted: {', '.join(leaks)}")
    raw = json.dumps(value, sort_keys=True, default=str)
    for marker in _SENSITIVE_MARKERS:
        if marker in raw:
            raise ContractViolation("sensitive marker leaked through contract artifact")


def _find_sensitive_paths(value: Any, path: str = "$") -> Iterable[str]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_text = str(key)
            child_path = f"{path}.{key_text}"
            lower = key_text.lower()
            if lower.endswith("_hash") or lower.endswith("_length") or lower.endswith("_names"):
                yield from _find_sensitive_paths(item, child_path)
                continue
            if any(fragment in lower for fragment in _SECRET_KEYS):
                if not _is_redacted_or_safe_summary(item):
                    yield child_path
                    continue
            yield from _find_sensitive_paths(item, child_path)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _find_sensitive_paths(item, f"{path}[{index}]")


def _is_redacted_or_safe_summary(value: Any) -> bool:
    if value in (None, "", "[REDACTED]"):
        return True
    if isinstance(value, str):
        return value == "[REDACTED]" or value.startswith("sha256:") or len(value) <= 16
    if isinstance(value, (int, float, bool)):
        return True
    if isinstance(value, list):
        return all(_is_redacted_or_safe_summary(item) for item in value)
    if isinstance(value, Mapping):
        return all(_is_redacted_or_safe_summary(item) for item in value.values())
    return False
