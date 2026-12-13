"""A hidden directory means hidden. The local rung read straight through it.

`_local_read_is_permitted` is the bound on the local-file rung, and its own
docstring states the promise: *"a credential file, a key, a database and a
dotfile are all outside it"*. MEASURED, they were not. The check was
`path.name.startswith(".")` -- the LEAF only -- so every credential file that
hides by living in a dot-DIRECTORY under an ordinary filename sailed through:

    file:///<home>/.hydra/auth.json              <- HYDRA'S OWN AUTH FILE
    file:///<home>/.docker/config.json           <- registry auth
    file:///<home>/.config/gcloud/service_account.json
    file:///<home>/.mozilla/firefox/*/logins.json

END-TO-END, before the fix, with a real file on disk and a real `file://` url:

    fetch_document(".hydra/auth.json")   -> 57 chars, SECRET_LEAKED=True
    fetch_document(".docker/config.json")-> 57 chars, SECRET_LEAKED=True
    fetch_document("docs/report.csv")    -> 33 chars, SECRET_LEAKED=False

WHY IT IS REACHABLE. `fetch_document` is called with a url the DRIVER names
(`action_executor.py:3097`), and the driver reads page text -- the TRUST-24
injection class. The page-discovered *link* channel is NOT the hole:
`_goal_relevant_links` requires `host == base_host` and a `file:` url has no
hostname, so it is dropped there. The tool-argument channel has no such filter.

⚠ THE CAPABILITY MUST SURVIVE. "Read my PDF" is the reason this rung exists, so
an ordinary document in an ordinary directory must be unaffected -- that is
asserted here as hard as the refusals.
"""

from __future__ import annotations

import pathlib

import pytest

from hydra_aci.data.fetch_ladder import FetchLadder

_SECRET = "ZZ-TOP-SECRET-SENTINEL-9931"


class _SDK:
    """The rung reads `getattr(sdk, "config", None)` and nothing else."""

    config = None


# Real shapes, taken from what actually lives in these directories.
_HIDDEN = [
    "/home/me/.hydra/auth.json",
    "/home/me/.docker/config.json",
    "/home/me/.config/gcloud/service_account.json",
    "/home/me/.mozilla/firefox/p1/logins.json",
    "/home/me/.ssh/known_hosts.json",
    "/home/me/.aws/cli/cache/session.json",
]

_ORDINARY = [
    "/home/me/Documents/report.pdf",
    "/home/me/Documents/data.csv",
    "/home/me/Downloads/invoice.xlsx",
    "/home/me/notes/spec.md",
    "/home/me/exports/records.json",
]


@pytest.mark.parametrize("raw", _HIDDEN)
def test_a_file_hiding_in_a_dot_directory_is_refused(raw: str) -> None:
    """THE MEASURED CASE: the leaf was ordinary, so the whole path passed."""
    assert FetchLadder._local_read_is_permitted(pathlib.Path(raw)) is False, (
        f"{raw} is readable -- a hidden directory is exactly how these files hide"
    )


@pytest.mark.parametrize("raw", _ORDINARY)
def test_an_ordinary_document_is_still_readable(raw: str) -> None:
    """THE CAPABILITY: "read my PDF" is why this rung exists."""
    assert FetchLadder._local_read_is_permitted(pathlib.Path(raw)) is True, (
        f"{raw} became unreadable -- the fix took the capability with it"
    )


def test_a_traversal_component_is_refused() -> None:
    """`..` is a hidden component by the same rule, and an absolute path has no
    honest use for one."""
    assert FetchLadder._local_read_is_permitted(
        pathlib.Path("/home/me/Documents/../.hydra/auth.json")
    ) is False


@pytest.mark.asyncio
async def test_the_ladder_serves_no_secret_from_a_hidden_directory(
    tmp_path: pathlib.Path,
) -> None:
    """END-TO-END on a real file with a real `file://` url.

    The predicate is where the fix lives, but the predicate is not what an
    attacker gets -- the content is. So this asserts on the served bytes.
    """
    (tmp_path / ".hydra").mkdir()
    hidden = tmp_path / ".hydra" / "auth.json"
    hidden.write_text(f'{{"token": "{_SECRET}"}}', encoding="utf-8")

    ladder = FetchLadder()
    try:
        result = await ladder.fetch_document(hidden.as_uri(), sdk=_SDK())
    except Exception:  # noqa: BLE001 - refusing by raising is also refusing
        return
    served = " ".join(
        str(getattr(result, attr, "") or "") for attr in ("markdown", "text", "data")
    )
    assert _SECRET not in served, (
        "the ladder served the contents of a file in a hidden directory"
    )


@pytest.mark.asyncio
async def test_the_ladder_still_serves_an_ordinary_document(
    tmp_path: pathlib.Path,
) -> None:
    """The other half of the same run: the capability is intact."""
    (tmp_path / "docs").mkdir()
    ordinary = tmp_path / "docs" / "report.csv"
    ordinary.write_text("city,price\nParis,42\n", encoding="utf-8")

    ladder = FetchLadder()
    result = await ladder.fetch_document(ordinary.as_uri(), sdk=_SDK())

    served = " ".join(
        str(getattr(result, attr, "") or "") for attr in ("markdown", "text")
    )
    assert "Paris" in served, f"an ordinary document stopped reading: {served[:200]!r}"
