"""Task 7 / H2: forms and downloads discovered from a real AXTree ("DOM")
fixture must compile all the way into registry-installable capabilities.

Before Wave 0, ``action: "submit_form"`` (``_h2_form_tool``) and
``action: "download_file"`` (``_h2_link_tool``) were not in
``_BROWSER_ACTIONS`` (``bindings.py``), so ``_legacy_binding`` raised
``unsupported legacy action`` for both and ``_install_session_registry``
(``sdk.py``) silently dropped every form/download capability H2 ever
discovered (``legacy_capability_rejected`` event, never surfaced to a user).

This test drives the *real* ``Head2Compiler``/``AXTreeCompiler`` emitter
(not a hand-built tool-dict fixture -- that's ``test_form_download_bindings.py``,
which pins the ``bindings.py`` fix in isolation) over a fixture AXTree that
mirrors a compiled DOM: a signup form (required + optional + checkbox
fields) and a PDF download link. It proves the full, previously-broken
pipeline now works end-to-end:

    AXTreeCompiler.compile_capabilities
        -> tools_to_capabilities (capabilities.py)          [canonical IR dicts]
        -> legacy_tool_from_capability (bindings.py)         [legacy tool-dict]
        -> executable_from_legacy_tool (bindings.py)         [ExecutableCapability]
        -> CapabilityRegistry.build (registry.py)            [installed & resolvable]

and additionally pins the new richer canonical output this task adds:
a form-submission postcondition verifier, a typed-file output_schema for
downloads, and per-field provenance/confidence (required-state,
allowed-values) that rides along in the input_schema without perturbing the
capability_id/semantic_fingerprint formulas.
"""

from __future__ import annotations

from hydra_aci.heads.head2_compiler import AXTreeCompiler
from hydra_aci.runtime.bindings import (
    BrowserBinding,
    executable_from_legacy_tool,
    legacy_tool_from_capability,
)
from hydra_aci.runtime.registry import CapabilityRegistry, to_jit_tools


def _fixture_dom() -> dict:
    """A compiled_page fixture mirroring a real signup-page DOM.

    - A <form> with a required "Email" textbox, an explicitly-optional
      "Company" textbox (``required: False``, placeholder-only label), and a
      "Subscribe" checkbox, plus a "Submit" button.
    - A PDF download link outside the form.
    """
    return {
        "simplified": {
            "role": "RootWebArea",
            "name": "Signup",
            "children": [
                {
                    "role": "form",
                    "name": "signup",
                    "children": [
                        {"role": "textbox", "name": "Email"},
                        {
                            "role": "textbox",
                            "placeholder": "Company (optional)",
                            "required": False,
                        },
                        {"role": "checkbox", "name": "Subscribe to newsletter"},
                        {"role": "button", "name": "Submit"},
                    ],
                },
                {
                    "role": "link",
                    "name": "Download report",
                    "url": "https://example.com/files/report.pdf",
                },
            ],
        }
    }


def _compile(namespace: str = "example.com") -> list[dict]:
    return AXTreeCompiler().compile_capabilities(_fixture_dom(), namespace=namespace)


def _install(capability: dict) -> "ExecutableCapability":  # noqa: F821 - forward ref for readability
    tool = legacy_tool_from_capability(capability)
    assert tool is not None, "capability must round-trip to a legacy tool dict"
    return executable_from_legacy_tool(
        tool, namespace="fixture", origin="https://example.com"
    )


class TestFormAndDownloadReachTheRegistry:
    """The regression test for the real bug: these used to be dropped."""

    def test_form_and_download_capabilities_are_emitted(self):
        capabilities = _compile()
        source_types = {cap["source_type"] for cap in capabilities}
        assert "html_form" in source_types
        assert "download" in source_types

    def test_form_capability_installs_into_the_registry(self):
        capabilities = _compile()
        form = next(cap for cap in capabilities if cap["source_type"] == "html_form")

        entry = _install(form)

        assert isinstance(entry.binding, BrowserBinding)
        assert entry.binding.action == "submit_form"
        registry = CapabilityRegistry.build((entry,))
        assert registry.resolve_name(form["tool_name"]) is entry

    def test_download_capability_installs_into_the_registry(self):
        capabilities = _compile()
        download = next(cap for cap in capabilities if cap["source_type"] == "download")

        entry = _install(download)

        assert isinstance(entry.binding, BrowserBinding)
        assert entry.binding.action == "download_file"
        registry = CapabilityRegistry.build((entry,))
        assert registry.resolve_name(download["tool_name"]) is entry

    def test_form_and_download_both_install_together_and_project_to_jit_tools(self):
        capabilities = _compile()
        form = next(cap for cap in capabilities if cap["source_type"] == "html_form")
        download = next(cap for cap in capabilities if cap["source_type"] == "download")

        entries = [_install(form), _install(download)]
        registry = CapabilityRegistry.build(entries)

        projected_names = {tool["name"] for tool in to_jit_tools(registry)}
        assert form["tool_name"] in projected_names
        assert download["tool_name"] in projected_names


