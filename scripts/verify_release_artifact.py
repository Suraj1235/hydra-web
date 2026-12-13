"""Verify Hydra release artifacts from an isolated, non-editable install.

The script is intentionally cross-platform and uses no shell-specific command
syntax. CI and release workflows run the same checks that maintainers can run
locally on Windows, macOS, or Linux.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import venv


PUBLIC_SCRIPTS = {
    "hydra",
    "hydra-authorize",
    "hydra-connect",
    "hydra-daemon",
    "hydra-mcp",
    "hydra-mcp-http",
    "hydra-setup",
}
MCP_PROTOCOL_VERSION = "2025-06-18"


def _run(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    input_text: str | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        input=input_text,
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
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(data),
            "HYDRA_AUTH_FILE": str(data / "auth.json"),
            "HYDRA_ARCHIVE_DB": str(data / "archive.db"),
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
}))
"""
    result = _run([str(python), "-I", "-c", program], cwd=cwd, env=env)
    return json.loads(result.stdout)


def _verify_mcp(executable: Path, *, cwd: Path, env: dict[str, str]) -> None:
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "hydra-release-verifier", "version": "1"},
            },
        },
        {
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
            "params": {},
        },
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    payload = "".join(json.dumps(message) + "\n" for message in messages)
    result = _run(
        [str(executable)],
        cwd=cwd,
        env=env,
        input_text=payload,
        timeout=45,
    )
    responses = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    by_id = {response.get("id"): response for response in responses}
    assert by_id[1]["result"]["serverInfo"]["name"] == "project-hydra-mcp"
    assert isinstance(by_id[2]["result"]["tools"], list)


class _McpSession:
    """One interactive stdio JSON-RPC session against an installed hydra-mcp.

    The batch check above cannot express a DEPENDENT sequence (mount, then use
    the returned session_id), which is what the release-grade lifecycle needs.
    """

    def __init__(self, executable: Path, *, cwd: Path, env: dict[str, str]) -> None:
        import queue
        import threading

        self._proc = subprocess.Popen(
            [str(executable)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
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

    def call(self, method: str, params: dict | None = None, *, timeout: float = 300.0):
        import queue
        import time as _time

        self._id += 1
        request: dict[str, object] = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            request["params"] = params
        assert self._proc.stdin is not None
        self._proc.stdin.write(json.dumps(request) + "\n")
        self._proc.stdin.flush()
        deadline = _time.monotonic() + timeout
        while True:
            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"{method} timed out after {timeout}s")
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError(f"{method} timed out after {timeout}s") from None
            if line is None:
                raise RuntimeError(f"hydra-mcp closed stdout during {method}")
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if message.get("id") == self._id:
                return message

    def notify(self, method: str, params: dict | None = None) -> None:
        request: dict[str, object] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            request["params"] = params
        assert self._proc.stdin is not None
        self._proc.stdin.write(json.dumps(request) + "\n")
        self._proc.stdin.flush()

    def close(self) -> int:
        if self._proc.stdin:
            try:
                self._proc.stdin.close()
            except Exception:
                pass
        try:
            return self._proc.wait(timeout=30)
        except Exception:
            self._proc.kill()
            return self._proc.wait(timeout=10)


def _tool_names(response: dict) -> list[str]:
    return [tool.get("name") for tool in (response.get("result") or {}).get("tools", [])]


def _verify_mcp_lifecycle(
    executable: Path, *, cwd: Path, env: dict[str, str], target: str
) -> dict[str, object]:
    """The release-grade end-to-end MCP flow over the INSTALLED artifact.

    Covers the lifecycle a harness actually exercises: initialize, list tools and
    resources, mount a destination, observe the dynamic catalog, call a generated
    capability, refresh without churning tool identities, and shut down cleanly.
    Network-dependent, so it is opt-in (--lifecycle-target) and the offline
    handshake check above stays the mandatory one.
    """
    session = _McpSession(executable, cwd=cwd, env=env)
    try:
        initialized = session.call(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "hydra-release-verifier", "version": "1"},
            },
        )
        assert initialized["result"]["serverInfo"]["name"] == "project-hydra-mcp"
        session.notify("notifications/initialized")

        bootstrap = _tool_names(session.call("tools/list"))
        for required in ("hydra_mount", "hydra_call_tool", "hydra_refresh"):
            assert required in bootstrap, f"{required} missing from {bootstrap}"

        resources = session.call("resources/list")
        assert "result" in resources, f"resources/list errored: {resources.get('error')}"

        mounted = session.call(
            "tools/call", {"name": "hydra_mount", "arguments": {"target": target}}
        )
        assert not (mounted.get("result") or {}).get("isError"), mounted
        structured = (mounted["result"].get("structuredContent") or {})
        session_id = structured.get("session_id")
        if not session_id:
            text = "".join(
                block.get("text", "") for block in (mounted["result"].get("content") or [])
            )
            session_id = json.loads(text).get("session_id")
        assert session_id, f"mount returned no session id: {mounted}"

        after_mount = _tool_names(session.call("tools/list"))
        dynamic = [name for name in after_mount if name not in bootstrap]
        assert dynamic, "mount produced no dynamic catalog"

        called = session.call("tools/call", {"name": dynamic[0], "arguments": {}})
        assert "result" in called, f"generated tool errored: {called.get('error')}"

        session.call(
            "tools/call", {"name": "hydra_refresh", "arguments": {"session_id": session_id}}
        )
        refreshed = _tool_names(session.call("tools/list"))
        churn = sorted(set(after_mount) - set(refreshed))
        assert not churn, f"refresh churned stable tool identities: {churn}"
    finally:
        code = session.close()
    assert code == 0, f"hydra-mcp exited {code} instead of shutting down cleanly"
    return {
        "target": target,
        "bootstrap_tools": len(bootstrap),
        "dynamic_tools": dynamic,
        "called_tool": dynamic[0],
        "identity_churn": 0,
        "exit_code": code,
    }


