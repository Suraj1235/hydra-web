"""A browser the harness owns and systems attach to over CDP.

Because the harness owns it, an interrupted system loses its process while the
browser profile, tabs and sessions survive (doc C.17's interruption rule). Every
system gets the same headless binary and window size.
"""

from __future__ import annotations

import asyncio
import os
import signal
from pathlib import Path

import httpx


def chromium_executable() -> str | None:
    """The headless shell (it honours narrow window sizes), else full Chromium."""
    if override := os.environ.get("TESTBED_CHROME"):
        return override
    root = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or Path.home() / ".cache" / "ms-playwright")
    patterns = (
        "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
        "chromium_headless_shell-*/chrome-headless-shell-mac*/chrome-headless-shell",
        "chromium_headless_shell-*/chrome-headless-shell-win64/chrome-headless-shell.exe",
        "chromium-*/chrome-linux*/chrome",
    )
    for pattern in patterns:
        found = sorted(root.glob(pattern))
        if found:
            return str(found[-1])
    return None


class BrowserSession:
    def __init__(self, profile_dir: Path, viewport: tuple[int, int] = (1280, 800), executable: str | None = None) -> None:
        self.profile_dir = profile_dir
        self.viewport = viewport
        self.executable = executable or chromium_executable()
        self.process: asyncio.subprocess.Process | None = None
        self.cdp_url: str | None = None

    async def start(self, timeout_s: float = 30.0) -> str:
        if self.executable is None:
            raise RuntimeError("no Chromium found; set TESTBED_CHROME or run `playwright install chromium`")
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        port_file = self.profile_dir / "DevToolsActivePort"
        port_file.unlink(missing_ok=True)
        args = [
            "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={self.profile_dir}",
            f"--window-size={self.viewport[0]},{self.viewport[1]}", "--no-first-run", "--no-default-browser-check",
            "--disable-crash-reporter", "--disable-crashpad-for-testing", "--disable-dev-shm-usage",
        ]
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            args.append("--no-sandbox")
        self.process = await asyncio.create_subprocess_exec(
            self.executable, *args, "about:blank",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
        )
        deadline = asyncio.get_running_loop().time() + timeout_s
        while asyncio.get_running_loop().time() < deadline:
            if self.process.returncode is not None:
                raise RuntimeError(f"Chromium exited with {self.process.returncode}")
            if port_file.exists() and (lines := port_file.read_text().split()):
                self.cdp_url = f"http://127.0.0.1:{int(lines[0])}"
                return self.cdp_url
            await asyncio.sleep(0.05)
        await self.stop()
        raise RuntimeError("Chromium did not open its DevTools port")

    async def current_url(self) -> str | None:
        """The front tab's URL, for the person to see which site is asking."""
        if self.cdp_url is None:
            return None
        try:
            async with httpx.AsyncClient(timeout=2) as client:
                targets = (await client.get(f"{self.cdp_url}/json/list")).json()
        except (httpx.HTTPError, ValueError):
            return None
        return next((t["url"] for t in targets if t.get("type") == "page"), None)

    async def stop(self) -> None:
        if self.process is None or self.process.returncode is not None:
            return
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
        except (ProcessLookupError, AttributeError):
            self.process.terminate()
        try:
            await asyncio.wait_for(self.process.wait(), 5)
        except asyncio.TimeoutError:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except (ProcessLookupError, AttributeError):
                self.process.kill()
            await self.process.wait()
