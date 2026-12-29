"""Advisory file locks that the operating system drops when their process dies.

Why two uses:

* SQLite's WAL-reset bug (https://sqlite.org/wal.html, section 11) can corrupt a
  database when two connections write or checkpoint at the same instant. It is
  fixed only in 3.51.3 and the 3.44.6 and 3.50.7 backports, and Python links
  whatever SQLite the host has. Holding one lock around every write, checkpoint
  and close removes the precondition on every version.
* Each open store holds its own instance lock for its lifetime, so another
  process can tell whether it is still alive without trusting PIDs or clocks.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from types import TracebackType

if sys.platform == "win32":  # pragma: no cover - exercised on Windows CI
    import msvcrt

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class FileLock:
    """One exclusive lock on one file, per open descriptor (threads and processes)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def acquire(self, timeout_s: float = 30.0) -> bool:
        """True once held; False when ``timeout_s`` passed first (0: try once)."""

        if self._fd is None:
            self._fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + timeout_s
        delay = 0.0005
        while not _try_lock(self._fd):
            if time.monotonic() >= deadline:
                return False
            time.sleep(delay)
            delay = min(delay * 2, 0.02)
        return True

    def release(self) -> None:
        if self._fd is not None:
            _unlock(self._fd)

    def close(self) -> None:
        if self._fd is not None:
            try:
                _unlock(self._fd)  # Windows frees a closed handle's locks only eventually
            except OSError:
                pass  # it was not locked
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> FileLock:
        if not self.acquire():
            raise TimeoutError(f"lock {self.path.name} stayed busy")
        return self

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None,
                 trace: TracebackType | None) -> None:
        self.release()
