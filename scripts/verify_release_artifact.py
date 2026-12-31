"""Verify Hydra release artifacts from an isolated, non-editable install.

The script is intentionally cross-platform and uses no shell-specific command
syntax. CI and release workflows run the same checks that maintainers can run
locally on Windows, macOS, or Linux. Nothing here calls a model: the MCP server
is started with a model address that is never used, and the browser run reads a
page served on this machine with ``hydra collect``, which needs no model.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
import time
import venv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


PUBLIC_SCRIPTS = {
    "hydra",
    "hydra-connect",
    "hydra-mcp",
    "hydra-setup",
}
MCP_PROTOCOL_VERSION = "2025-06-18"
CORE_TOOLS = {"hydra_run", "hydra_collect", "hydra_commands", "hydra_explore", "hydra_resume",
              "hydra_watch_add", "hydra_watch_list", "hydra_watch_remove"}
COMPAT_TOOL_COUNT = 29

# The rows are written by script, so reading them needs the browser.
PAGE = (b'<!doctype html><html lang="en"><head><title>Cellar</title></head><body><h1>Wine list</h1>'
        b'<table id="t"></table><script>document.getElementById("t").innerHTML='
        b'"<tr><th>Wine</th><th>Price</th></tr><tr><td>Merlot</td><td>CHF 18</td></tr>'
        b'<tr><td>Chasselas</td><td>CHF 21</td></tr>";</script></body></html>')


def _run(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        rendered = " ".join(command)
        raise RuntimeError(
            f"command failed ({result.returncode}): {rendered}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result


def _venv_python(environment: Path) -> Path:
    if os.name == "nt":
        return environment / "Scripts" / "python.exe"
    return environment / "bin" / "python"


def _venv_script(environment: Path, name: str) -> Path:
    scripts = environment / ("Scripts" if os.name == "nt" else "bin")
    suffix = ".exe" if os.name == "nt" else ""
    return scripts / f"{name}{suffix}"


def _artifact_requirement(artifact: Path, *, with_browser: bool) -> str:
    extras = "[browser]" if with_browser else ""
    return f"hydra-aci{extras} @ {artifact.resolve().as_uri()}"


def _isolated_environment(base: Path) -> dict[str, str]:
    home = base / "home"
    data = base / "data"
    cwd = base / "cwd"
    for path in (home, data, cwd):
        path.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.update(
        {
            "XDG_DATA_HOME": str(data),
            "HYDRA_CORE_STORE": str(data / "store.db"),
            "HYDRA_ARCHIVE_DB": str(data / "archive.db"),
            "HYDRA_APPROVAL_BROWSER": "0",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
        }
    )
    return env


def _metadata(python: Path, *, cwd: Path, env: dict[str, str]) -> dict[str, object]:
    program = """
import importlib.metadata as metadata
import json
import pathlib
import hydra_aci

