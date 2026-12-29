"""One SQLite file, one connection on one thread, writes serialised across processes.

Why this shape: ``sqlite3`` blocks, so every statement runs on one worker thread
and the event loop only awaits it. A write holds a cross-process file lock and a
``BEGIN IMMEDIATE`` transaction, with ``synchronous=FULL`` so that a committed
effect-ledger row survives a power cut before its request is sent. A cancelled
awaiter never leaves a transaction open: the job either runs to commit or does
not start.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import TypeVar

from . import migrations
from .errors import StoreBusy, StoreClosed, StoreError
from .filelock import FileLock

logger = logging.getLogger("hydra_aci.core.store")

T = TypeVar("T")


def _log_failure(done: Future[object]) -> None:
    error = done.exception()
    if error is not None:
        logger.error("a queued store write failed", exc_info=error)


class Database:
    """The connection every store and kernel table goes through."""

    def __init__(self, path: Path | str, *, busy_timeout_s: float = 30.0,
                 on_open: Callable[[sqlite3.Connection], None] | None = None) -> None:
        self.path = Path(path)
        self.busy_timeout_s = busy_timeout_s
        self.instance_id = uuid.uuid4().hex
        self._instances = self.path.with_name(self.path.name + ".instances")
        self._write_lock = FileLock(self.path.with_name(self.path.name + ".lock"))
        self._instance_lock = FileLock(self._instances / f"{self.instance_id}.lock")
        self._conn: sqlite3.Connection | None = None
        self._closed = False
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hydra-store")
        try:
            self._executor.submit(self._open, on_open).result()
        except BaseException:
            self._executor.submit(self._shutdown).result()
            self._executor.shutdown()
            raise

    # -- the worker thread --------------------------------------------------

    def _open(self, on_open: Callable[[sqlite3.Connection], None] | None) -> None:
        with self._write_lock:
            self._instances.mkdir(mode=0o700, exist_ok=True)
            if not self._instance_lock.acquire(0):
                raise StoreError("this instance's lock is already held")
            if not self.path.exists():  # personal data: owner only (WAL and SHM inherit it)
                os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
            conn = sqlite3.connect(self.path, timeout=self.busy_timeout_s, isolation_level=None)
            self._conn = conn
            conn.row_factory = sqlite3.Row
            migrations.check_ownership(conn)
            mode = str(conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower()
            if mode != "wal":
                raise StoreError(f"WAL mode is unavailable here (got {mode!r}); a network filesystem is not supported")
            for pragma in ("synchronous = FULL", "fullfsync = ON", "checkpoint_fullfsync = ON",
                           "recursive_triggers = ON", "trusted_schema = OFF",
                           "secure_delete = ON"):  # deleted rows are overwritten, not left in free pages
                conn.execute(f"PRAGMA {pragma}")

            def prepare(connection: sqlite3.Connection) -> None:
                migrations.migrate_layout(connection)
                if on_open is not None:
                    on_open(connection)

            self._transaction(prepare)

    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            raise StoreClosed("the store is closed")
        return self._conn

    def _transaction(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        conn = self._connection()
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = fn(conn)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return result

    def _write_job(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        if not self._write_lock.acquire(self.busy_timeout_s):
            raise StoreBusy(f"another process held the store for {self.busy_timeout_s}s")
        try:
            return self._transaction(fn)
        finally:
            self._write_lock.release()

    def _read_job(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        conn = self._connection()
        conn.execute("BEGIN")  # one snapshot for every statement of the read
        try:
            return fn(conn)
        finally:
            conn.execute("ROLLBACK")

    def _shutdown(self) -> None:
        if self._conn is not None:
            # Closing the last connection checkpoints, so it takes the write lock too.
            held = self._write_lock.acquire(self.busy_timeout_s)
            try:
                self._conn.close()
            finally:
                if held:
                    self._write_lock.release()
            self._conn = None
        self._write_lock.close()
        self._instance_lock.close()
        try:
            (self._instances / f"{self.instance_id}.lock").unlink()
        except OSError:
            pass

    # -- callers ------------------------------------------------------------

    def _check_open(self) -> None:
        if self._closed:
            raise StoreClosed("the store is closed")

    async def write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run ``fn`` in one locked write transaction; it commits unless ``fn`` raises."""

        self._check_open()
        return await asyncio.get_running_loop().run_in_executor(self._executor, self._write_job, fn)

    async def read(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        self._check_open()
        return await asyncio.get_running_loop().run_in_executor(self._executor, self._read_job, fn)

    def write_later(self, fn: Callable[[sqlite3.Connection], object]) -> None:
        """Queue a write without waiting for it; it keeps its place before later reads and writes.

        For bookkeeping that must not stall the event loop. A failure is logged.
        """

        if self._closed:
            logger.debug("store closed; a queued write was dropped")
            return
        self._executor.submit(self._write_job, fn).add_done_callback(_log_failure)

    def write_sync(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """For the few synchronous port methods; blocks the caller until committed."""

        self._check_open()
        return self._executor.submit(self._write_job, fn).result()

    def read_sync(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        self._check_open()
        return self._executor.submit(self._read_job, fn).result()

    def alive(self, instance_id: str) -> bool:
        """Whether the process that opened ``instance_id`` still holds it (call inside a write)."""

        if instance_id == self.instance_id:
            return True
        if not re.fullmatch(r"[0-9a-f]{32}", instance_id):
            return False
        path = self._instances / f"{instance_id}.lock"
        if not path.exists():
            return False
        probe = FileLock(path)
        try:
            if not probe.acquire(0):
                return True
            probe.release()
        finally:
            probe.close()
        try:
            path.unlink()
        except OSError:
            logger.debug("could not remove a dead instance lock")
        return False

    async def flush_deleted(self) -> None:
        """Move the WAL into the database and empty it, so deleted data does not linger there.

        Best effort: a reader in another process may keep part of the WAL until it finishes.
        """

        def job() -> None:
            if not self._write_lock.acquire(self.busy_timeout_s):
                raise StoreBusy(f"another process held the store for {self.busy_timeout_s}s")
            try:
                self._connection().execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            finally:
                self._write_lock.release()

        self._check_open()
        await asyncio.get_running_loop().run_in_executor(self._executor, job)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await asyncio.get_running_loop().run_in_executor(self._executor, self._shutdown)
        self._executor.shutdown()
