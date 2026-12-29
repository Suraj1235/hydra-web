"""The command line's person surface: a program at the terminal cannot approve; the person can (p241, p243).

The CLI runs as a real process on a real pseudo-terminal, with the pty as its
controlling terminal, so anything it writes to the screen or to ``/dev/tty`` is
what a program driving it reads. The person's browser is a stand-in ``xdg-open``
that only the test reads.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import select
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from benchmarks.testbed.people import secrets_for
from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import World, WorldConfig
from hydra_aci.cli import main
from hydra_aci.core.surfaces import signin_window

pty = pytest.importorskip("pty")
fcntl = pytest.importorskip("fcntl")
termios = pytest.importorskip("termios")

ROOT = Path(__file__).parents[2]
PLANS = ROOT / "benchmarks" / "adapters" / "plans"
BOOK = json.loads((PLANS / "writes.json").read_text(encoding="utf-8"))["pub-graphql-book"]
LOANS = json.loads((PLANS / "signin.json").read_text(encoding="utf-8"))["extract-library-loans"]
DUNE = 'r1 = call getBook(book_id="dune")\ndone answer="{r1.available} copies available"'
PROMPT = "Nothing typed here can approve"
NO_BROWSER = "This terminal cannot approve"


@pytest.fixture(scope="module")
def server() -> Iterator[WorldServer]:
    with WorldServer() as running:
        yield running


def booking(server: WorldServer) -> tuple[World, str, str]:
    world, url = server.load(WorldConfig(seed=1)), server.bases["events"]
    goal = (f"Use TicketHall ({url}, GraphQL at {url}graphql) to buy 3 tickets for the cheapest jazz evening in "
            "Zurich in February 2027 that has enough seats, for Nora Keller, nora.keller@example.test. "
            "Give me the booking reference.")
    return world, url, goal


class Terminal:
    """A program driving the CLI through a pty: it reads the screen and types."""

    def __init__(self, args: list[str], env: dict[str, str]) -> None:
        self.master, slave = pty.openpty()

        def controlling() -> None:
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)  # /dev/tty is this pty too

        self.process = subprocess.Popen([sys.executable, "-m", "hydra_aci", *args], stdin=slave, stdout=slave,
                                        stderr=slave, env=env, cwd=str(ROOT), preexec_fn=controlling)
        os.close(slave)
        self.screen = ""

    def read(self, until: str | None = None, timeout: float = 90.0) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end and not (until and until in self.screen):
            if select.select([self.master], [], [], 0.2)[0]:
                try:
                    data = os.read(self.master, 4096)
                except OSError:  # the process ended
                    return
                self.screen += data.decode(errors="replace")

    def type(self, *lines: str) -> None:
        for line in lines:
            os.write(self.master, line.encode() + b"\n")

    def finish(self) -> int:
        self.read(timeout=120)
        code = self.process.wait(30)
        os.close(self.master)
        return code


def environment(tmp_path: Path, *, browser: bool, screen: bool = True) -> tuple[dict[str, str], Path]:
    """``(environment, the file the person's browser is told to open)``."""

    bin_dir, opened = tmp_path / "bin", tmp_path / "opened"
    bin_dir.mkdir(exist_ok=True)
    for name in ("xdg-open", "open"):  # what Hydra opens a link with on Linux and on macOS
        (bin_dir / name).write_text(f'#!/bin/sh\necho "$1" >> "{opened}"\n', encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("HYDRA_") and k not in ("DISPLAY",
                                                                                         "WAYLAND_DISPLAY")}
    env.update(PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}", PYTHONPATH=str(ROOT),
               XDG_DATA_HOME=str(tmp_path / "data"), HYDRA_APPROVAL_BROWSER="1" if browser else "0")
    if screen:
        env["DISPLAY"] = ":99"
    return env, opened


def run_args(tmp_path: Path, goal: str, url: str, plan: str) -> list[str]:
    path = tmp_path / "plan.txt"
    path.write_text(plan, encoding="utf-8")
    return ["run", goal, url, "--core", "--scripted-plan", str(path), "--store", str(tmp_path / "s.db")]


def test_a_program_at_the_terminal_cannot_approve_and_the_person_can(server: WorldServer, tmp_path: Path) -> None:
    world, url, goal = booking(server)
    env, opened = environment(tmp_path, browser=True)
    program = Terminal(run_args(tmp_path, goal, url, BOOK), env)

    program.read(until=PROMPT)
    program.type("yes", "y", "approve", "YES")
    program.read(until="Only the page in your browser can approve")
    program.read(timeout=3)
    assert world.commits == [] and program.process.poll() is None  # still waiting for the person
    link = opened.read_text(encoding="utf-8").strip()
    with httpx.Client(trust_env=False) as browser:  # the person, in their browser
        assert browser.post(link, data={"decision": "approve"}).status_code == 200
    code = program.finish()

    assert code == 0, program.screen
    assert [c.action for c in world.commits] == ["events.book"]
    assert link not in program.screen and "/approve/" not in program.screen
    assert link.rsplit("/", 1)[1] not in program.screen


