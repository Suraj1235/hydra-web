"""Contracts for the Task 19 architecture docs pages.

Each of these pages describes a BUILT feature by architecture and honest
current-state, grounded in the real implementation modules. None of them may
introduce a fabricated benchmark/coverage number, and none may reintroduce
the retired "12 of 13" framing the main README's honesty guards already
forbid (see tests/release/test_documented_commands.py).
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"

# Forbidden regardless of context: a retired, over-precise framing this
# project has already walked back (mirrors test_documented_commands.py's own
# guard on README.md).
_FORBIDDEN_ANYWHERE = ("12 of 13",)

# One page per BUILT feature this task documents, plus its key architectural
# terms -- grounded directly in the module the page describes.
_PAGE_REQUIRED_TERMS = {
    "browser-as-probe.md": [
        "hydra_aci/probe.py",
        "run_probe_loop",
        "promotion_gate",
        "CompiledCapabilityVerifier",
        "fail-closed",
    ],
    "web-memory.md": [
        "FreshnessChecker",
        "tenant",
        "migration",
        "check_liveness",
    ],
    "mcp-broker.md": [
        "ConnectionPool",
        "StreamableHttpTransport",
        "MCPTrustSubject",
        "identity_id",
        "build_child_environment",
    ],
    "security-model.md": [
        "SecretHandle",
        "execute_injection",
        "EgressPolicy",
        "MutationAuthorizationStore",
        "resolve_handle",
    ],
    "README.md": [
        "browser-as-probe.md",
        "web-memory.md",
        "mcp-broker.md",
        "security-model.md",
        "compatibility.md",
    ],
}


def _read(name: str) -> str:
    path = DOCS / name
    assert path.is_file(), f"expected docs/{name} to exist"
    return path.read_text(encoding="utf-8")


def test_every_task_19_docs_page_exists_with_content():
    for name in _PAGE_REQUIRED_TERMS:
        text = _read(name)
        assert len(text.strip()) > 0, f"docs/{name} is empty"


def test_every_task_19_docs_page_contains_its_key_architectural_terms():
    for name, terms in _PAGE_REQUIRED_TERMS.items():
        text = _read(name)
        for term in terms:
            assert term in text, f"docs/{name} is missing expected term {term!r}"


def test_no_docs_page_reintroduces_the_retired_precise_ratio_framing():
    for name in _PAGE_REQUIRED_TERMS:
        text = _read(name)
        for forbidden in _FORBIDDEN_ANYWHERE:
            assert forbidden not in text, f"docs/{name} contains retired framing {forbidden!r}"


def test_no_docs_page_states_a_bare_web_coverage_percentage():
    """A '% of the web'-shaped claim is only ever allowed alongside the
    project's own north-star/hypothesis framing -- never as a bare, standalone
    statistic (mirrors README's 'no percentage of the worldwide web is
    asserted today' guard).
    """
    pattern = re.compile(r"\d+(\.\d+)?%\s+of\s+the\s+(worldwide\s+)?web", re.IGNORECASE)
    for name in _PAGE_REQUIRED_TERMS:
        text = _read(name)
        for match in pattern.finditer(text):
            window = text[max(0, match.start() - 400) : match.end() + 400].lower()
            assert "north-star" in window or "hypothesis" in window, (
                f"docs/{name} states a bare web-coverage percentage without "
                "north-star/hypothesis framing"
            )


def test_docs_readme_links_every_new_page_and_the_existing_compatibility_matrix():
    index = _read("README.md")
    for target in (
        "browser-as-probe.md",
        "web-memory.md",
        "mcp-broker.md",
        "security-model.md",
        "compatibility.md",
        "h8-web-memory.md",
    ):
        assert f"({target})" in index, f"docs/README.md does not link {target}"
