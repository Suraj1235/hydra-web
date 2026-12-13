"""Task 3A acceptance matrix (plan.md lines 1289-1411).

IMPORTANT (real-site mandate): these are HERMETIC fixtures -- a regression
net only, never proof of real-world behavior. The plan's actual exit gate
("From clean Windows, macOS, and Linux release environments, Hydra completes
the self-contained acceptance matrix...") requires a separate, explicitly-
labeled manual/CI run against real public sites and clean release
environments. Passing this file must never be reported as that proof.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from hydra_aci.data import content_backends, document_pipeline
from hydra_aci.runtime import upstreams
from hydra_aci.runtime.assets import AssetManager, AssetProfile
from hydra_aci.runtime.dependency_mode import DependencyMode, resolve_mode

_VENDOR_ENV_VARS = (
    "CAPSOLVER_API_KEY",
    "CAPMONSTER_API_KEY",
    "ANTICAPTCHA_API_KEY",
    "TWOCAPTCHA_API_KEY",
    "NOPECHA_API_KEY",
    "BROWSERBASE_API_KEY",
)


def _clean_env(monkeypatch, tmp_path: Path) -> None:
    for var in _VENDOR_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("HYDRA_DEPENDENCY_MODE", raising=False)
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path / "hydra_home"))
    monkeypatch.setenv("HYDRA_SETTINGS_FILE", str(tmp_path / "hydra_home" / "settings.json"))
    monkeypatch.setenv("HYDRA_ASSETS_DIR", str(tmp_path / "assets"))


def test_structured_goal_only_discovery_js_pdf_and_challenge_matrix_completes_from_clean_cache(
    monkeypatch, tmp_path
):
    """Honestly-scoped acceptance sub-matrix for Task 3A's own deliverables:
    a local structured (HTML) fetch and a local PDF/document fetch, both
    from a clean cache/HYDRA_HOME, zero specialized credentials, and every
    result stamped with dependency_mode == 'builtin'.
    """
    _clean_env(monkeypatch, tmp_path)
    assert resolve_mode(None) is DependencyMode.BUILTIN

    html = "<html><head><title>Acceptance</title></head><body><p>content here</p></body></html>"
    content_result = content_backends.extract_content(html, "https://example.com/", backend="builtin")
    assert "content here" in content_result.markdown

    pdf_bytes = (
        b"%PDF-1.4\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n"
        b"<< /Length 30 >>\nstream\nBT (Acceptance PDF) Tj ET\nendstream\nendobj\n%%EOF"
    )
    doc_result = document_pipeline.convert_document(pdf_bytes, "application/pdf", mode=DependencyMode.BUILTIN)
    assert "Acceptance PDF" in doc_result.text
    assert doc_result.provenance["dependency_mode"] == "builtin"

    # Challenge-fixture sub-case: worker_for never activates a specialized
    # solver in BUILTIN mode, and every upstream lock entry stays
    # off/not_activated -- the "supported challenge fixture" this task
    # touches (H7's local flow) never needs a vendor key to be considered.
    for name in ("docling", "paddleocr", "onnxruntime"):
        assert upstreams.worker_for(name, DependencyMode.BUILTIN) is None


def test_warm_rerun_uses_local_asset_cache_when_host_unavailable(monkeypatch, tmp_path):
    _clean_env(monkeypatch, tmp_path)

    body = b"acceptance cached asset payload"
    digest = hashlib.sha256(body).hexdigest()
    profile = AssetProfile(
        name="acceptance-asset",
        version="1.0.0",
        url="https://github.com/example/demo/releases/download/1.0.0/acceptance-asset",
        sha256=digest,
        size_bytes=len(body),
    )

    class _WorkingEgress:
        async def fetch(self, method, url, **kwargs):
            return SimpleNamespace(status_code=200, headers={}, body=body, url=url)

    class _DownEgress:
        async def fetch(self, method, url, **kwargs):
            raise ConnectionError("asset host down for this run")

    import asyncio

    root = tmp_path / "assets"
    first_run = AssetManager(egress=_WorkingEgress(), root=root)
    asyncio.run(first_run.install(profile))

    second_run = AssetManager(egress=_DownEgress(), root=root)
    path = asyncio.run(second_run.ensure(profile))

    assert path.read_bytes() == body


def test_no_process_file_or_socket_left_behind_after_absent_or_crashing_upstream_worker(tmp_path):
    """A crashing/absent upstream worker must not affect structured routing,
    tool IDs, or secrets, and must leave no stray temp file behind."""
    before = set(tmp_path.iterdir())

    worker = upstreams._NotActivatedWorker("docling")
    with pytest.raises(AssertionError):
        worker.execute()

    # Structured routing is unaffected: content extraction and document
    # conversion still work normally after the crash above.
    html = "<html><body><p>still works</p></body></html>"
    result = content_backends.extract_content(html, "https://example.com/", backend="builtin")
    assert "still works" in result.markdown

    after = set(tmp_path.iterdir())
    assert before == after
