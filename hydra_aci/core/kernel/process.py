"""Identify and end browser processes an earlier run of Hydra left behind (§13.8.5).

Why a start token: PIDs are reused. A recorded process is killed only while its
start time still matches what was recorded at launch; if that cannot be read,
nothing is killed.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
from pathlib import Path

from ..ports import Clock

logger = logging.getLogger("hydra_aci.core.kernel")

if sys.platform == "win32":  # pragma: no cover - exercised on Windows
    import ctypes
    from ctypes import wintypes

    def process_token(pid: int) -> str | None:
        """When ``pid`` started, or None if it is not running (or unreadable)."""

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
                return None
            times = [wintypes.FILETIME() for _ in range(4)]
            if not kernel32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
                return None
            return str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
        finally:
            kernel32.CloseHandle(handle)

else:

    def process_token(pid: int) -> str | None:
        """When ``pid`` started, or None if it is not running (or unreadable)."""

        if pid <= 0:
            return None
        if sys.platform.startswith("linux"):
            try:
                stat = Path(f"/proc/{pid}/stat").read_text()
                boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            except OSError:
                return None
            fields = stat.rsplit(")", 1)[-1].split()
            return None if fields[0] in ("Z", "X") else f"{boot}:{fields[19]}"
        try:
            done = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)], capture_output=True, text=True,
                                  timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        state, _, started = done.stdout.strip().partition(" ")
        return None if not started or state.startswith("Z") else started.strip()


async def terminate(pid: int, token: str | None, clock: Clock, *, grace_s: float = 2.0) -> bool:
    """Stop the recorded process (TERM, then KILL); False if it was not ours to stop."""

    if token is None or pid == os.getpid() or process_token(pid) != token:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    waited = 0.0
    while waited < grace_s and process_token(pid) == token:
        await clock.sleep(0.1)
        waited += 0.1
    if process_token(pid) == token:
        try:
            os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        except OSError:
            logger.warning("could not kill orphaned browser process %d", pid)
    return True
