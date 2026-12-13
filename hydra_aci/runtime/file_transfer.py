"""Session-scoped, allowlisted browser upload and download handling."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import re
import secrets
import shutil
import stat
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit


_INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(is_junction and is_junction())
    except OSError:
        return True


def _has_link_component(path: Path) -> bool:
    absolute = Path(os.path.abspath(os.fspath(path)))
    return any(_is_link(component) for component in (absolute, *absolute.parents))


def _path_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(os.fspath(path)))


def _safe_url(value: object) -> str | None:
    try:
        raw = str(value or "").strip()
    except Exception:
        return None
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme == "blob":
        nested = _safe_url(parsed.path)
        return f"blob:{nested}" if nested else "blob:"
    if scheme not in {"http", "https"}:
        return f"{scheme}:" if scheme else None
    try:
        host = parsed.hostname
        if not host:
            return None
        netloc = f"[{host}]" if ":" in host and not host.startswith("[") else host
        if parsed.port is not None:
            netloc = f"{netloc}:{parsed.port}"
    except ValueError:
        return None
    return urlunsplit((scheme, netloc, parsed.path or "/", "", ""))


def _sanitize_filename(value: object) -> str:
    try:
        raw = str(value or "")
    except Exception:
        raw = ""
    basename = re.split(r"[/\\]+", raw)[-1]
    cleaned = _INVALID_FILENAME.sub("_", basename).strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        cleaned = "download"
    stem = Path(cleaned).stem
    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    if len(cleaned) > 180:
        suffix = Path(cleaned).suffix[:32]
        stem_limit = max(1, 180 - len(suffix))
        cleaned = f"{Path(cleaned).stem[:stem_limit]}{suffix}"
    return cleaned


class FileTransferManager:
    """Own secure file movement for one browser-backed Hydra run."""

    _DOWNLOAD_TIMEOUT_SECONDS = 120.0
    _CLOSE_TIMEOUT_SECONDS = 5.0

    def __init__(
        self,
        attachments: Sequence[str | Path],
        download_dir: str | Path | None,
    ) -> None:
        if isinstance(attachments, (str, Path)):
            raise ValueError("Attachments must be an explicit sequence of file paths.")

        self._uploads: dict[str, tuple[Path, tuple[int, int]]] = {}
        for raw_path in attachments:
            normalized = self._normalize_upload(raw_path)
            key = _path_key(normalized)
            identity = self._file_identity(normalized)
            if key in self._uploads or any(
                existing_identity == identity
                for _, existing_identity in self._uploads.values()
            ):
                raise ValueError(
                    "The upload allowlist contains a duplicate file alias."
                )
            self._uploads[key] = (normalized, identity)

        self._download_dir = self._normalize_download_dir(download_dir)
        self._download_dir_identity = (
            self._file_identity(self._download_dir)
            if self._download_dir is not None
            else None
        )
        self._installed_pages: list[tuple[Any, Callable[[Any], None]]] = []
        self._tasks: set[asyncio.Task[None]] = set()
        self._task_records: dict[asyncio.Task[None], dict[str, Any]] = {}
        self._records: list[dict[str, Any]] = []
        self._active_trace: tuple[int, int] | None = None
        self._closed = False

    @staticmethod
    def _file_identity(path: Path) -> tuple[int, int]:
        details = path.stat(follow_symlinks=False)
        return details.st_dev, details.st_ino

    @classmethod
    def _normalize_upload(cls, raw_path: str | Path) -> Path:
        try:
            candidate = Path(raw_path).expanduser()
            if _has_link_component(candidate):
                raise ValueError
            normalized = candidate.resolve(strict=True)
            mode = normalized.stat(follow_symlinks=False).st_mode
            if not stat.S_ISREG(mode):
                raise ValueError
            return normalized
        except (OSError, RuntimeError, TypeError, ValueError):
            raise ValueError(
                "Every attachment must be a valid regular file, not a link."
            ) from None

    @staticmethod
    def _normalize_download_dir(raw_path: str | Path | None) -> Path | None:
        if raw_path is None:
            return None
        try:
            candidate = Path(raw_path).expanduser()
            if _has_link_component(candidate):
                raise ValueError
            candidate.mkdir(parents=True, exist_ok=True)
            if _has_link_component(candidate):
                raise ValueError
            normalized = candidate.resolve(strict=True)
            if not normalized.is_dir():
                raise ValueError
            return normalized
        except (OSError, RuntimeError, TypeError, ValueError):
            raise ValueError(
                "The download directory must be a valid non-link directory."
            ) from None

    def authorize_upload(self, path: str | Path) -> Path:
        """Return an allowlisted file without disclosing configured path names."""

        try:
            candidate = Path(path).expanduser()
            lexical = Path(os.path.abspath(os.fspath(candidate)))
            configured = self._uploads.get(_path_key(lexical))
        except (OSError, TypeError, ValueError):
            configured = None
            candidate = Path()
        if configured is None:
            raise ValueError(
                "Upload path is not in the configured attachment allowlist."
            )

        normalized, original_identity = configured
        try:
            if _has_link_component(candidate):
                raise ValueError
            current = candidate.resolve(strict=True)
            mode = current.stat(follow_symlinks=False).st_mode
            if (
                _path_key(current) != _path_key(normalized)
                or not stat.S_ISREG(mode)
                or self._file_identity(current) != original_identity
            ):
                raise ValueError
        except (OSError, RuntimeError, TypeError, ValueError):
            raise ValueError(
                "The authorized upload is no longer available as a regular file."
            ) from None
        return normalized

    async def install(self, page: Any) -> None:
        """Register one download callback per page when downloads are enabled."""

        if self._download_dir is None or self._closed:
            return
        if any(installed_page is page for installed_page, _ in self._installed_pages):
            return

        def on_download(download: Any) -> None:
            self._accept_download(page, download)

        page.on("download", on_download)
        self._installed_pages.append((page, on_download))

    def set_active_trace(self, index: int, started_at_ns: int) -> None:
        if (
            isinstance(index, bool)
            or not isinstance(index, int)
            or index < 0
            or isinstance(started_at_ns, bool)
            or not isinstance(started_at_ns, int)
            or started_at_ns < 0
        ):
            raise ValueError(
                "Trace index and start timestamp must be non-negative integers."
            )
        if not self._closed:
            self._active_trace = (index, started_at_ns)

    def clear_active_trace(self) -> None:
        self._active_trace = None

    @staticmethod
    def _read_attribute(value: Any, name: str) -> Any:
        try:
            return getattr(value, name, None)
        except Exception:
            return None

    def _accept_download(self, page: Any, download: Any) -> None:
        if self._closed or self._download_dir is None:
            return
        initiated_at_ns = time.time_ns()
        active_trace = self._active_trace
        trigger_trace_index = (
            active_trace[0]
            if active_trace is not None and initiated_at_ns >= active_trace[1]
            else None
        )
        filename = _sanitize_filename(
            self._read_attribute(download, "suggested_filename")
        )
        record: dict[str, Any] = {
            "browser_download": True,
            "completed": False,
            "path": None,
            "suggested_filename": filename,
            "source_url": _safe_url(self._read_attribute(download, "url")),
            "initiating_url": _safe_url(self._read_attribute(page, "url")),
            "initiated_at_ns": initiated_at_ns,
            "completed_at_ns": None,
            "trigger_trace_index": trigger_trace_index,
        }
        self._records.append(record)
        try:
            task = asyncio.get_running_loop().create_task(
                self._save_bounded(download, filename, record)
            )
        except RuntimeError:
            record["error"] = "download_listener_unavailable"
            record["completed_at_ns"] = time.time_ns()
            return
        self._tasks.add(task)
        self._task_records[task] = record
        task.add_done_callback(self._forget_task)

    def _forget_task(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        self._task_records.pop(task, None)
        with contextlib.suppress(asyncio.CancelledError, Exception):
            task.result()

    def _download_directory_is_stable(self) -> bool:
        if self._download_dir is None or self._download_dir_identity is None:
            return False
        try:
            return (
                not _has_link_component(self._download_dir)
                and self._download_dir.is_dir()
                and self._file_identity(self._download_dir)
                == self._download_dir_identity
            )
        except OSError:
            return False

    def _temporary_path(self) -> Path:
        if self._download_dir is None:
            raise RuntimeError("downloads are disabled")
        for _ in range(128):
            candidate = self._download_dir / (
                f".hydra-download-{secrets.token_hex(16)}.part"
            )
            if not candidate.exists() and not candidate.is_symlink():
                return candidate
        raise RuntimeError("unable to reserve a temporary download name")

    @staticmethod
    def _collision_name(filename: str, collision: int) -> str:
        if collision == 0:
            return filename
        suffix = Path(filename).suffix
        stem = Path(filename).stem or "download"
        return f"{stem} ({collision}){suffix}"

    def _publish_without_overwrite(self, temporary: Path, filename: str) -> Path:
        if self._download_dir is None or not self._download_directory_is_stable():
            raise RuntimeError("download directory changed")
        for collision in range(10_000):
            destination = self._download_dir / self._collision_name(filename, collision)
            if destination.parent != self._download_dir:
                raise RuntimeError("unsafe download destination")
            try:
                os.link(temporary, destination)
            except FileExistsError:
                continue
            except OSError as exc:
                if exc.errno not in {
                    errno.EACCES,
                    errno.EPERM,
                    errno.ENOTSUP,
                    errno.EXDEV,
                }:
                    raise
                try:
                    with (
                        destination.open("xb") as output,
                        temporary.open("rb") as source,
                    ):
                        shutil.copyfileobj(source, output)
                except FileExistsError:
                    continue
                except BaseException:
                    with contextlib.suppress(OSError):
                        destination.unlink()
                    raise
            return destination.resolve(strict=True)
        raise RuntimeError("too many colliding download names")

    async def _save_download(
        self, download: Any, filename: str, record: dict[str, Any]
    ) -> None:
        if not self._download_directory_is_stable():
            raise RuntimeError("download directory changed")
        temporary = self._temporary_path()
        try:
            await download.save_as(str(temporary))
            if (
                not self._download_directory_is_stable()
                or _is_link(temporary)
                or not temporary.exists()
                or not stat.S_ISREG(temporary.stat(follow_symlinks=False).st_mode)
            ):
                raise RuntimeError("unsafe temporary download")
            destination = self._publish_without_overwrite(temporary, filename)
            record["path"] = str(destination)
            record["completed"] = True
            record.pop("error", None)
            record["completed_at_ns"] = time.time_ns()
        finally:
            with contextlib.suppress(OSError):
                if temporary.exists() or temporary.is_symlink():
                    temporary.unlink()

    async def _save_bounded(
        self, download: Any, filename: str, record: dict[str, Any]
    ) -> None:
        try:
            await asyncio.wait_for(
                self._save_download(download, filename, record),
                timeout=self._DOWNLOAD_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            record["error"] = "download_save_timeout"
            record["completed_at_ns"] = time.time_ns()
        except asyncio.CancelledError:
            record.setdefault("error", "download_save_cancelled")
            record["completed_at_ns"] = time.time_ns()
            raise
        except Exception:
            record["error"] = "download_save_failed"
            record["completed_at_ns"] = time.time_ns()

    async def drain(self, timeout: float) -> None:
        """Wait for current downloads, cancelling overdue work without raising."""

        try:
            bounded_timeout = max(0.0, float(timeout))
        except (TypeError, ValueError):
            bounded_timeout = 0.0
        pending_snapshot = set(self._tasks)
        if not pending_snapshot:
            return
        try:
            done, pending = await asyncio.wait(
                pending_snapshot, timeout=bounded_timeout
            )
            if pending:
                completed_at_ns = time.time_ns()
                for task in pending:
                    record = self._task_records.get(task)
                    if record is not None and not record["completed"]:
                        record["error"] = "download_save_timeout"
                        record["completed_at_ns"] = completed_at_ns
                    task.cancel()
            await asyncio.gather(*done, *pending, return_exceptions=True)
        except Exception:
            completed_at_ns = time.time_ns()
            for task in pending_snapshot:
                record = self._task_records.get(task)
                if record is not None and not record["completed"]:
                    record["error"] = "download_save_failed"
                    record["completed_at_ns"] = completed_at_ns
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending_snapshot, return_exceptions=True)

    def artifacts(self) -> dict[str, list[dict[str, Any]]]:
        return {"browser_downloads": [dict(record) for record in self._records]}

    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            self._active_trace = None
            installed, self._installed_pages = self._installed_pages, []
            for page, callback in installed:
                try:
                    remover = getattr(page, "remove_listener", None) or getattr(
                        page, "off", None
                    )
                    if remover is not None:
                        remover("download", callback)
                except Exception:
                    pass
        await self.drain(self._CLOSE_TIMEOUT_SECONDS)


__all__ = ["FileTransferManager"]
