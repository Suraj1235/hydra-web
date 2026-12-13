from __future__ import annotations

import hashlib
import time
import zlib
from pathlib import Path

import pytest

from benchmarks.ilovepdf_case import (
    CASE_ID,
    TARGET_URL,
    build_deterministic_pdf_bytes,
    prepare_case,
    verify_case,
)


def _successful_run(case, output_path: Path) -> dict:
    upload_at = case.started_at_ns + 1
    submit_at = upload_at + 1
    download_at = max(submit_at + 1, time.time_ns())
    return {
        "status": "completed",
        "answer": "The PDF was compressed and downloaded.",
        "trace": [
            {
                "action": "set_input_files",
                "args": {"path": str(case.input.path)},
                "status": "success",
                "timestamp_ns": upload_at,
            },
            {
                "action": "click",
                "args": {"target": "Compress PDF"},
                "status": "success",
                "timestamp_ns": submit_at,
            },
        ],
        "artifacts": {
            "browser_downloads": [
                {
                    "browser_download": True,
                    "completed": True,
                    "path": str(output_path),
                    "suggested_filename": output_path.name,
                    "source_url": "https://www.ilovepdf.com/download/example",
                    "initiated_at_ns": submit_at + 1,
                    "completed_at_ns": download_at,
                    "trigger_trace_index": 1,
                }
            ]
        },
    }


def _fresh_download(case, *, padding_lines: int = 1) -> Path:
    output = case.download_dir / "hydra-c26_compressed.pdf"
    output.write_bytes(build_deterministic_pdf_bytes(padding_lines=padding_lines))
    return output


def test_prepare_case_is_deterministic_valid_and_highly_compressible(
    tmp_path: Path,
) -> None:
    first = prepare_case(tmp_path / "first")
    second = prepare_case(tmp_path / "second")

    first_bytes = first.input.path.read_bytes()
    second_bytes = second.input.path.read_bytes()

    assert first.spec.n == CASE_ID == "C26"
    assert first.spec.target == TARGET_URL == "https://www.ilovepdf.com/compress_pdf"
    assert str(first.input.path) in first.spec.goal
    assert "recommended compression" in first.spec.goal.lower()
    assert first_bytes == second_bytes
    assert first_bytes.startswith(b"%PDF-")
    assert first_bytes.rstrip().endswith(b"%%EOF")
    assert len(first_bytes) > 1_000_000
    assert len(zlib.compress(first_bytes, level=9)) < len(first_bytes) // 20
    assert first.input.sha256 == hashlib.sha256(first_bytes).hexdigest()
    assert first.input.size_bytes == len(first_bytes)
    assert first.downloads_before == ()


def test_c26_is_the_additive_twenty_ninth_live_board_case() -> None:
    from benchmarks.realsite_board import build_tasks

    tasks = build_tasks()

    assert len(tasks) == 29
    c26 = [task for task in tasks if task.n == CASE_ID]
    assert len(c26) == 1
    assert c26[0].target == TARGET_URL
    assert c26[0].notes.startswith("handled separately")


def test_verifier_accepts_only_a_bound_browser_import_compress_export_flow(
    tmp_path: Path,
) -> None:
    case = prepare_case(tmp_path)
    output = _fresh_download(case)

    outcome = verify_case(case, _successful_run(case, output))

    assert outcome.passed is True, outcome.failures
    assert outcome.failures == ()
    assert outcome.report["case_id"] == CASE_ID
    assert outcome.report["input"] == {
        "path": str(case.input.path.resolve()),
        "sha256": case.input.sha256,
        "size_bytes": case.input.size_bytes,
    }
    assert outcome.report["output"]["path"] == str(output.resolve())
    assert (
        outcome.report["output"]["sha256"]
        == hashlib.sha256(output.read_bytes()).hexdigest()
    )
    assert outcome.report["output"]["size_bytes"] == output.stat().st_size
    assert outcome.report["compression"]["saved_bytes"] > 0
    assert 0 < outcome.report["compression"]["output_to_input_ratio"] < 1


