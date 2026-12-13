"""A completed download was called verified without anyone opening the file.

`_attach_browser_download_evidence` ended with:

    result["verification"] = {
        "status": "passed",
        "reason": "browser download completed",
    }

reached after checking only that the transfer reported `completed is True` and
that `path` is a non-empty string. Nothing read a byte. So a download that
finished and wrote an HTML error page -- or a truncated file, or the site's
"your session expired" page saved as `document.pdf` -- was reported as verified.

MEASURED on board 13's C26: `download_is_not_pdf`. The agent clicked download,
the click succeeded, and the artifact was not a PDF. The class verifier caught
it; Hydra did not, and reported `verification: passed` for a corrupt result.

THIS IS THE THIRD INSTANCE OF ONE CLASS in this project: an action's success
taken to be that it DISPATCHED rather than the state it PRODUCED. C24 and C17a
check outcomes -- a completion marker, a field read-back -- and are the more
reliable classes because of it.

The bytes are already in hand: `item["path"]` is a real file. Checking the magic
number costs one read of a few bytes and turns a silent corruption into a failed
action the run can retry.

ABSTAINS RATHER THAN GUESSES. Only extensions with an unambiguous signature are
judged. An unknown extension is not evidence of corruption, and failing it would
repeat the keyword-proxy mistake made three times in the benchmark checkers:
punishing something correct because the check could not understand it.
"""
from __future__ import annotations

import pathlib

import pytest

from hydra_aci.action_executor import ActionExecutor

PDF = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n"
ZIP = b"PK\x03\x04\x14\x00\x00\x00"
PNG = b"\x89PNG\r\n\x1a\n"
HTML = b"<!DOCTYPE html><html><head><title>Error</title></head>"


def _write(tmp_path: pathlib.Path, name: str, data: bytes) -> str:
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def test_the_helper_exists():
    assert hasattr(ActionExecutor, "_download_bytes_match_extension"), (
        "a download is still 'verified' without anyone opening the file"
    )


def test_a_real_pdf_verifies(tmp_path):
    ok, reason = ActionExecutor._download_bytes_match_extension(
        _write(tmp_path, "report.pdf", PDF)
    )
    assert ok is True, reason


def test_html_saved_as_pdf_is_rejected(tmp_path):
    """THE REGRESSION -- exactly what C26 downloaded."""
    ok, reason = ActionExecutor._download_bytes_match_extension(
        _write(tmp_path, "compressed.pdf", HTML)
    )
    assert ok is False
    assert "pdf" in reason.lower()


@pytest.mark.parametrize(
    "name,data",
    [("archive.zip", ZIP), ("sheet.xlsx", ZIP), ("doc.docx", ZIP),
     ("shot.png", PNG)],
)
def test_other_known_types_verify(tmp_path, name, data):
    ok, reason = ActionExecutor._download_bytes_match_extension(
        _write(tmp_path, name, data)
    )
    assert ok is True, reason


def test_a_wrong_signature_is_rejected(tmp_path):
    ok, _ = ActionExecutor._download_bytes_match_extension(
        _write(tmp_path, "archive.zip", PDF)
    )
    assert ok is False


def test_an_unknown_extension_abstains(tmp_path):
    """Not evidence of corruption. Failing it would repeat the keyword-proxy
    mistake: punishing something correct the check cannot understand."""
    ok, reason = ActionExecutor._download_bytes_match_extension(
        _write(tmp_path, "data.bin", b"\x00\x01\x02\x03")
    )
    assert ok is True
    assert "unknown" in reason.lower() or "not checked" in reason.lower()


def test_an_empty_file_is_rejected(tmp_path):
    """A zero-byte artifact is never the file that was asked for."""
    ok, reason = ActionExecutor._download_bytes_match_extension(
        _write(tmp_path, "empty.pdf", b"")
    )
    assert ok is False
    assert "empty" in reason.lower()


def test_a_missing_file_is_rejected(tmp_path):
    ok, reason = ActionExecutor._download_bytes_match_extension(
        str(tmp_path / "never-written.pdf")
    )
    assert ok is False


def test_an_unreadable_path_is_not_fatal():
    """A download path from another machine, a permissions error -- the check
    must report, never raise into the action pipeline."""
    ok, _ = ActionExecutor._download_bytes_match_extension(None)
    assert ok is False


def test_the_evidence_builder_consults_the_bytes():
    """The helper must be wired where `verification: passed` is written."""
    import inspect

    src = inspect.getsource(ActionExecutor._attach_browser_download_evidence)
    assert "_download_bytes_match_extension" in src, (
        "the download evidence still passes without opening the file"
    )
