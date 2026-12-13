import asyncio
import contextlib
from dataclasses import dataclass
import inspect
import json
import logging
import time
from enum import Enum
from typing import Dict, Any, Optional
from urllib.parse import urlsplit
import websockets
from websockets.asyncio.server import Server, ServerConnection
from websockets.typing import Origin
from .enclave import BrowserEnclave
from .config import HydraConfig
from .runtime.events import (
    MAX_EVENT_PAYLOAD_BYTES,
    RuntimeEventType,
    json_payload_size,
    json_safe_copy,
)
from .runtime.fsm import LifecycleEvent, LifecycleState
from .runtime.session import HydraSessionRuntime, RuntimeLease
from .audit.redaction import redact_sensitive, safe_json_dumps

logger = logging.getLogger("hydra_aci.kernel")


class SessionState(str, Enum):
    """FSM states for a Hydra session.

    Inheriting from ``str`` keeps backward-compatibility: ``SessionState.INIT == "init"``
    is ``True`` and existing code that stores / compares raw strings keeps working.
    """
    INIT = "init"
    DISCOVERING = "discovering"
    INGESTING = "ingesting"
    EXECUTING = "executing"
    TEARDOWN = "teardown"


# Valid FSM transitions — accepts both enum members and plain strings thanks to str-Enum.
VALID_TRANSITIONS: Dict[str, set] = {
    "init": {"discovering", "teardown"},
    "discovering": {"ingesting", "executing", "teardown"},
    "ingesting": {"executing", "teardown"},
    "executing": {"discovering", "teardown"},  # back to discovering if page navigates
    "teardown": set(),  # terminal state
}

_RUNTIME_TO_LEGACY_STATE = {
    LifecycleState.CREATED: SessionState.INIT,
    LifecycleState.DISCOVERING: SessionState.DISCOVERING,
    LifecycleState.READY: SessionState.DISCOVERING,
    LifecycleState.PROBING: SessionState.INGESTING,
    LifecycleState.EXECUTING: SessionState.EXECUTING,
    LifecycleState.VERIFYING: SessionState.EXECUTING,
    LifecycleState.CHALLENGE: SessionState.EXECUTING,
    LifecycleState.REFRESHING: SessionState.DISCOVERING,
    LifecycleState.FAILED: SessionState.TEARDOWN,
    LifecycleState.CANCELLED: SessionState.TEARDOWN,
    LifecycleState.CLOSING: SessionState.TEARDOWN,
    LifecycleState.CLOSED: SessionState.TEARDOWN,
}


@dataclass(frozen=True)
class KernelSessionInspection:
    """The only kernel session shape intended for inspection or transport."""

    session_id: str
    target: str
    state: SessionState

    def to_dict(self) -> Dict[str, str]:
        return {
            "session_id": self.session_id,
            "target": self.target,
            "state": self.state.value,
        }


