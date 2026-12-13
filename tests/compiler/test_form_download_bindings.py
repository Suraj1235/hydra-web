"""Task 7 Wave 0: H2's form-submit and file-download tools must reach the
registry instead of being silently dropped by ``_install_session_registry``.

Regression coverage for the real bug: H2 emits ``action: "submit_form"``
(``head2_compiler.py``'s ``_h2_form_tool``) and ``action: "download_file"``
(``_h2_link_tool``); neither action was in ``_BROWSER_ACTIONS``, so
``_legacy_binding`` raised ``unsupported legacy action`` for both and every
form/download capability H2 discovered was thrown away before it ever
reached ``CapabilityRegistry``.
"""

from __future__ import annotations

import pytest

from hydra_aci.capabilities import CapabilitySource
from hydra_aci.runtime.bindings import (
    BrowserBinding,
    binding_execution_metadata,
    executable_from_legacy_tool,
)
from hydra_aci.runtime.registry import CapabilityRegistry, to_jit_tools


def _h2_form_tool() -> dict:
    """Shape mirrors ``Head2Compiler._h2_form_tool`` (head2_compiler.py)."""

    return {
        "name": "submit_form_search",
        "description": "Form discovered from the accessibility tree.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "Value for the query field."}},
            "required": ["query"],
        },
        "meta": {
            "action": "submit_form",
            "source_head": "H2",
            "source_type": "html_form",
            "source_ref": "axtree_form",
            "role": "form",
            "side_effect_class": "browser_mutation",
            "confidence": 0.62,
            "identity": {
                "kind": "html_form",
                "button_name_hash": "deadbeef",
                "button_name_length": 6,
                "fields": [{"param": "query", "role": "textbox", "name_hash": "abc123", "name_length": 5}],
            },
        },
    }


def _h2_download_tool() -> dict:
    """Shape mirrors ``Head2Compiler._h2_link_tool`` (head2_compiler.py)."""

    return {
        "name": "download_report",
        "description": "Download link discovered from the accessibility tree.",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "meta": {
            "action": "download_file",
            "source_head": "H2",
            "source_type": "download",
            "source_ref": "axtree_link",
            "role": "link",
            "target_name": "Download report",
            "side_effect_class": "read",
            "confidence": 0.72,
            "verifier": {
                "type": "file_download",
                "checks": ["file_arrived", "bytes_match_type"],
            },
            "identity": {
                "kind": "download",
                "role": "link",
                "name_hash": "aa11",
                "name_length": 6,
                "url_hash": "bb22",
                "url_length": 42,
                "path": "/reports/latest.pdf",
                "tree_path": "0.1.2",
            },
        },
    }


@pytest.mark.parametrize(
    ("tool_factory", "expected_source"),
    [
        # source_type "html_form" is an explicit alias to CapabilitySource.FORM
        # (bindings.py's _legacy_source); "download" has no explicit alias and
        # falls back to CapabilitySource.DOM.
        (_h2_form_tool, CapabilitySource.FORM),
        (_h2_download_tool, CapabilitySource.DOM),
    ],
)
def test_h2_form_and_download_tools_convert_without_raising(tool_factory, expected_source) -> None:
    tool = tool_factory()

    entry = executable_from_legacy_tool(tool, namespace="fixture", origin="https://example.com")

    assert isinstance(entry.binding, BrowserBinding)
    assert entry.binding.action == tool["meta"]["action"]
    assert entry.descriptor.source is expected_source
    # No selector or raw URL survives -- these are semantic, name/role-based
    # targets exactly like every other browser action.
    assert entry.binding.selector is None


def test_h2_submit_form_reaches_the_registry_with_a_mutation_verifier() -> None:
    entry = executable_from_legacy_tool(
        _h2_form_tool(), namespace="fixture", origin="https://example.com"
    )

    # Mutating capabilities must carry a verifier or CapabilityRegistry.build
    # rejects them outright (registry.py's consequential-capability check).
    assert entry.descriptor.verifier is not None
    registry = CapabilityRegistry.build((entry,))
    assert registry.resolve_name("submit_form_search") is entry
    assert binding_execution_metadata(entry.binding)["action"] == "submit_form"


def test_h2_download_file_reaches_the_registry() -> None:
    entry = executable_from_legacy_tool(
        _h2_download_tool(), namespace="fixture", origin="https://example.com"
    )

    registry = CapabilityRegistry.build((entry,))
    assert registry.resolve_name("download_report") is entry
    # INVARIANT CHANGED (SW-DATA41), and it now catches strictly more: this
    # used to assert "unknown", with a NOTE that a real GET-only download was
    # being over-classified and that the fix belonged in side_effects.py. It
    # was not cosmetic -- UNKNOWN routes an ordinary "download the report"
    # through the approval store, where it can CONSUME an approval token
    # granted for something else (the measured `web_read` defect). Now that
    # ``download_file`` is an executable action it is classified READ_ONLY like
    # every other GET, and the assertion pins the classification we want rather
    # than recording the one we had.
    assert entry.descriptor.side_effect.value == "read_only"
    # ...and it keeps a verifier, a STRONGER one: the real contract of a
    # download ("a file arrived and its bytes match its type", which the
    # executor now actually checks) rather than the generic "runtime_evidence"
    # placeholder auto-assigned to anything not read-only.
    assert entry.descriptor.verifier is not None
    assert entry.descriptor.verifier.type == "file_download"
    assert "bytes_match_type" in entry.descriptor.verifier.checks


def test_form_and_download_tools_round_trip_through_to_jit_tools() -> None:
    entries = [
        executable_from_legacy_tool(tool, namespace="fixture", origin="https://example.com")
        for tool in (_h2_form_tool(), _h2_download_tool())
    ]
    registry = CapabilityRegistry.build(entries)

    projected = to_jit_tools(registry)
    projected_by_name = {tool["name"]: tool for tool in projected}
    assert set(projected_by_name) == {"submit_form_search", "download_report"}

    for original, entry in zip((_h2_form_tool(), _h2_download_tool()), entries):
        round_tripped = executable_from_legacy_tool(
            projected_by_name[original["name"]],
            namespace="fixture",
            origin="https://example.com",
        )
        assert round_tripped.descriptor.capability_id == entry.descriptor.capability_id
        assert round_tripped.descriptor.semantic_fingerprint == entry.descriptor.semantic_fingerprint


def test_unrelated_legacy_actions_are_unaffected() -> None:
    # A prior regression risk: widening _BROWSER_ACTIONS must not loosen
    # rejection of genuinely unsupported actions.
    with pytest.raises(ValueError, match="unsupported legacy action"):
        executable_from_legacy_tool(
            {"name": "mystery", "meta": {"action": "teleport"}},
            namespace="fixture",
            origin="https://example.com",
        )