class TestFormPostconditionVerifier:
    """A submitted form should be validated, not just "runtime_evidence"."""

    def test_form_capability_carries_a_form_submission_verifier(self):
        capabilities = _compile()
        form = next(cap for cap in capabilities if cap["source_type"] == "html_form")

        assert form["verifier"]["type"] == "form_submission"
        checks = form["verifier"]["checks"]
        assert "submit_clicked" in checks
        # One "field_filled:<param>" check per discovered field.
        assert any(check.startswith("field_filled:") for check in checks)

    def test_verifier_survives_the_full_registry_round_trip(self):
        capabilities = _compile()
        form = next(cap for cap in capabilities if cap["source_type"] == "html_form")

        entry = _install(form)

        assert entry.descriptor.verifier is not None
        assert entry.descriptor.verifier.type == "form_submission"
        assert "submit_clicked" in entry.descriptor.verifier.checks


class TestDownloadTypedOutputSchema:
    """A download should describe the file it returns, not output_schema=None."""

    def test_download_capability_has_a_typed_output_schema(self):
        capabilities = _compile()
        download = next(cap for cap in capabilities if cap["source_type"] == "download")

        output_schema = download["output_schema"]
        assert output_schema is not None
        assert output_schema["type"] == "object"
        assert "url" in output_schema["properties"]
        assert output_schema["required"] == ["url"]

    def test_output_schema_survives_the_full_registry_round_trip(self):
        capabilities = _compile()
        download = next(cap for cap in capabilities if cap["source_type"] == "download")

        entry = _install(download)

        assert entry.descriptor.output_schema is not None
        assert "url" in entry.descriptor.output_schema["properties"]


class TestPerFieldProvenance:
    """Required-state and allowed-values provenance, added cheaply per field."""

    def test_required_field_is_marked_required_with_high_confidence(self):
        capabilities = _compile()
        form = next(cap for cap in capabilities if cap["source_type"] == "html_form")
        properties = form["input_schema"]["properties"]

        email_prov = properties["email"]["x-provenance"]
        assert email_prov["required"] is True
        assert "email" in form["input_schema"]["required"]
        # Explicit accessible name ("Email") -> higher confidence than a
        # placeholder-only fallback.
        assert email_prov["confidence"] >= 0.75

    def test_explicitly_optional_field_is_excluded_from_required_list(self):
        capabilities = _compile()
        form = next(cap for cap in capabilities if cap["source_type"] == "html_form")
        properties = form["input_schema"]["properties"]

        # Placeholder-derived param name for the "Company (optional)" field.
        company_param = next(
            name for name in properties if "company" in name.lower()
        )
        company_prov = properties[company_param]["x-provenance"]

        assert company_prov["required"] is False
        assert company_param not in form["input_schema"]["required"]

    def test_checkbox_field_carries_allowed_values_provenance(self):
        capabilities = _compile()
        form = next(cap for cap in capabilities if cap["source_type"] == "html_form")
        properties = form["input_schema"]["properties"]

        subscribe_param = next(
            name for name in properties if "subscribe" in name.lower()
        )
        subscribe_prov = properties[subscribe_param]["x-provenance"]

        assert subscribe_prov["allowed_values"] == [True, False]

    def test_provenance_does_not_perturb_capability_id_determinism(self):
        """Adding x-provenance must not change identity across repeated runs,
        and must not leak into the H2-internal identity seed (meta.identity)
        that capability_id is derived from -- it lives in input_schema only.
        """
        first = _compile()
        second = _compile()

        assert [cap["id"] for cap in first] == [cap["id"] for cap in second]

        form = next(cap for cap in first if cap["source_type"] == "html_form")
        identity_fields = form["meta"]["identity"]["fields"]
        for field in identity_fields:
            assert "x-provenance" not in field
            assert "required" not in field
            assert "allowed_values" not in field