def test_verifier_accepts_governed_visual_id_click_as_compression_submit(
    tmp_path: Path,
) -> None:
    case = prepare_case(tmp_path)
    output = _fresh_download(case)
    run = _successful_run(case, output)
    run["trace"][1]["action"] = "id_click"

    outcome = verify_case(case, run)

    assert outcome.passed is True, outcome.failures


def test_verifier_rejects_answer_prose_without_machine_evidence(tmp_path: Path) -> None:
    case = prepare_case(tmp_path)

    outcome = verify_case(
        case,
        {
            "status": "completed",
            "answer": "I uploaded, compressed, and downloaded the PDF.",
        },
    )

    assert outcome.passed is False
    assert set(outcome.failures) >= {
        "missing_bound_upload_evidence",
        "missing_compression_submission_evidence",
        "missing_browser_download_evidence",
    }


def test_verifier_rejects_a_preexisting_download(tmp_path: Path) -> None:
    downloads = tmp_path / "downloads"
    downloads.mkdir(parents=True)
    stale = downloads / "already-there.pdf"
    stale.write_bytes(build_deterministic_pdf_bytes(padding_lines=1))
    case = prepare_case(tmp_path)

    outcome = verify_case(case, _successful_run(case, stale))

    assert outcome.passed is False
    assert "download_existed_before_attempt" in outcome.failures


def test_verifier_rejects_upload_of_a_different_file(tmp_path: Path) -> None:
    case = prepare_case(tmp_path)
    other = tmp_path / "other.pdf"
    other.write_bytes(case.input.path.read_bytes())
    output = _fresh_download(case)
    run = _successful_run(case, output)
    run["trace"][0]["args"]["path"] = str(other)

    outcome = verify_case(case, run)

    assert outcome.passed is False
    assert "missing_bound_upload_evidence" in outcome.failures


@pytest.mark.parametrize(
    ("payload", "expected_failure"),
    [
        (b"not a pdf", "download_is_not_pdf"),
        (b"", "download_is_empty"),
    ],
)
def test_verifier_rejects_invalid_download_bytes(
    tmp_path: Path,
    payload: bytes,
    expected_failure: str,
) -> None:
    case = prepare_case(tmp_path)
    output = case.download_dir / "invalid.pdf"
    output.write_bytes(payload)

    outcome = verify_case(case, _successful_run(case, output))

    assert outcome.passed is False
    assert expected_failure in outcome.failures


def test_verifier_rejects_a_pdf_that_is_not_smaller(tmp_path: Path) -> None:
    case = prepare_case(tmp_path)
    output = case.download_dir / "not-compressed.pdf"
    output.write_bytes(case.input.path.read_bytes())

    outcome = verify_case(case, _successful_run(case, output))

    assert outcome.passed is False
    assert "download_not_smaller_than_input" in outcome.failures


def test_verifier_requires_submit_after_upload_and_download_after_submit(
    tmp_path: Path,
) -> None:
    case = prepare_case(tmp_path)
    output = _fresh_download(case)
    run = _successful_run(case, output)
    run["trace"].reverse()
    run["artifacts"]["browser_downloads"][0]["trigger_trace_index"] = 0

    outcome = verify_case(case, run)

    assert outcome.passed is False
    assert "compression_submission_not_after_upload" in outcome.failures


def test_verifier_rejects_non_browser_or_out_of_directory_download(
    tmp_path: Path,
) -> None:
    case = prepare_case(tmp_path)
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(build_deterministic_pdf_bytes(padding_lines=1))
    run = _successful_run(case, outside)
    run["artifacts"]["browser_downloads"][0]["browser_download"] = False

    outcome = verify_case(case, run)

    assert outcome.passed is False
    assert "missing_browser_download_evidence" in outcome.failures


def test_verifier_rejects_tampered_input_fixture(tmp_path: Path) -> None:
    case = prepare_case(tmp_path)
    case.input.path.write_bytes(case.input.path.read_bytes() + b"\n% tampered\n")
    output = _fresh_download(case)

    outcome = verify_case(case, _successful_run(case, output))

    assert outcome.passed is False
    assert "input_fixture_changed" in outcome.failures