def verify_artifact(
    artifact: Path,
    *,
    work_dir: Path,
    with_browser: bool,
    expected_version: str | None,
    lifecycle_target: str | None = None,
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
    if expected_version:
        assert metadata["package_version"] == expected_version

    scripts = {name: _venv_script(environment, name) for name in PUBLIC_SCRIPTS}
    missing = [name for name, path in scripts.items() if not path.is_file()]
    assert not missing, f"missing console scripts: {', '.join(sorted(missing))}"

    version = _run([str(scripts["hydra"]), "--version"], cwd=cwd, env=env).stdout
    assert str(metadata["package_version"]) in version
    _run([str(scripts["hydra-connect"]), "--help"], cwd=cwd, env=env)
    _run([str(scripts["hydra-setup"]), "--help"], cwd=cwd, env=env)
    _run([str(scripts["hydra-mcp-http"]), "--help"], cwd=cwd, env=env)
    _run([str(scripts["hydra-authorize"]), "--status"], cwd=cwd, env=env)
    _run([str(scripts["hydra-daemon"]), "--auth-status"], cwd=cwd, env=env)

    doctor = _run(
        [
            str(scripts["hydra"]),
            "doctor",
            "--json",
            "--home",
            str(work_dir / "state" / "home"),
            "--cwd",
            str(cwd),
        ],
        cwd=cwd,
        env=env,
    )
    assert json.loads(doctor.stdout)["ok"] is True
    _verify_mcp(scripts["hydra-mcp"], cwd=cwd, env=env)

    summary: dict[str, object] = {
        "artifact": artifact.name,
        "distribution": metadata["distribution"],
        "version": metadata["package_version"],
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "platform": sys.platform,
        "with_browser": with_browser,
        "scripts": sorted(PUBLIC_SCRIPTS),
        "doctor": "passed",
        "mcp_handshake": "passed",
    }
    if lifecycle_target:
        summary["mcp_lifecycle"] = _verify_mcp_lifecycle(
            scripts["hydra-mcp"], cwd=cwd, env=env, target=lifecycle_target
        )
    return summary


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
    parser.add_argument("--with-browser", action="store_true")
    parser.add_argument("--expected-version")
    parser.add_argument(
        "--lifecycle-target",
        help=(
            "Run the release-grade end-to-end MCP lifecycle (mount, dynamic catalog, "
            "call, refresh, clean shutdown) against this URL. Network-dependent, so "
            "it is opt-in; the offline handshake check always runs."
        ),
    )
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
                lifecycle_target=args.lifecycle_target,
            )
        )
    print(json.dumps({"ok": True, "results": results}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
