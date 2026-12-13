"""Task 0 regression: heavy upstream modules stay OFF the structured path.

plan.md boundary invariant 2A.1 #9: "Heavy modules are lazy: importing Hydra
for a structured API/MCP task must NOT import Playwright/Camoufox/Patchright/
NumPy/ONNX/OpenCV/Paddle/Docling/Crawl4AI."

This mirrors tests/performance/test_slo.py's subprocess-isolation rationale:
a fresh interpreter has an empty sys.modules for everything except the
stdlib, so whatever shows up after ``import hydra_aci.sdk`` was imported BY
that import, and only by that import -- unaffected by whatever other tests
in the same pytest worker process may have already imported.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap

_HEAVY_MODULES = (
    "playwright",
    "camoufox",
    "patchright",
    "numpy",
    "onnxruntime",
    "cv2",
    "paddle",
    "paddleocr",
    "docling",
    "crawl4ai",
)

_IMPORT_PROBE = textwrap.dedent(
    """
    import sys
    import hydra_aci.sdk  # noqa: F401  -- the import under test

    for module_name in {modules!r}:
        print(f"{{module_name}}_imported={{module_name in sys.modules}}")
    """
).format(modules=_HEAVY_MODULES)


def _run_import_probe(tmp_path) -> str:
    import os

    env = dict(os.environ)
    env["HYDRA_ARCHIVE_DB"] = str(tmp_path / "lazy_import_probe_archive.db")
    env["HYDRA_AUTH_FILE"] = str(tmp_path / "lazy_import_probe_no_auth.json")
    env.pop("HYDRA_AUTHORIZED_USE", None)

    result = subprocess.run(
        [sys.executable, "-c", _IMPORT_PROBE],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert result.returncode == 0, (
        f"lazy-import probe subprocess failed:\n"
        f"stdout={result.stdout}\nstderr={result.stderr}"
    )
    return result.stdout


def _probe_flag(stdout: str, module_name: str) -> bool:
    marker = f"{module_name}_imported="
    for line in stdout.splitlines():
        if line.startswith(marker):
            return line[len(marker):].strip() == "True"
    raise AssertionError(f"probe did not report {marker!r}; stdout={stdout!r}")


def test_importing_sdk_never_imports_heavy_upstream_modules(tmp_path):
    stdout = _run_import_probe(tmp_path)
    imported = [name for name in _HEAVY_MODULES if _probe_flag(stdout, name)]
    assert imported == [], (
        "importing hydra_aci.sdk for a structured API/MCP task eagerly "
        f"imported heavy upstream module(s): {imported} -- these must stay "
        "lazy (plan.md boundary invariant 2A.1 #9)."
    )
