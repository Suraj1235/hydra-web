from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Callable

import pytest

from hydra_aci.runtime.file_transfer import FileTransferManager


class FakePage:
    def __init__(
        self, url: str = "https://user:pass@example.test/tool?token=secret"
    ) -> None:
        self.url = url
        self.listeners: dict[str, list[Callable[[FakeDownload], None]]] = {}

    def on(self, event: str, callback: Callable[[FakeDownload], None]) -> None:
        self.listeners.setdefault(event, []).append(callback)

    def remove_listener(
        self, event: str, callback: Callable[[FakeDownload], None]
    ) -> None:
        listeners = self.listeners.get(event, [])
        if callback in listeners:
            listeners.remove(callback)

    def emit_download(self, download: FakeDownload) -> None:
        for callback in tuple(self.listeners.get("download", ())):
            callback(download)


class FakeDownload:
    def __init__(
        self,
        suggested_filename: str,
        *,
        payload: bytes = b"downloaded",
        url: str = "https://files.example.test/result.pdf?signature=secret",
        failure: BaseException | None = None,
        gate: asyncio.Event | None = None,
    ) -> None:
        self.suggested_filename = suggested_filename
        self.url = url
        self.payload = payload
        self.failure = failure
        self.gate = gate
        self.saved_paths: list[Path] = []

    async def save_as(self, path: str) -> None:
        target = Path(path)
        self.saved_paths.append(target)
        if self.gate is not None:
            await self.gate.wait()
        if self.failure is not None:
            raise self.failure
        target.write_bytes(self.payload)


def _make_upload(tmp_path: Path, name: str = "input.pdf") -> Path:
    upload = tmp_path / name
    upload.write_bytes(b"%PDF-1.7\n%%EOF\n")
    return upload


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlinks unavailable on this host: {exc}")


def test_upload_allowlist_normalizes_an_explicit_regular_file(tmp_path: Path) -> None:
    upload = _make_upload(tmp_path)
    manager = FileTransferManager([upload], None)

    assert (
        manager.authorize_upload(upload.parent / "." / upload.name) == upload.resolve()
    )


@pytest.mark.parametrize("kind", ["missing", "directory"])
def test_upload_allowlist_rejects_missing_and_non_regular_paths(
    tmp_path: Path, kind: str
) -> None:
    candidate = tmp_path / kind
    if kind == "directory":
        candidate.mkdir()

    with pytest.raises(ValueError, match="valid regular file"):
        FileTransferManager([candidate], None)


def test_upload_allowlist_rejects_symlinks(tmp_path: Path) -> None:
    upload = _make_upload(tmp_path)
    alias = tmp_path / "upload-alias.pdf"
    _symlink_or_skip(alias, upload)

    with pytest.raises(ValueError, match="valid regular file"):
        FileTransferManager([alias], None)


def test_upload_allowlist_rejects_duplicate_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload = _make_upload(tmp_path)
    monkeypatch.chdir(tmp_path)

    with pytest.raises(ValueError, match="duplicate"):
        FileTransferManager([Path(upload.name), upload.resolve()], None)


def test_authorize_upload_rejects_unallowed_paths_without_disclosing_paths(
    tmp_path: Path,
) -> None:
    allowed = _make_upload(tmp_path, "allowed.pdf")
    unrelated = _make_upload(tmp_path, "private-customer-record.pdf")
    manager = FileTransferManager([allowed], None)

    with pytest.raises(ValueError) as captured:
        manager.authorize_upload(unrelated)

    message = str(captured.value)
    assert str(unrelated) not in message
    assert unrelated.name not in message
    assert str(allowed) not in message
    assert allowed.name not in message


def test_authorize_upload_revalidates_the_allowed_file(tmp_path: Path) -> None:
    allowed = _make_upload(tmp_path, "allowed.pdf")
    replacement = _make_upload(tmp_path, "replacement.pdf")
    manager = FileTransferManager([allowed], None)
    allowed.unlink()
    _symlink_or_skip(allowed, replacement)

    with pytest.raises(ValueError, match="no longer available"):
        manager.authorize_upload(allowed)


@pytest.mark.asyncio
async def test_install_is_idempotent_and_disabled_without_a_download_dir(
    tmp_path: Path,
) -> None:
    page = FakePage()
    disabled = FileTransferManager([], None)
    await disabled.install(page)
    await disabled.install(page)
    assert page.listeners.get("download", []) == []

    enabled = FileTransferManager([], tmp_path / "downloads")
    await enabled.install(page)
    await enabled.install(page)
    assert len(page.listeners["download"]) == 1
    await enabled.aclose()


