"""A file that is internally consistent can still be the wrong file.

MEASURED — the actual artifact record from a failing C26 run
(`https://www.ilovepdf.com/compress_pdf`, goal: "...download the resulting
compressed PDF..."):

    path: ...\\downloads\\ilovepdf_compressed.zip   size_bytes: 1480
    failures: ["download_is_not_pdf", "run_not_completed"]

The file LANDED, COMPLETED and WAS OPENED. `_download_bytes_match_extension`
(`action_executor.py:1210`) looked `.zip` up in `_DOWNLOAD_MAGIC`, found
`PK\\x03\\x04`, returned True -- so `action_executor.py:1398` stamped
`verification: passed, "browser download completed and its bytes match its
type"` and left `success = True`.

iLovePDF served a ZIP because the run had uploaded the file more than once, so
the compress job had two members. Hydra certified it.

THE DEFECT IS THE PREDICATE, not the wait window: the check asks "do these bytes
match this FILENAME?" when the question that matters is "is this the artifact the
GOAL asked for?". A file that is internally consistent and wrong passes -- the
worst outcome available.

⚠ THE EXPECTATION ALREADY EXISTS AND IS ALREADY COMPUTED. `_goal_expected_file_suffixes`
(`llm_policy.py:3166`) derives exactly `{"pdf"}` from this goal (measured), and
`_entry_has_verified_browser_download` already REJECTS the zip with it -- silently,
at answer-grounding time, by filename, telling the driver nothing. So the run knew
the artifact was wrong and declined to say so, which is why the driver clicked
download three more times.

THE RULE, and it is the item-53 ruling applied here -- A FILTER, NOT A VETO:
  * exactly ONE kind declared, bytes are a DIFFERENT KNOWN kind -> FAILED, named.
  * declared kind met                                           -> PASSED.
  * nothing declared, or MORE than one kind, or an unknown kind -> UNJUDGED.
`unjudged` must never read as failure: refusing a correct artifact is a false
wall, which this project rates worse than the bug being fixed.
"""

from __future__ import annotations

from hydra_aci.action_executor import ActionExecutor


def test_a_zip_does_not_satisfy_a_goal_that_asked_for_a_pdf() -> None:
    """THE DEFECT, exactly as measured."""
    ok, reason = ActionExecutor._download_matches_expected_kind(
        "ilovepdf_compressed.zip", {"pdf"}
    )

    assert ok is False
    assert "pdf" in reason.lower() and "zip" in reason.lower(), reason


def test_the_declared_kind_being_met_still_passes() -> None:
    """THE BOUND THAT MATTERS MOST -- the amortized happy path is untouched."""
    ok, reason = ActionExecutor._download_matches_expected_kind(
        "compressed.pdf", {"pdf"}
    )

    assert ok is not False, reason


def test_a_goal_declaring_no_kind_is_never_judged() -> None:
    """Most goals name no artifact kind. They must behave exactly as before --
    `_goal_expected_file_suffixes` returns an empty set for them (measured)."""
    ok, _reason = ActionExecutor._download_matches_expected_kind(
        "whatever.zip", set()
    )

    assert ok is None


def test_an_ambiguous_goal_is_never_judged() -> None:
    """A goal naming two kinds ("download the pdf and the csv" -> {'csv','pdf'},
    measured) cannot say which artifact this download is. Abstain rather than
    guess -- guessing here refuses correct work."""
    ok, _reason = ActionExecutor._download_matches_expected_kind(
        "report.csv", {"csv", "pdf"}
    )

    assert ok is None


def test_an_unknown_extension_is_never_judged() -> None:
    """`_download_bytes_match_extension` already abstains on an extension it
    cannot check (action_executor.py:1237-1239); this must abstain the same way
    rather than invent a verdict from a name."""
    ok, _reason = ActionExecutor._download_matches_expected_kind(
        "artifact.bin", {"pdf"}
    )

    assert ok is None


def test_a_missing_path_is_never_judged() -> None:
    for path in (None, "", 17):
        assert ActionExecutor._download_matches_expected_kind(path, {"pdf"})[0] is None


def test_the_kind_check_is_case_and_dot_insensitive() -> None:
    assert ActionExecutor._download_matches_expected_kind("R.PDF", {"pdf"})[0] is not False
    assert ActionExecutor._download_matches_expected_kind("R.ZIP", {".pdf"})[0] is False


# --- the effect at the seam, not the predicate ------------------------------

import pathlib  # noqa: E402

import pytest  # noqa: E402

ZIP = b"PK\x03\x04" + b"\x00" * 32
PDF = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n"


class _Transfer:
    def __init__(self, records):
        self._records = list(records)

    def artifacts(self):
        return {"browser_downloads": list(self._records)}

    async def drain(self, timeout=None):
        return {"browser_downloads": list(self._records)}


def _executor(transfer, expected):
    ex = ActionExecutor(sdk=None)
    ex._get_session = lambda _sid: {
        "file_transfer": transfer,
        "expected_download_suffixes": expected,
    }
    return ex


def _landed(tmp_path: pathlib.Path, name: str, data: bytes) -> dict:
    path = tmp_path / name
    path.write_bytes(data)
    return {"browser_download": True, "completed": True, "path": str(path)}


@pytest.mark.asyncio
async def test_the_zip_that_was_certified_now_fails_the_action(tmp_path) -> None:
    """⚠ ASSERTS THE RESULT DICT, NOT THE PREDICATE. Repeatedly in this project a
    correct helper has shipped whose verdict never reached what a caller reads.
    This is the exact measured artifact: a valid zip, for a goal that asked for a
    pdf, which was stamped `verification: passed, success: True`."""
    record = _landed(tmp_path, "ilovepdf_compressed.zip", ZIP)
    result = {"success": True}

    await _executor(_Transfer([record]), {"pdf"})._attach_browser_download_evidence(
        result, "s", since=0, require=False
    )

    assert result["success"] is False, result
    assert result["verification"]["status"] == "failed", result["verification"]
    blob = f"{result['verification'].get('reason')} {result.get('error')}".lower()
    assert "pdf" in blob and "zip" in blob, blob


@pytest.mark.asyncio
async def test_the_requested_artifact_still_passes(tmp_path) -> None:
    """THE BOUND: the correct file is untouched."""
    record = _landed(tmp_path, "compressed.pdf", PDF)
    result = {"success": True}

    await _executor(_Transfer([record]), {"pdf"})._attach_browser_download_evidence(
        result, "s", since=0, require=False
    )

    assert result["success"] is True, result
    assert result["verification"]["status"] == "passed", result["verification"]


@pytest.mark.asyncio
async def test_a_run_that_declared_no_kind_is_unchanged(tmp_path) -> None:
    """⚠ THE FALSE-WALL BOUND. Most runs declare no artifact kind; a zip must
    still pass for them, exactly as before this change."""
    record = _landed(tmp_path, "bundle.zip", ZIP)
    result = {"success": True}

    await _executor(_Transfer([record]), set())._attach_browser_download_evidence(
        result, "s", since=0, require=False
    )

    assert result["success"] is True, result
    assert result["verification"]["status"] == "passed", result["verification"]
