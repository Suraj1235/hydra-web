"""Local mirror of the CI docs-verify / evidence gate.

Two things must both stay green before any public benchmark claim ships:

1. ``python -m scripts.render_claims`` -- renders every claim in
   ``benchmarks/claims.json`` against today's evidence artifact
   (``benchmarks/results/latest.json``). This always exits 0: an unsatisfied
   evidence gate renders the honest ``UNGATED_PLACEHOLDER``, never an error
   and never a fabricated number.
2. ``tests/release/test_claims_are_backed.py`` +
   ``tests/release/test_documented_commands.py`` -- the tests that fail the
   build the moment an unbacked claim string appears in README/docs/gtm, or a
   documented command stops matching what actually ships.

This script runs both, in the same order and with the same blocking
semantics as the ``docs-verify`` job in ``.github/workflows/ci.yml``, so a
contributor can catch a broken claim or a stale doc locally before pushing.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    render_result = subprocess.run(
        [sys.executable, "-m", "scripts.render_claims"],
        cwd=REPO_ROOT,
    )
    if render_result.returncode != 0:
        print("verify_docs: scripts.render_claims failed", file=sys.stderr)
        return render_result.returncode

    test_result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/release/test_claims_are_backed.py",
            "tests/release/test_documented_commands.py",
            "-q",
        ],
        cwd=REPO_ROOT,
    )
    if test_result.returncode != 0:
        print(
            "verify_docs: claims-are-backed / documented-commands contracts failed",
            file=sys.stderr,
        )
        return test_result.returncode

    print("verify_docs: OK -- every public claim is either evidence-backed or an honest placeholder")
    return 0


if __name__ == "__main__":
    sys.exit(main())