@pytest.mark.asyncio
async def test_download_is_saved_and_bound_to_the_active_trace(tmp_path: Path) -> None:
    download_dir = tmp_path / "downloads"
    manager = FileTransferManager([], download_dir)
    page = FakePage()
    await manager.install(page)
    manager.set_active_trace(index=7, started_at_ns=123)

    download = FakeDownload("compressed.pdf", payload=b"%PDF-result")
    page.emit_download(download)
    manager.clear_active_trace()
    await manager.drain(timeout=1)

    records = manager.artifacts()["browser_downloads"]
    assert len(records) == 1
    record = records[0]
    assert record["browser_download"] is True
    assert record["completed"] is True
    assert Path(record["path"]).read_bytes() == b"%PDF-result"
    assert Path(record["path"]).parent == download_dir.resolve()
    assert record["suggested_filename"] == "compressed.pdf"
    assert record["source_url"] == "https://files.example.test/result.pdf"
    assert record["initiating_url"] == "https://example.test/tool"
    assert record["initiated_at_ns"] >= 123
    assert record["completed_at_ns"] >= record["initiated_at_ns"]
    assert record["trigger_trace_index"] == 7
    assert "secret" not in repr(record)
    assert "user:pass" not in repr(record)
    await manager.aclose()


@pytest.mark.asyncio
async def test_traversal_filename_is_sanitized_and_collision_is_non_destructive(
    tmp_path: Path,
) -> None:
    download_dir = tmp_path / "downloads"
    download_dir.mkdir()
    existing = download_dir / "report.pdf"
    existing.write_bytes(b"keep-me")
    manager = FileTransferManager([], download_dir)
    page = FakePage()
    await manager.install(page)

    page.emit_download(FakeDownload(r"..\..\report.pdf", payload=b"new-file"))
    await manager.drain(timeout=1)

    record = manager.artifacts()["browser_downloads"][0]
    saved = Path(record["path"])
    assert record["completed"] is True
    assert record["suggested_filename"] == "report.pdf"
    assert saved.parent == download_dir.resolve()
    assert saved.name == "report (1).pdf"
    assert saved.read_bytes() == b"new-file"
    assert existing.read_bytes() == b"keep-me"
    assert not (tmp_path / "report.pdf").exists()
    await manager.aclose()


@pytest.mark.asyncio
async def test_existing_symlink_is_never_overwritten(tmp_path: Path) -> None:
    download_dir = tmp_path / "downloads"
    download_dir.mkdir()
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"outside")
    collision = download_dir / "report.pdf"
    _symlink_or_skip(collision, outside)
    manager = FileTransferManager([], download_dir)
    page = FakePage()
    await manager.install(page)

    page.emit_download(FakeDownload("report.pdf", payload=b"inside"))
    await manager.drain(timeout=1)

    saved = Path(manager.artifacts()["browser_downloads"][0]["path"])
    assert saved.name == "report (1).pdf"
    assert saved.read_bytes() == b"inside"
    assert outside.read_bytes() == b"outside"
    assert collision.is_symlink()
    await manager.aclose()


@pytest.mark.asyncio
async def test_failed_save_is_recorded_without_raising_or_leaking_the_exception(
    tmp_path: Path,
) -> None:
    manager = FileTransferManager([], tmp_path / "downloads")
    page = FakePage()
    await manager.install(page)
    page.emit_download(
        FakeDownload(
            "failed.pdf",
            failure=RuntimeError("secret customer path C:/private/customer.pdf"),
        )
    )

    await manager.drain(timeout=1)

    record = manager.artifacts()["browser_downloads"][0]
    assert record["completed"] is False
    assert record["path"] is None
    assert record["error"] == "download_save_failed"
    assert "customer" not in repr(record)
    assert "private" not in repr(record)
    await manager.aclose()


@pytest.mark.asyncio
async def test_drain_cancels_a_timed_out_download_and_records_failure(
    tmp_path: Path,
) -> None:
    gate = asyncio.Event()
    manager = FileTransferManager([], tmp_path / "downloads")
    page = FakePage()
    await manager.install(page)
    page.emit_download(FakeDownload("slow.pdf", gate=gate))

    await manager.drain(timeout=0.01)

    record = manager.artifacts()["browser_downloads"][0]
    assert record["completed"] is False
    assert record["path"] is None
    assert record["error"] == "download_save_timeout"
    await manager.aclose()


@pytest.mark.asyncio
async def test_late_download_event_after_close_is_ignored(tmp_path: Path) -> None:
    manager = FileTransferManager([], tmp_path / "downloads")
    page = FakePage()
    await manager.install(page)
    callback = page.listeners["download"][0]

    await manager.aclose()
    callback(FakeDownload("late.pdf"))
    await asyncio.sleep(0)

    assert page.listeners["download"] == []
    assert manager.artifacts() == {"browser_downloads": []}
    assert not (tmp_path / "downloads" / "late.pdf").exists()


def test_download_directory_symlink_is_rejected(tmp_path: Path) -> None:
    real_directory = tmp_path / "real-downloads"
    real_directory.mkdir()
    alias = tmp_path / "downloads"
    _symlink_or_skip(alias, real_directory)

    with pytest.raises(ValueError, match="download directory"):
        FileTransferManager([], alias)


def test_duplicate_hard_link_aliases_are_rejected_when_supported(
    tmp_path: Path,
) -> None:
    upload = _make_upload(tmp_path)
    alias = tmp_path / "hard-link.pdf"
    try:
        os.link(upload, alias)
    except OSError as exc:
        pytest.skip(f"hard links unavailable on this host: {exc}")

    with pytest.raises(ValueError, match="duplicate"):
        FileTransferManager([upload, alias], None)