class _KernelSession(dict):
    """Legacy mapping facade whose state is derived from Runtime V2."""

    def __init__(self, runtime: HydraSessionRuntime, values: Dict[str, Any]) -> None:
        super().__init__(values)
        dict.__setitem__(self, "runtime", runtime)

    def __getitem__(self, key: str) -> Any:
        if key == "state":
            runtime = dict.__getitem__(self, "runtime")
            return _RUNTIME_TO_LEGACY_STATE[runtime.snapshot().state]
        return dict.__getitem__(self, key)

    def __setitem__(self, key: str, value: Any) -> None:
        if key == "state":
            raise TypeError("session state is owned by the kernel runtime")
        dict.__setitem__(self, key, value)

    def __contains__(self, key: object) -> bool:
        return key == "state" or dict.__contains__(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        if key == "state":
            return self["state"]
        return dict.get(self, key, default)

    def copy(self) -> Dict[str, Any]:
        copied = dict.copy(self)
        copied["state"] = self["state"]
        return copied

    def keys(self):
        return self.copy().keys()

    def items(self):
        return self.copy().items()

    def values(self):
        return self.copy().values()
FSM_MERMAID_DOC_START = "<!-- HYDRA_KERNEL_FSM_START -->"
FSM_MERMAID_DOC_END = "<!-- HYDRA_KERNEL_FSM_END -->"


def fsm_mermaid() -> str:
    """Render the live Kernel FSM as a deterministic Mermaid state diagram.

    Returns:
        Mermaid source generated directly from ``VALID_TRANSITIONS``.

    Example:
        ``stateDiagram-v2`` followed by one transition line per valid edge.
    """

    lines = ["stateDiagram-v2", "    [*] --> init"]
    for source in sorted(VALID_TRANSITIONS):
        targets = VALID_TRANSITIONS[source]
        if not targets:
            lines.append(f"    {source} --> [*]")
            continue
        for target in sorted(targets):
            lines.append(f"    {source} --> {target}")
    return "\n".join(lines)


def _safe_fingerprint_report(enclave: Any) -> Optional[Dict[str, Any]]:
    get_report = getattr(enclave, "get_fingerprint_report", None)
    if not callable(get_report):
        return None
    if inspect.iscoroutinefunction(get_report):
        return None
    try:
        report = get_report()
    except Exception as exc:
        logger.debug("Kernel: failed to read H5 fingerprint report: %s", exc)
        return None
    if inspect.isawaitable(report):
        close = getattr(report, "close", None)
        if callable(close):
            close()
        return None
    return report if isinstance(report, dict) else None


def _origin_for_target(target: str) -> str:
    parsed = urlsplit(target)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return target.split("/", 1)[0]


def _legacy_transition_events(
    current: LifecycleState,
    requested: SessionState,
) -> tuple[LifecycleEvent, ...]:
    if requested is SessionState.DISCOVERING:
        if current is LifecycleState.CREATED:
            return (LifecycleEvent.DISCOVER,)
        if current is LifecycleState.EXECUTING:
            return (LifecycleEvent.DISCOVER,)
        return (LifecycleEvent.REFRESH,)
    if requested is SessionState.INGESTING:
        return (LifecycleEvent.PROBE,)
    if requested is SessionState.EXECUTING:
        if current is LifecycleState.READY:
            return (LifecycleEvent.EXECUTE,)
        return (LifecycleEvent.READY, LifecycleEvent.EXECUTE)
    if requested is SessionState.TEARDOWN:
        return (LifecycleEvent.CLOSE,)
    raise ValueError(f"Cannot transition an active session to {requested.value!r}")


class OrchestrationKernel:
    def __init__(
        self,
        config: Optional[HydraConfig] = None,
        host: str = "localhost",
        port: int = 8765,
        cleanup_timeout: float = 10.0,
    ):
        self.config = config or HydraConfig()
        self.host = host
        self.port = port
        self.cleanup_timeout = max(0.0, float(cleanup_timeout))
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._session_locks: Dict[str, asyncio.Lock] = {}
        self.server: Optional[Server] = None
        self._cleanup_handle: Optional[asyncio.Task] = None

    def _session_lock(self, session_id: str) -> asyncio.Lock:
        return self._session_locks.setdefault(session_id, asyncio.Lock())

    @staticmethod
    def _inspection_from_record(
        session_id: str,
        session: Dict[str, Any],
    ) -> KernelSessionInspection:
        runtime = session.get("runtime")
        if isinstance(runtime, HydraSessionRuntime):
            snapshot = runtime.snapshot()
            return KernelSessionInspection(
                session_id=snapshot.session_id,
                target=snapshot.target,
                state=_RUNTIME_TO_LEGACY_STATE[snapshot.state],
            )
        target = str(session.get("target", ""))
        parsed = urlsplit(target)
        hostname = parsed.hostname or ""
        if parsed.port is not None:
            hostname = f"{hostname}:{parsed.port}"
        if parsed.scheme and hostname:
            target = parsed._replace(
                netloc=hostname,
                query="",
                fragment="",
            ).geturl()
        else:
            target = target.split("?", 1)[0].split("#", 1)[0]
        try:
            state = SessionState(session.get("state", SessionState.INIT))
        except ValueError:
            state = SessionState.INIT
        return KernelSessionInspection(
            session_id=str(session.get("session_id", session_id)),
            target=target,
            state=state,
        )

    async def inspect_session(
        self,
        session_id: str,
    ) -> KernelSessionInspection | None:
        async with self._lock:
            session = self.sessions.get(session_id)
            if session is None:
                return None
            return self._inspection_from_record(session_id, session)

    async def list_session_inspections(self) -> tuple[KernelSessionInspection, ...]:
        async with self._lock:
            return tuple(
                self._inspection_from_record(session_id, session)
                for session_id, session in self.sessions.items()
            )

    async def create_session(
        self,
        session_id: str,
        target: str,
        goal: str,
        mode: str = "stealth",
        cdp_url: Optional[str] = None,
        browserbase_api_key: Optional[str] = None,
        *,
        workspace_id: str = "default",
        tenant_id: str = "default",
        allowed_origins: Optional[tuple[str, ...]] = None,
        auth_handles: tuple[str, ...] = (),
        browser_backend: Optional[str] = None,
        profile_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Initializes a session with a browser enclave and state tracking."""
        async with self._session_lock(session_id):
            # Prevent silent session overwrite — close existing session first
            async with self._lock:
                old_session = self.sessions.pop(session_id, None)
            if old_session is not None:
                logger.warning(
                    "Session %s already exists. Closing old session before creating new one.",
                    session_id,
                )
                await self._close_session_record(
                    session_id,
                    old_session,
                    collision=True,
                )

            enclave = BrowserEnclave(
                config=self.config,
                cdp_url=cdp_url,
                browserbase_api_key=browserbase_api_key,
                backend_override=browser_backend,
                profile_dir_override=profile_dir,
            )
            runtime = HydraSessionRuntime(
                workspace_id=workspace_id,
                session_id=session_id,
                tenant_id=tenant_id,
                target=target,
                allowed_origins=allowed_origins or (_origin_for_target(target),),
                auth_handles=auth_handles,
                goal=goal,
                deadline=float(self.config.session_ttl_seconds),
                close_timeout=self.cleanup_timeout,
            )
            logger.info(
                "Creating session %s for target %s",
                session_id,
                runtime.snapshot().target,
            )
            await runtime.add_lease(RuntimeLease("browser", enclave.close))
            fingerprint_report = _safe_fingerprint_report(enclave)
            session_info: Dict[str, Any] = {
                "session_id": session_id,
                "target": target,
                "goal": goal,
                "mode": mode,
                "browser_backend": browser_backend or getattr(self.config, "browser_backend", "chromium"),
                "enclave": enclave,
                "history": [],
                "discovered_apis": [],
                "cached_schemas": None,
                "_created_at": time.monotonic()
            }
            if fingerprint_report is not None:
                session_info["fingerprint_report"] = fingerprint_report
            managed_session = _KernelSession(runtime, session_info)
            async with self._lock:
                self.sessions[session_id] = managed_session
            return managed_session

    async def transition_state(self, session_id: str, new_state: str):
        """Transitions the state of a session with FSM validation."""
        async with self._session_lock(session_id):
            async with self._lock:
                session = self.sessions.get(session_id)
                if session is None:
                    raise ValueError(f"Session {session_id} not found")
                old_state = session["state"]
                try:
                    requested_state = SessionState(new_state)
                except ValueError as exc:
                    raise ValueError(f"Unknown session state: {new_state!r}") from exc
                allowed = VALID_TRANSITIONS.get(old_state, set())
                if requested_state not in allowed:
                    raise ValueError(
                        f"Invalid state transition: {old_state} -> {requested_state}. "
                        f"Allowed transitions from '{old_state}': {allowed}"
                    )
                runtime = session.get("runtime")

            if isinstance(runtime, HydraSessionRuntime):
                if requested_state is SessionState.TEARDOWN:
                    await runtime.close()
                else:
                    for event in _legacy_transition_events(
                        runtime.snapshot().state,
                        requested_state,
                    ):
                        await runtime.apply(event)
            else:
                session["state"] = requested_state
            logger.info(
                "Session %s transitioned from %s -> %s",
                session_id,
                old_state,
                requested_state,
            )
            await self.broadcast_telemetry(session_id, {
                "event": "state_transition",
                "old_state": old_state,
                "new_state": requested_state,
            })

    async def apply_event(
        self,
        session_id: str,
        event: LifecycleEvent,
        *,
        failure: BaseException | str | None = None,
    ) -> LifecycleState:
        """Apply a typed lifecycle event through the kernel-owned runtime."""

        if not isinstance(event, LifecycleEvent):
            raise TypeError("kernel lifecycle transitions require LifecycleEvent")
        async with self._session_lock(session_id):
            async with self._lock:
                session = self.sessions.get(session_id)
                if session is None:
                    raise ValueError(f"Session {session_id} not found")
                runtime = session.get("runtime")
                if not isinstance(runtime, HydraSessionRuntime):
                    raise ValueError(f"Session {session_id} is not managed by Runtime V2")
            return await runtime.apply(event, failure=failure)

    async def broadcast_telemetry(self, session_id: str, data: Dict[str, Any]):
        """Multiplexes and logs session telemetry trace."""
        safe_data = json_safe_copy(redact_sensitive(json_safe_copy(data)))
        if json_payload_size(safe_data) > MAX_EVENT_PAYLOAD_BYTES:
            raise ValueError(
                f"runtime payload exceeds {MAX_EVENT_PAYLOAD_BYTES} byte limit"
            )
        log_entry = {"session_id": session_id, "data": safe_data}
        logger.info("Telemetry [%s]: %s", session_id, safe_json_dumps(safe_data))
        async with self._lock:
            session = self.sessions.get(session_id)
            if session is not None:
                history = session["history"]
                history.append(log_entry)
                del history[:-256]
                runtime = session.get("runtime")
                if (
                    isinstance(runtime, HydraSessionRuntime)
                    and safe_data.get("event") != "state_transition"
                ):
                    runtime.record_event(RuntimeEventType.TELEMETRY, safe_data)

    async def delete_session(self, session_id: str) -> bool:
        """Deletes a session by ID, closing its enclave first."""
        async with self._session_lock(session_id):
            async with self._lock:
                session = self.sessions.pop(session_id, None)
            if session is None:
                return False
            await self._close_session_record(session_id, session)
            return True

    async def _close_session_record(
        self,
        session_id: str,
        session: Dict[str, Any],
        *,
        collision: bool = False,
    ) -> None:
        runtime = session.get("runtime")
        try:
            if isinstance(runtime, HydraSessionRuntime):
                await runtime.close()
            else:
                close_task = asyncio.create_task(session["enclave"].close())
                done, pending = await asyncio.wait(
                    {close_task},
                    timeout=self.cleanup_timeout,
                )
                if pending:
                    close_task.cancel()
                    raise TimeoutError("kernel cleanup deadline exceeded")
                next(iter(done)).result()
        except Exception as exc:
            suffix = " on id collision" if collision else ""
            logger.warning(
                f"Error closing stale enclave for session {session_id}{suffix}: {exc}"
            )
            # Bounding the close without guaranteeing RELEASE only converts a hang
            # into a leak: the cancelled task leaves the Playwright driver
            # subprocess -- and every browser it spawned -- alive. Live evidence
            # (board chunk 7): C11 ended pending_human after 7 steps, then C15 (a
            # 3-step/194s genuine pass on the baseline) HARD TIMED OUT at 598s with
            # steps=0, never getting past mount, in the SAME process. The previous
            # class's un-reaped browser starved the next launch.
            await self._force_reap_enclave(session_id, session)

    async def _force_reap_enclave(
        self, session_id: str, session: Dict[str, Any]
    ) -> None:
        """Last-resort release after ``enclave.close()`` hung or raised.

        Stops the Playwright driver directly: that reaps the driver subprocess and
        every browser under it, which is exactly what a cancelled ``close()`` leaves
        behind. ``browser.close()`` is deliberately NOT retried first -- it is
        usually the call that just hung, so retrying it would re-hang teardown.
        Tightly bounded and never raises: this runs on the failure path, so it must
        not be able to make teardown worse than it already is.
        """
        enclave = session.get("enclave")
        driver = getattr(enclave, "playwright", None) if enclave is not None else None
        stop = getattr(driver, "stop", None)
        if not callable(stop):
            return
        try:
            await asyncio.wait_for(stop(), timeout=max(2.0, self.cleanup_timeout / 2))
            logger.warning(
                "Force-reaped the Playwright driver for session %s after a wedged "
                "enclave close; the browser subprocess would otherwise have leaked "
                "into the next mount.",
                session_id,
            )
        except Exception as exc:  # noqa: BLE001 - last resort, never raise
            logger.warning(
                "Force-reap of the Playwright driver for session %s also failed "
                "(%s: %s); a browser subprocess may still be leaked.",
                session_id, type(exc).__name__, exc,
            )

    async def cleanup_expired_sessions(self):
        """Background task that evicts sessions older than config.session_ttl_seconds."""
        while True:
            await asyncio.sleep(60)
            now = time.monotonic()
            pause_ttl = float(
                getattr(self.config, "human_pause_timeout_seconds", 3600.0)
            )
            async with self._lock:
                expired = [
                    sid
                    for sid, session in self.sessions.items()
                    # A session awaiting a human decision (pinned) is not idle --
                    # keep it until its own, longer, pause deadline passes.
                    if not session.get("_pinned")
                    and now - session.get("_created_at", now)
                    > self.config.session_ttl_seconds
                ]
                pinned_expired = [
                    sid
                    for sid, session in self.sessions.items()
                    if session.get("_pinned")
                    and now - session.get("_created_at", now) > pause_ttl
                ]
            for sid in expired + pinned_expired:
                logger.warning(f"Evicting expired session {sid}")
                await self.delete_session(sid)

    async def handle_rpc(
        self,
        websocket: ServerConnection,
        path: Optional[str] = None,
    ) -> None:
        """Processes JSON-RPC 2.0 requests over WebSockets.

        JSON-RPC 2.0 error codes used:
          -32700  Parse error      – message is not valid JSON.
          -32600  Invalid request  – JSON parsed but is not a valid request object.
          -32601  Method not found – method is unknown or not implemented.
          -32602  Invalid params   – required params are missing or have wrong type.
          -32603  Internal error   – unexpected server-side exception.
        """
        async for message in websocket:
            req_id: Any = None
            try:
                # -32700: parse error — bad JSON
                try:
                    request = json.loads(message)
                except json.JSONDecodeError as parse_exc:
                    logger.warning(f"JSON parse error: {parse_exc}")
                    await websocket.send(json.dumps({
                        "jsonrpc": "2.0",
                        "error": {"code": -32700, "message": f"Parse error: {parse_exc}"},
                        "id": None,
                    }))
                    continue

                req_id = request.get("id")

                # -32600: invalid request — must have a "method" key that is a string
                method = request.get("method")
                if not isinstance(method, str) or not method:
                    logger.warning(f"Invalid JSON-RPC request — missing or non-string method: {request!r}")
                    await websocket.send(json.dumps({
                        "jsonrpc": "2.0",
                        "error": {"code": -32600, "message": "Invalid Request: 'method' must be a non-empty string"},
                        "id": req_id,
                    }))
                    continue

                params: Dict[str, Any] = request.get("params", {})

                result = await self.execute_rpc_method(method, params)
                response = {
                    "jsonrpc": "2.0",
                    "result": result,
                    "id": req_id,
                }
                await websocket.send(json.dumps(response))

            except NotImplementedError as e:
                # -32601: method not found / not implemented
                logger.warning(f"Unknown RPC method: {e}")
                await websocket.send(json.dumps({
                    "jsonrpc": "2.0",
                    "error": {"code": -32601, "message": f"Method not found: {e}"},
                    "id": req_id,
                }))
            except (KeyError, TypeError, ValueError) as e:
                # -32602: invalid params — missing required key or wrong type
                logger.warning(f"Invalid RPC params: {e}")
                await websocket.send(json.dumps({
                    "jsonrpc": "2.0",
                    "error": {"code": -32602, "message": f"Invalid params: {e}"},
                    "id": req_id,
                }))
            except Exception as e:
                # -32603: unexpected internal error
                logger.error(f"Internal error handling RPC request: {e}", exc_info=True)
                await websocket.send(json.dumps({
                    "jsonrpc": "2.0",
                    "error": {"code": -32603, "message": f"Internal error: {e}"},
                    "id": req_id,
                }))

    async def execute_rpc_method(self, method: str, params: Dict[str, Any]) -> Any:
        """Executes a business logic function corresponding to RPC method."""
        if method not in {"session.init", "session.close", "session.list"}:
            raise NotImplementedError(f"Method {method} not supported.")

        if method == "session.list":
            inspections = await self.list_session_inspections()
            return {
                "sessions": [inspection.to_dict() for inspection in inspections]
            }

        raw_session_id = params.get("session_id")
        if not isinstance(raw_session_id, str) or not raw_session_id:
            raise ValueError("session_id must be a non-empty string")
        session_id = raw_session_id

        if method == "session.init":
            session_info = await self.create_session(
                session_id=session_id,
                target=params["target"],
                goal=params["goal"],
                mode=params.get("mode", "stealth"),
                cdp_url=params.get("cdp_url"),
                browserbase_api_key=params.get("browserbase_api_key")
            )
            try:
                page = await session_info["enclave"].start(
                    browserbase_project_id=params.get("browserbase_project_id")
                )
                fingerprint_report = _safe_fingerprint_report(session_info["enclave"])
                if fingerprint_report is not None:
                    session_info["fingerprint_report"] = fingerprint_report
                await self.transition_state(session_id, SessionState.DISCOVERING)
                return {"status": "initialized", "url": page.url}
            except asyncio.CancelledError:
                runtime = session_info["runtime"]
                await runtime.cancel()
                await self.delete_session(session_id)
                raise
            except Exception as exc:
                await self.apply_event(
                    session_id,
                    LifecycleEvent.FAIL,
                    failure=exc,
                )
                await self.delete_session(session_id)
                raise

        elif method == "session.close":
            if session_id in self.sessions:
                await self.transition_state(session_id, SessionState.TEARDOWN)
                await self.delete_session(session_id)
                return {"status": "closed"}
            return {"status": "not_found"}

        raise NotImplementedError(f"Method {method} not supported.")

    async def start_server(self) -> None:
        """Starts the WebSocket server with session cleanup.

        WebSocket tunables (max_size, ping_interval) are read from config so they
        can be overridden via HYDRA_WS_MAX_SIZE / HYDRA_WS_PING_INTERVAL env vars
        without touching source code (P1-5).
        """
        self._cleanup_handle = asyncio.create_task(self.cleanup_expired_sessions())
        # WHO MAY ASK, not what may be asked. `handle_rpc` goes from
        # `json.loads` straight to dispatch, and browsers do NOT apply the
        # Same-Origin Policy to WebSocket handshakes -- so before this, any page
        # the operator merely VISITED could drive the agent. Binding to loopback
        # is no defence: the attacker's code runs in the operator's own browser.
        # MEASURED by execution against a real kernel:
        #
        #     Origin: https://evil.example  ->  EXECUTED  {"sessions": []}
        #
        # and the surface is not read-only -- `session.init` accepts a
        # caller-chosen `cdp_url`, pointing Hydra's browser control wherever the
        # caller likes.
        #
        # `origins=` is the websockets library's OWN implementation of this
        # check, so there is no second mechanism here. `None` in the list means
        # "a client that sent no Origin header", which is every non-browser
        # caller -- the SDK, the CLI, the suite -- so they are unaffected. An
        # operator with a legitimate local web UI names it in
        # `ws_allowed_origins`; nothing is trusted by default.
        allowed_origins: tuple[Origin | None, ...] = (
            None,
            *(Origin(origin) for origin in self.config.ws_allowed_origins),
        )
        self.server = await websockets.serve(
            self.handle_rpc,
            self.host,
            self.port,
            max_size=self.config.ws_max_size,
            ping_interval=self.config.ws_ping_interval,
            origins=allowed_origins,
        )
        logger.info(
            f"Hydra Kernel WebSocket server running on ws://{self.host}:{self.port} "
            f"(max_size={self.config.ws_max_size}, "
            f"ping_interval={self.config.ws_ping_interval}, "
            f"browser_origins_allowed={list(self.config.ws_allowed_origins)})"
        )

    async def stop_server(self):
        """Stops the WebSocket server and cleanup task."""
        if self._cleanup_handle:
            self._cleanup_handle.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._cleanup_handle
            self._cleanup_handle = None
        for session_id in tuple(self.sessions):
            await self.delete_session(session_id)
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            logger.info("Hydra Kernel WebSocket server stopped.")
