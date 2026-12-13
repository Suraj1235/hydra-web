"""The WHOLE repo must stay lint clean.

The project already asserted zero F401 on ONE file
(tests/webvoyager/test_run_webvoyager_driver.py). That narrow gate meant lint
regressions anywhere else were invisible: an audit of the 26 files changed in one
session turned up 10 errors that no test would ever have caught, including 3x F401 and
an F811 imported wholesale when benchmarks/realsite_board.py was landed into the repo.

Scope is now the WHOLE repo -- package, board instrument, and tests. It began as
package+instrument only, because tests/ still carried 7 pre-existing errors (6x E702 in
test_compliance.py from the pre-northstar baseline, 1x F841 in test_llm_policy.py
predating this work). Those were then fixed deliberately rather than left behind a
permanent exception, so the exception is gone and nothing is excluded.

The F841 was READ before being deleted, in case an unused variable meant a MISSING
assertion: it did not -- that test asserts on `budgets`, which is its entire purpose,
and the unused name was a leftover.

Implementation notes, both learned the hard way:
  * ABSOLUTE paths -- a relative target silently depends on the process CWD being the
    repo root, which no test should assume.
  * a generous timeout -- the sibling ruff test failed once inside a slow full-tree
    sweep and passed in a faster one, consistent with a 60s subprocess bound being
    exceeded under load rather than any lint violation.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SHIPPED = ("hydra_aci", "benchmarks", "tests")


def test_shipped_code_has_no_lint_errors():
    targets = [str(ROOT / name) for name in SHIPPED]
    result = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--output-format=concise", *targets],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=str(ROOT),
    )
    assert result.returncode == 0, (
        "ruff reported errors in "
        f"({', '.join(SHIPPED)}):\n{result.stdout}\n{result.stderr}"
    )


def test_shipped_code_has_no_unused_imports_specifically():
    """F401 called out on its own: it is the class that rode in with a landed file and
    the one the pre-existing narrow gate was written to catch."""
    targets = [str(ROOT / name) for name in SHIPPED]
    result = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--select", "F401",
         "--output-format=concise", *targets],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=str(ROOT),
    )
    assert "F401" not in result.stdout, result.stdout
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"

def test_type_check_is_clean():
    """`mypy hydra_aci` -- the exact command CI runs (.github/workflows/ci.yml:35).

    It was CI-only, and that is how 49 commits of this session went by without it ever
    being run locally: the loop gated with pytest and ruff, so 5 type errors introduced
    by an extraction refactor sat unnoticed while CI would have rejected them. CI stays
    the backstop; this is the fast local signal that was missing.

    Scope matches CI exactly (hydra_aci only). tests/ is NOT type-checked by either, and
    widening that is a separate decision, not something to smuggle in here.
    """
    result = subprocess.run(
        [sys.executable, "-m", "mypy", "hydra_aci"],
        capture_output=True,
        text=True,
        timeout=600,
        cwd=str(ROOT),
    )
    assert result.returncode == 0, (
        "mypy reported errors in hydra_aci (this is exactly what CI runs):" 
        + "\n" + result.stdout + result.stderr
    )
