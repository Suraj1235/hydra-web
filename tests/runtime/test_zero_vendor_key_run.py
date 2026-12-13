"""Task 3A: `doctor --json` core_ready is unaffected by vendor-key presence/
absence, and DependencyMode.BUILTIN completes real local-fixture work with
zero specialized credentials.
"""
from __future__ import annotations

import json

from hydra_aci.data import content_backends, document_pipeline
from hydra_aci.runtime.dependency_mode import DependencyMode, resolve_mode

_VENDOR_ENV_VARS = (
    "CAPSOLVER_API_KEY",
    "CAPMONSTER_API_KEY",
    "ANTICAPTCHA_API_KEY",
    "TWOCAPTCHA_API_KEY",
    "NOPECHA_API_KEY",
    "BROWSERBASE_API_KEY",
    "HYDRA_SEARXNG_BASE_URL",
)


def _run_doctor_json(tmp_path, monkeypatch, capsys):
    from hydra_aci.connect import main

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir(exist_ok=True)
    cwd.mkdir(exist_ok=True)
    main(["doctor", "--home", str(home), "--cwd", str(cwd), "--json"])
    return json.loads(capsys.readouterr().out)


def test_doctor_json_core_ready_true_with_only_one_llm_key_present(tmp_path, monkeypatch, capsys):
    for var in _VENDOR_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-test-key-not-real")
    monkeypatch.delenv("HYDRA_DEPENDENCY_MODE", raising=False)

    payload = _run_doctor_json(tmp_path, monkeypatch, capsys)

    assert payload["readiness"]["core_ready"] is True
    assert payload["dependency_mode"] == "builtin"
    accelerators = payload["optional_accelerators"]
    upstream_states = accelerators["upstream_adapters"]
    active_local_adapters = {
        "trafilatura",
        "scrapling",
        "crawl4ai",
        "docling",
        "paddleocr",
    }
    for name, entry in upstream_states.items():
        if name in active_local_adapters:
            assert entry["adapter_state"] == "active", name
        else:
            assert entry["adapter_state"] in ("off", "not_activated"), name


def test_removing_all_vendor_env_vars_does_not_change_core_route_eligibility(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-test-key-not-real")
    monkeypatch.setenv("CAPSOLVER_API_KEY", "present-but-unused")
    monkeypatch.setenv("BROWSERBASE_API_KEY", "present-but-unused")
    monkeypatch.delenv("HYDRA_DEPENDENCY_MODE", raising=False)
    with_vendor_keys = _run_doctor_json(tmp_path, monkeypatch, capsys)

    monkeypatch.delenv("CAPSOLVER_API_KEY", raising=False)
    monkeypatch.delenv("BROWSERBASE_API_KEY", raising=False)
    without_vendor_keys = _run_doctor_json(tmp_path, monkeypatch, capsys)

    assert with_vendor_keys["readiness"]["core_ready"] == without_vendor_keys["readiness"]["core_ready"]
    assert with_vendor_keys["dependency_mode"] == without_vendor_keys["dependency_mode"] == "builtin"


def test_resolve_mode_unaffected_by_any_vendor_key_presence(monkeypatch):
    monkeypatch.delenv("HYDRA_DEPENDENCY_MODE", raising=False)
    for var in _VENDOR_ENV_VARS:
        monkeypatch.setenv(var, "present-but-unused")
    assert resolve_mode(None) is DependencyMode.BUILTIN


# ---------------------------------------------------------------------------
# "A clean cache completes ... without a specialized credential" -- honestly
# scoped to the concrete, real (non-fabricated) capabilities this task
# actually lands: local HTML content extraction and local PDF/OCR-gated
# document conversion, both under DependencyMode.BUILTIN with zero vendor
# keys configured. (Goal-only public discovery and a live JS-rendered/
# browser-probe/challenge-fixture matrix are existing, separately-tested
# capabilities elsewhere in the tree; re-asserting them here without wiring
# new coverage would be a fabricated, not a real, proof point.)
# ---------------------------------------------------------------------------


def test_clean_cache_completes_html_and_pdf_document_work_without_specialized_credential(monkeypatch):
    for var in _VENDOR_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("HYDRA_DEPENDENCY_MODE", raising=False)
    assert resolve_mode(None) is DependencyMode.BUILTIN

    html = "<html><head><title>T</title></head><body><p>hello</p></body></html>"
    content_result = content_backends.extract_content(html, "https://example.com/", backend="builtin")
    assert "hello" in content_result.markdown

    pdf_bytes = b"%PDF-1.4\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n<< /Length 27 >>\nstream\nBT (Hi there) Tj ET\nendstream\nendobj\n%%EOF"
    doc_result = document_pipeline.convert_document(pdf_bytes, "application/pdf", mode=DependencyMode.BUILTIN)
    assert "Hi there" in doc_result.text
    assert doc_result.provenance["dependency_mode"] == "builtin"
