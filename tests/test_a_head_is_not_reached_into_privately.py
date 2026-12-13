"""A head's private symbols were load-bearing in four other modules.

THE 100, item 80. MEASURED at HEAD -- four import sites reaching across a module
boundary for a name the owning head marked private with a leading underscore:

    mcp_engine.py:29            _relevance_score, _tokenise_goal   <- head4
    runtime/orchestrator.py     _helper_tools                      <- head4
    sdk.py                      _ranking_tuple, _tokenise_goal     <- head4
    verifier.py:10              _infer_schema_single               <- head3

Five symbols, 42 references across the tree, and NO public equivalent for any of
them -- neither head declared `__all__` at all.

WHY IT MATTERS, in the plan's own words: *the heads can't be changed safely while
private symbols are load-bearing elsewhere*. A head that renames its own
underscore-prefixed helper -- the one thing an underscore is supposed to license
-- silently breaks four modules that never agreed to depend on it.

THE FIX IS AN ALIAS, NOT A RENAME, and that is a blast-radius decision rather
than a stylistic one. Renaming touches all 42 references including 19 in tests;
publishing a public name and switching the FOUR external importers touches six
sites. Internal callers keep the private name, tests that exercise internals keep
working, and the head regains the freedom to change what is genuinely private.

⚠ TESTS ARE DELIBERATELY EXEMPT. A test reaching into internals is testing them,
which is legitimate; a production module doing it is coupling.
"""

from __future__ import annotations

import pathlib
import re

_ROOT = pathlib.Path(__file__).resolve().parents[1] / "hydra_aci"

#: `from ...heads.headN_x import _private` in any form.
_PRIVATE_HEAD_IMPORT = re.compile(
    r"from\s+[\w.]*heads\.head\d\w*\s+import\s+([^\n]+)"
)


def _private_head_imports() -> list[str]:
    offences: list[str] = []
    for path in sorted(_ROOT.rglob("*.py")):
        # A head may reach into its own siblings' internals: they are one layer.
        if path.parent.name == "heads":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in _PRIVATE_HEAD_IMPORT.finditer(text):
            imported = match.group(1)
            names = [n.strip().split(" as ")[0].strip() for n in imported.split(",")]
            private = [n for n in names if n.startswith("_")]
            if private:
                rel = path.relative_to(_ROOT.parent)
                offences.append(f"{rel}: {', '.join(private)}")
    return offences


def test_no_module_reaches_into_a_heads_privates() -> None:
    """THE MEASURED CASE: four modules bound to five private head symbols."""
    offences = _private_head_imports()

    assert not offences, (
        "these modules import a head's PRIVATE symbols, so the head cannot rename "
        "its own internals without breaking them:\n  " + "\n  ".join(offences)
    )


def test_the_reached_into_heads_declare_a_public_surface() -> None:
    """An `__all__` is what makes "public" a statement rather than an accident.

    Neither head declared one, so every symbol was equally (un)published and the
    underscore was the only signal -- which is exactly the signal that got
    ignored.

    ⚠ SCOPED TO THE TWO HEADS THIS UNIT PUBLISHES, and the narrowing is stated
    rather than quiet. An earlier version of this test asserted that EVERY head
    declares `__all__`. That is a different item -- 76, "a stable public
    capability contract" -- and writing a surface for six more heads would mean
    GUESSING what each one publishes. A wrong `__all__` is misleading
    documentation, which is worse than none.
    """
    missing = [
        name
        for name in ("head3_sniffer.py", "head4_schema.py")
        if "__all__"
        not in (_ROOT / "heads" / name).read_text(encoding="utf-8", errors="replace")
    ]

    assert not missing, f"heads with no declared public surface: {missing}"


def test_the_published_names_are_the_ones_other_modules_need() -> None:
    """The alias must actually resolve, and to the same object as the private
    name -- an alias that drifts is worse than the coupling it replaced."""
    from hydra_aci.heads import head3_sniffer, head4_schema

    pairs = [
        (head4_schema, "relevance_score", "_relevance_score"),
        (head4_schema, "tokenise_goal", "_tokenise_goal"),
        (head4_schema, "ranking_tuple", "_ranking_tuple"),
        (head4_schema, "helper_tools", "_helper_tools"),
        (head3_sniffer, "infer_schema_single", "_infer_schema_single"),
    ]
    for module, public, private in pairs:
        assert hasattr(module, public), f"{module.__name__}.{public} is not published"
        assert getattr(module, public) is getattr(module, private), (
            f"{module.__name__}.{public} has drifted from {private}"
        )