distribution = metadata.distribution("hydra-aci")
scripts = sorted(
    entry.name for entry in distribution.entry_points
    if entry.group == "console_scripts"
)
print(json.dumps({
    "distribution": distribution.metadata["Name"],
    "metadata_version": distribution.version,
    "package_version": hydra_aci.__version__,
    "package_file": str(pathlib.Path(hydra_aci.__file__).resolve()),
    "scripts": scripts,
    "api": hydra_aci.Hydra.__module__,
}))
"""
    result = _run([str(python), "-I", "-c", program], cwd=cwd, env=env)
    return json.loads(result.stdout)


class _McpSession:
    """One interactive stdio JSON-RPC session against an installed hydra-mcp."""

    def __init__(self, command: list[str], *, cwd: Path, env: dict[str, str], log: Path) -> None:
        self._log = log
        with log.open("w", encoding="utf-8") as errors:
            self._proc = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errors,
                text=True,
                encoding="utf-8",
                bufsize=1,
                cwd=str(cwd),
                env=env,
            )
        self._id = 0
        # A reader THREAD, not a bare readline() in the deadline loop: readline()
        # blocks indefinitely on a silent server, so the deadline would never be
        # re-checked and a hung server would hang the release check itself.
        self._lines: queue.Queue = queue.Queue()
        stdout = self._proc.stdout

        def _pump() -> None:
            try:
                if stdout is not None:
                    for line in stdout:
                        self._lines.put(line)
            except Exception:
                pass
            self._lines.put(None)  # EOF sentinel

        threading.Thread(target=_pump, daemon=True).start()

    def _send(self, message: dict) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write(json.dumps(message) + "\n")
        self._proc.stdin.flush()

    def call(self, method: str, params: dict | None = None, *, timeout: float = 90.0) -> dict:
        self._id += 1
        self._send({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}})
        deadline = time.monotonic() + timeout
        while True:
            try:
                line = self._lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise TimeoutError(f"{method} timed out after {timeout}s") from None
            if line is None:
                raise RuntimeError(f"hydra-mcp closed stdout during {method}:\n{self._log.read_text('utf-8')}")
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if message.get("id") == self._id:
                return message

    def notify(self, method: str) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": {}})

    def close(self) -> None:
        if self._proc.stdin:
            try:
                self._proc.stdin.close()
            except Exception:
                pass
        try:
            self._proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait(timeout=10)


def _list_tools(executable: Path, flags: list[str], *, cwd: Path, env: dict[str, str]) -> set[str]:
    """The tools ``hydra-mcp`` lists (tools/list) to a client; no model call is made."""

    env = {**env, "HYDRA_LLM_BASE_URL": "http://127.0.0.1:9/v1"}
    session = _McpSession([str(executable), "--site", "https://example.com/", *flags], cwd=cwd, env=env,
                          log=cwd / "hydra-mcp.log")
    try:
        initialized = session.call(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "hydra-release-verifier", "version": "1"},
            },
        )
        assert initialized["result"]["serverInfo"]["name"] == "hydra"
        session.notify("notifications/initialized")
        return {tool["name"] for tool in session.call("tools/list")["result"]["tools"]}
    finally:
        session.close()


def _browser_run(python: Path, hydra: Path, *, cwd: Path, env: dict[str, str]) -> None:
    """``hydra install-browser``, then collect a script-written table from a page on this machine."""

    _run([str(hydra), "install-browser"], cwd=cwd, env=env, timeout=600)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            found = self.path == "/"
            body = PAGE if found else b"not found"
            self.send_response(200 if found else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8" if found else "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/"
        result = _run([str(hydra), "collect", "wines with price", url, "--json"], cwd=cwd, env=env, timeout=300)
    finally:
        server.shutdown()
        server.server_close()
    report = json.loads(result.stdout)
    rows = [(row["values"]["name"], row["values"]["price"]) for row in report["rows"]]
    assert rows == [("Merlot", 18), ("Chasselas", 21)], report


def verify_artifact(
    artifact: Path,
    *,
    work_dir: Path,
    with_browser: bool,
    expected_version: str | None,
) -> dict[str, object]:
    artifact = artifact.resolve()
    if not artifact.is_file():
        raise FileNotFoundError(artifact)

    environment = work_dir / "venv"
    if environment.exists():
        shutil.rmtree(environment)
    work_dir.mkdir(parents=True, exist_ok=True)
    venv.EnvBuilder(with_pip=True, clear=True).create(environment)
    python = _venv_python(environment)
    env = _isolated_environment(work_dir / "state")
    env["PATH"] = str(python.parent) + os.pathsep + env.get("PATH", "")
    cwd = work_dir / "state" / "cwd"

    _run([str(python), "-m", "pip", "install", "--upgrade", "pip"], cwd=cwd, env=env)
    _run(
        [str(python), "-m", "pip", "install", _artifact_requirement(artifact, with_browser=with_browser)],
        cwd=cwd,
        env=env,
        timeout=300,
    )
    _run([str(python), "-m", "pip", "check"], cwd=cwd, env=env)

    metadata = _metadata(python, cwd=cwd, env=env)
    assert str(metadata["distribution"]).lower() == "hydra-aci"
    assert metadata["metadata_version"] == metadata["package_version"]
    assert set(metadata["scripts"]) == PUBLIC_SCRIPTS
    assert str(work_dir.resolve()) in str(metadata["package_file"])
    assert metadata["api"] == "hydra_aci.core.api"
    if expected_version:
        assert metadata["package_version"] == expected_version

    scripts = {name: _venv_script(environment, name) for name in PUBLIC_SCRIPTS}
    missing = [name for name, path in scripts.items() if not path.is_file()]
    assert not missing, f"missing console scripts: {', '.join(sorted(missing))}"

    version = _run([str(scripts["hydra"]), "--version"], cwd=cwd, env=env).stdout
    assert str(metadata["package_version"]) in version
    assert "--approvals" in _run([str(scripts["hydra"]), "run", "--help"], cwd=cwd, env=env).stdout
    _run([str(scripts["hydra-connect"]), "--help"], cwd=cwd, env=env)
    _run([str(scripts["hydra-setup"]), "--help"], cwd=cwd, env=env)

    listed = _list_tools(scripts["hydra-mcp"], [], cwd=cwd, env=env)
    assert listed >= CORE_TOOLS, f"hydra-mcp lists {sorted(listed)}"
    compat = _list_tools(scripts["hydra-mcp"], ["--compat"], cwd=cwd, env=env)
    assert len(compat) == COMPAT_TOOL_COUNT, f"hydra-mcp --compat lists {sorted(compat)}"

    if with_browser:
        _browser_run(python, scripts["hydra"], cwd=cwd, env=env)

    return {
        "artifact": artifact.name,
        "distribution": metadata["distribution"],
        "version": metadata["package_version"],
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "platform": sys.platform,
        "scripts": sorted(PUBLIC_SCRIPTS),
        "mcp_tools": sorted(listed),
        "browser_run": "passed" if with_browser else "not run",
    }


def _artifacts(dist_dir: Path, kind: str) -> list[Path]:
    patterns = {
        "wheel": ["*.whl"],
        "sdist": ["*.tar.gz"],
        "all": ["*.whl", "*.tar.gz"],
    }
    found = [path for pattern in patterns[kind] for path in dist_dir.glob(pattern)]
    if len(found) != len(patterns[kind]):
        raise RuntimeError(
            f"expected one artifact for each of {patterns[kind]} in {dist_dir}, found {found}"
        )
    return sorted(found)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--kind", choices=("wheel", "sdist", "all"), default="all")
    parser.add_argument("--with-browser", action="store_true",
                        help="Also install the browser extra and Chromium and read a local page with it.")
    parser.add_argument("--expected-version")
    args = parser.parse_args()

    expected_version = args.expected_version
    tag = os.environ.get("GITHUB_REF_NAME", "")
    if expected_version is None and tag.startswith("v"):
        expected_version = tag[1:]

    results = []
    for artifact in _artifacts(args.dist_dir.resolve(), args.kind):
        results.append(
            verify_artifact(
                artifact,
                work_dir=args.work_dir.resolve() / artifact.name.replace(".", "-"),
                with_browser=args.with_browser,
                expected_version=expected_version,
            )
        )
    print(json.dumps({"ok": True, "results": results}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