def test_without_a_browser_a_terminal_never_approves_and_resume_neither(server: WorldServer, tmp_path: Path) -> None:
    world, url, goal = booking(server)
    env, opened = environment(tmp_path, browser=False)
    program = Terminal(run_args(tmp_path, goal, url, BOOK), env)
    program.read(until=NO_BROWSER)
    program.type("yes", "y")
    first = program.finish()

    paused = re.search(r"hydra resume (pause_\w+)", program.screen)
    assert first == 13 and paused, program.screen
    program = Terminal(["resume", paused.group(1), "--store", str(tmp_path / "s.db"), "--scripted-plan",
                        str(tmp_path / "plan.txt")], env)
    program.read(until=NO_BROWSER)
    program.type("yes")
    second = program.finish()

    assert second == 13 and world.commits == [] and not opened.exists()
    assert "/approve/" not in program.screen


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="a macOS runner has a screen and cannot drop it, so Hydra opens a window there")
def test_a_sign_in_on_a_computer_without_a_screen_stops_with_the_way_to_do_it(server: WorldServer,
                                                                              tmp_path: Path) -> None:
    server.load(WorldConfig(seed=3))
    url = server.bases["library"]
    env, _ = environment(tmp_path, browser=True, screen=False)
    program = Terminal(run_args(tmp_path, f"Sign in to the library ({url}) and list my loans.", url, LOANS), env)
    code = program.finish()

    assert code == 14, program.screen
    assert "No window can be opened here" in program.screen and "hydra resume pause_" in program.screen
    assert "Password" not in program.screen  # a terminal never asks for one


def test_no_input_exits_needs_auth_and_names_the_site(server: WorldServer, tmp_path: Path,
                                                      capsys: pytest.CaptureFixture[str]) -> None:
    server.load(WorldConfig(seed=3))
    url = server.bases["library"]
    goal = f"Sign in to the library ({url}) and list my loans."

    code = main([*run_args(tmp_path, goal, url, LOANS), "--no-input"])

    printed = capsys.readouterr().out
    assert code == 14 and f"Sign in to {url.split('//')[1].rstrip('/')}" in printed, printed
    assert "hydra resume pause_" in printed


def test_the_person_signs_in_once_in_a_window_and_the_session_is_kept(
        server: WorldServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    world, url = server.load(WorldConfig(seed=3)), server.bases["library"]
    secrets = secrets_for(["library"])
    turns: list[str] = []

    async def types(page: Any) -> None:
        turns.append(page.url)
        await page.fill("input[name=username]", secrets["library_username"])
        await page.fill("input[name=password]", secrets["library_password"])
        await page.click("button[type=submit]")
        await asyncio.sleep(60)

    class Person(signin_window.SignInWindow):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs, headless=True, person=types)

    monkeypatch.setattr(signin_window, "SignInWindow", Person)
    monkeypatch.setenv("HYDRA_VAULT_KEY", "a2tra2tra2tra2tra2tra2tra2tra2tra2tra2tra2s=")  # a test key, on disk
    monkeypatch.delenv("HYDRA_APPROVAL_BROWSER", raising=False)
    goal = f"Sign in to the library ({url}) and list my loans."
    keyboard, terminal = pty.openpty()
    codes, screens = [], []
    for attempt in range(2):
        with open(terminal, "r", closefd=False) as stdin, open(tmp_path / f"screen{attempt}", "w+") as screen:
            screen.isatty = lambda: True  # type: ignore[method-assign]
            monkeypatch.setattr(sys, "stdin", stdin)
            monkeypatch.setattr(sys, "stderr", screen)
            codes.append(main(run_args(tmp_path, goal, url, LOANS)))
            screen.seek(0)
            screens.append(screen.read())
    monkeypatch.undo()
    os.close(keyboard)
    os.close(terminal)

    printed = capsys.readouterr().out
    assert codes == [0, 0], screens
    assert len(turns) == 1 and "/login" in turns[0]  # the second run used the kept session
    assert "Hydra is opening" in screens[0] and "Hydra is opening" not in screens[1]
    loans = [loan["id"] for loan in world.state["library"]["loans"]]
    assert loans and all(loan in printed for loan in loans)
    kept = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and p.name != "plan.txt")
    assert secrets["library_password"].encode() not in kept
    assert secrets["library_password"] not in printed + "".join(screens)


def test_times_are_shown_in_the_persons_zone_and_named(server: WorldServer, tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch,
                                                       capsys: pytest.CaptureFixture[str]) -> None:
    """PLT-126: the read time and "fresh until" in one stated zone, not one local and one UTC."""

    server.load(WorldConfig(seed=3))
    url = server.bases["library"]
    monkeypatch.setenv("TZ", "Asia/Kolkata")  # five and a half hours from UTC, named IST
    time.tzset()
    try:
        code = main(run_args(tmp_path, f"How many copies of Dune are available at {url}?", url, DUNE))
    finally:
        monkeypatch.undo()
        time.tzset()

    printed = capsys.readouterr().out
    shown = re.search(r"read (\d\d:\d\d:\d\d) IST, fresh until (?:(\d{4}-\d\d-\d\d) )?(\d\d:\d\d:\d\d) IST", printed)
    assert code == 0 and shown, printed
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    read = datetime.combine(now.date(), datetime.strptime(shown.group(1), "%H:%M:%S").time(), now.tzinfo)
    day = datetime.strptime(shown.group(2), "%Y-%m-%d").date() if shown.group(2) else read.date()
    until = datetime.combine(day, datetime.strptime(shown.group(3), "%H:%M:%S").time(), now.tzinfo)
    assert abs(now - read) < timedelta(minutes=5) and timedelta() <= until - read <= timedelta(days=1)
