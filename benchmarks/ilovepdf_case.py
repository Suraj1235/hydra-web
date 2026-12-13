"""Independent live-board case for PDF import/export through iLovePDF.

This module deliberately does not modify or import ``realsite_board``. It defines
the proposed C26 case, prepares an attempt-scoped fixture, and independently
verifies browser transfer evidence plus the downloaded bytes. A future board
integration only needs to translate :class:`ILovePDFCaseSpec` into its TaskSpec
and retain the browser-download artifact contract documented below.

Expected run-result evidence::

    {
        "status": "completed",
        "trace": [
            {"action": "set_input_files", "args": {"path": "..."},
             "status": "success", "timestamp_ns": 123},
            {"action": "click", "args": {"target": "Compress PDF"},
             "status": "success", "timestamp_ns": 124},
        ],
        "artifacts": {"browser_downloads": [{
            "browser_download": True,
            "completed": True,
            "path": "...",
            "source_url": "https://www.ilovepdf.com/...",
            "initiated_at_ns": 125,
            "completed_at_ns": 126,
            "trigger_trace_index": 1,
        }]},
    }

Answer text is intentionally ignored by the verifier.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

CASE_ID = "C26"
TARGET_URL = "https://www.ilovepdf.com/compress_pdf"
DEFAULT_PADDING_LINES = 18_000
INPUT_FILENAME = "hydra-c26-compressible.pdf"

_UPLOAD_ACTIONS = {
    "file_upload",
    "set_input_files",
    "upload_file",
    "upload_files",
    "upload_pdf",
}
_SUBMIT_ACTIONS = {
    "click", "id_click", "compress_pdf", "press_key", "submit", "submit_form",
}
_SUCCESS_STATUSES = {"completed", "ok", "success", "succeeded"}


@dataclass(frozen=True)
class FileRecord:
    path: Path
    sha256: str
    size_bytes: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path.resolve()),
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
        }


@dataclass(frozen=True)
class ILovePDFCaseSpec:
    n: str
    category: str
    target: str
    goal: str
    max_steps: int
    timeout_s: float
    notes: str


@dataclass(frozen=True)
class PreparedILovePDFCase:
    spec: ILovePDFCaseSpec
    input: FileRecord
    download_dir: Path
    downloads_before: tuple[FileRecord, ...]
    started_at_ns: int


@dataclass(frozen=True)
class VerificationOutcome:
    passed: bool
    failures: tuple[str, ...]
    report: dict[str, Any]


def build_deterministic_pdf_bytes(
    *, padding_lines: int = DEFAULT_PADDING_LINES
) -> bytes:
    """Build a valid one-page PDF with a large, intentionally redundant stream.

    The content stream contains ordinary PDF drawing text followed by repeated
    comments. The comments are valid stream content and make the source fixture
    large while remaining highly compressible by a normal PDF optimizer. No
    timestamps, random IDs, filesystem paths, or network data enter the bytes.
    """
    if isinstance(padding_lines, bool) or not isinstance(padding_lines, int):
        raise TypeError("padding_lines must be an integer")
    if padding_lines < 0:
        raise ValueError("padding_lines must be non-negative")

    visible_content = (
        b"BT\n"
        b"/F1 18 Tf\n"
        b"72 720 Td\n"
        b"(Hydra C26 deterministic PDF compression fixture) Tj\n"
        b"ET\n"
    )
    padding = (
        b"% HYDRA-C26-COMPRESSIBLE-PADDING-"
        b"000000000000000000000000000000000000000000000000\n"
    ) * padding_lines
    content = visible_content + padding

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length "
        + str(len(content)).encode("ascii")
        + b" >>\nstream\n"
        + content
        + b"endstream",
    ]

    document = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(document))
        document.extend(f"{number} 0 obj\n".encode("ascii"))
        document.extend(body)
        document.extend(b"\nendobj\n")

    xref_offset = len(document)
    document.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    document.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        document.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    document.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode("ascii")
    )
    result = bytes(document)
    if not _generated_pdf_is_well_formed(result):
        raise AssertionError("internal C26 fixture writer produced a malformed PDF")
    return result


def prepare_case(work_dir: Path | str) -> PreparedILovePDFCase:
    """Create one attempt-scoped C26 fixture and snapshot prior downloads."""
    root = Path(work_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    download_dir = root / "downloads"
    download_dir.mkdir(parents=True, exist_ok=True)
    downloads_before = tuple(
        _file_record(path)
        for path in sorted(download_dir.iterdir(), key=lambda item: item.name)
        if path.is_file() and not path.is_symlink()
    )

    input_path = root / INPUT_FILENAME
    input_path.write_bytes(build_deterministic_pdf_bytes())
    input_record = _file_record(input_path)
    started_at_ns = time.time_ns()
    goal = (
        f"At {TARGET_URL}, upload the local PDF file at '{input_path}'. "
        "Keep Recommended Compression selected, click Compress PDF, wait for processing, "
        f"and download the resulting compressed PDF into '{download_dir}'. "
        "Return the downloaded file path and observed before/after sizes; do not merely "
        "describe the steps."
    )
    spec = ILovePDFCaseSpec(
        n=CASE_ID,
        category="file-import-export",
        target=TARGET_URL,
        goal=goal,
        max_steps=14,
        timeout_s=420.0,
        notes=(
            "Real public import/export task. PASS requires attempt-bound browser upload, "
            "compression submission, and a fresh smaller PDF download."
        ),
    )
    return PreparedILovePDFCase(
        spec=spec,
        input=input_record,
        download_dir=download_dir,
        downloads_before=downloads_before,
        started_at_ns=started_at_ns,
    )


def verify_case(
    case: PreparedILovePDFCase,
    run_result: Mapping[str, Any],
) -> VerificationOutcome:
    """Verify C26 using trace, browser-event, and filesystem evidence only."""
    failures: list[str] = []
    trace = _mapping_sequence(run_result.get("trace"))
    current_input = _safe_file_record(case.input.path)
    input_unchanged = current_input == case.input
    if not input_unchanged:
        _fail(failures, "input_fixture_changed")

    upload_index, upload_at = _find_bound_upload(
        trace, case.input.path, case.started_at_ns
    )
    if upload_index is None:
        _fail(failures, "missing_bound_upload_evidence")

    submit_index, submit_at = _find_compression_submit(
        trace,
        after_index=upload_index,
        after_timestamp_ns=upload_at,
    )
    if submit_index is None:
        _fail(failures, "missing_compression_submission_evidence")
        if upload_index is not None and _has_compression_submit(trace):
            _fail(failures, "compression_submission_not_after_upload")

    download_events = _download_events(run_result)
    download_event = _select_browser_download(download_events)
    output_record: FileRecord | None = None
    if download_event is None:
        _fail(failures, "missing_browser_download_evidence")
    else:
        output_record = _verify_download_event(
            case,
            download_event,
            submit_index=submit_index,
            submit_at_ns=submit_at,
            failures=failures,
        )

    if str(run_result.get("status") or "").lower() != "completed":
        _fail(failures, "run_not_completed")

    input_dict = case.input.as_dict()
    output_dict = output_record.as_dict() if output_record else None
    compression: dict[str, Any] | None = None
    if output_record is not None and case.input.size_bytes:
        saved = case.input.size_bytes - output_record.size_bytes
        compression = {
            "saved_bytes": saved,
            "output_to_input_ratio": round(
                output_record.size_bytes / case.input.size_bytes,
                6,
            ),
        }

    report = {
        "case_id": case.spec.n,
        "target": case.spec.target,
        "passed": not failures,
        "input": input_dict,
        "output": output_dict,
        "compression": compression,
        "evidence": {
            "input_unchanged": input_unchanged,
            "upload_trace_index": upload_index,
            "compression_submit_trace_index": submit_index,
            "browser_download_event": download_event is not None,
        },
        "failures": list(failures),
    }
    return VerificationOutcome(
        passed=not failures,
        failures=tuple(failures),
        report=report,
    )


def _generated_pdf_is_well_formed(data: bytes) -> bool:
    if not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
        return False
    match = re.search(rb"startxref\s+(\d+)\s+%%EOF\s*$", data)
    if not match:
        return False
    xref_offset = int(match.group(1))
    if not data[xref_offset:].startswith(b"xref\n"):
        return False
    for number in range(1, 6):
        marker = f"{number} 0 obj\n".encode("ascii")
        if marker not in data:
            return False
    return b"/Root 1 0 R" in data and b"/Type /Page" in data


def _file_record(path: Path) -> FileRecord:
    data = path.read_bytes()
    return FileRecord(
        path=path.resolve(),
        sha256=hashlib.sha256(data).hexdigest(),
        size_bytes=len(data),
    )


def _safe_file_record(path: Path) -> FileRecord | None:
    try:
        if not path.is_file() or path.is_symlink():
            return None
        return _file_record(path)
    except OSError:
        return None


def _mapping_sequence(value: Any) -> list[Mapping[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    return [entry for entry in value if isinstance(entry, Mapping)]


def _entry_succeeded(entry: Mapping[str, Any]) -> bool:
    if entry.get("success") is True:
        return True
    return str(entry.get("status") or "").lower() in _SUCCESS_STATUSES


def _entry_action(entry: Mapping[str, Any]) -> str:
    return str(entry.get("action") or entry.get("tool") or "").strip().lower()


def _entry_timestamp(entry: Mapping[str, Any]) -> int | None:
    value = entry.get("timestamp_ns")
    if isinstance(value, bool):
        return None
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _entry_arguments(entry: Mapping[str, Any]) -> Mapping[str, Any]:
    arguments = entry.get("args")
    if not isinstance(arguments, Mapping):
        arguments = entry.get("arguments")
    return arguments if isinstance(arguments, Mapping) else {}


def _same_path(left: Path | str, right: Path | str) -> bool:
    left_normalized = os.path.normcase(str(Path(left).expanduser().resolve()))
    right_normalized = os.path.normcase(str(Path(right).expanduser().resolve()))
    return left_normalized == right_normalized


def _argument_paths(arguments: Mapping[str, Any]) -> list[str]:
    values: list[Any] = []
    for key in ("path", "file", "file_path", "files", "paths"):
        value = arguments.get(key)
        if isinstance(value, Sequence) and not isinstance(
            value, (str, bytes, bytearray)
        ):
            values.extend(value)
        elif value is not None:
            values.append(value)
    return [str(value) for value in values if isinstance(value, (str, Path))]


def _find_bound_upload(
    trace: Sequence[Mapping[str, Any]],
    expected_path: Path,
    started_at_ns: int,
) -> tuple[int | None, int | None]:
    for index, entry in enumerate(trace):
        if _entry_action(entry) not in _UPLOAD_ACTIONS or not _entry_succeeded(entry):
            continue
        timestamp = _entry_timestamp(entry)
        if timestamp is None or timestamp < started_at_ns:
            continue
        arguments = _entry_arguments(entry)
        if any(_same_path(path, expected_path) for path in _argument_paths(arguments)):
            return index, timestamp
    return None, None


def _is_compression_submit(entry: Mapping[str, Any]) -> bool:
    action = _entry_action(entry)
    if action not in _SUBMIT_ACTIONS or not _entry_succeeded(entry):
        return False
    if action == "compress_pdf":
        return True
    arguments = _entry_arguments(entry)
    target_text = " ".join(
        str(arguments.get(key) or "")
        for key in ("target", "target_name", "name", "label", "text", "value")
    ).lower()
    return "compress pdf" in target_text


def _has_compression_submit(trace: Sequence[Mapping[str, Any]]) -> bool:
    return any(_is_compression_submit(entry) for entry in trace)


def _find_compression_submit(
    trace: Sequence[Mapping[str, Any]],
    *,
    after_index: int | None,
    after_timestamp_ns: int | None,
) -> tuple[int | None, int | None]:
    if after_index is None or after_timestamp_ns is None:
        return None, None
    for index in range(after_index + 1, len(trace)):
        entry = trace[index]
        if not _is_compression_submit(entry):
            continue
        timestamp = _entry_timestamp(entry)
        if timestamp is None or timestamp < after_timestamp_ns:
            continue
        return index, timestamp
    return None, None


def _download_events(run_result: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    artifacts = run_result.get("artifacts")
    value: Any = None
    if isinstance(artifacts, Mapping):
        value = artifacts.get("browser_downloads")
    if value is None:
        value = run_result.get("browser_downloads")
    return _mapping_sequence(value)


def _select_browser_download(
    events: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    for event in events:
        if (
            event.get("browser_download") is not True
            or event.get("completed") is not True
        ):
            continue
        if isinstance(event.get("path"), (str, Path)):
            return event
    return None


def _verify_download_event(
    case: PreparedILovePDFCase,
    event: Mapping[str, Any],
    *,
    submit_index: int | None,
    submit_at_ns: int | None,
    failures: list[str],
) -> FileRecord | None:
    path = Path(str(event["path"])).expanduser().resolve()
    if not _is_relative_to(path, case.download_dir.resolve()):
        _fail(failures, "download_outside_attempt_directory")
        return None

    if any(_same_path(path, prior.path) for prior in case.downloads_before):
        _fail(failures, "download_existed_before_attempt")

    trigger_index = _integer(event.get("trigger_trace_index"))
    initiated_at = _integer(event.get("initiated_at_ns"))
    completed_at = _integer(event.get("completed_at_ns"))
    if (
        submit_index is None
        or submit_at_ns is None
        or trigger_index is None
        or trigger_index < submit_index
        or initiated_at is None
        or initiated_at < submit_at_ns
        or completed_at is None
        or completed_at < initiated_at
        or completed_at < case.started_at_ns
    ):
        _fail(failures, "download_not_bound_to_compression_submission")

    source_url = str(event.get("initiating_url") or event.get("source_url") or "")
    host = (urlsplit(source_url).hostname or "").lower()
    if not (host == "ilovepdf.com" or host.endswith(".ilovepdf.com")):
        _fail(failures, "download_not_attributed_to_ilovepdf")

    record = _safe_file_record(path)
    if record is None:
        _fail(failures, "download_file_missing")
        return None

    try:
        prefix = path.read_bytes()[:5]
    except OSError:
        _fail(failures, "download_file_unreadable")
        return record
    if record.size_bytes == 0:
        _fail(failures, "download_is_empty")
    if prefix != b"%PDF-":
        _fail(failures, "download_is_not_pdf")
    if record.size_bytes >= case.input.size_bytes:
        _fail(failures, "download_not_smaller_than_input")
    return record


def _is_relative_to(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
        return True
    except ValueError:
        return False


def _integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _fail(failures: list[str], code: str) -> None:
    if code not in failures:
        failures.append(code)


__all__ = [
    "CASE_ID",
    "TARGET_URL",
    "FileRecord",
    "ILovePDFCaseSpec",
    "PreparedILovePDFCase",
    "VerificationOutcome",
    "build_deterministic_pdf_bytes",
    "prepare_case",
    "verify_case",
]
