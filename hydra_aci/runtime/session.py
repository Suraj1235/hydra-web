"""Private mutable session runtime and redaction-safe public snapshots."""

from __future__ import annotations

import asyncio
import inspect
import re
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Any, TypeVar
from urllib.parse import urlsplit, urlunsplit

from ..audit.redaction import redact_sensitive
from .budgets import BudgetExceeded, BudgetSnapshot, RuntimeBudgets
from .events import (
    EventHistory,
    RuntimeEvent,
    RuntimeEventType,
    freeze,
    freeze_redacted,
)
from .fsm import LifecycleEvent, LifecycleState, RuntimeStateMachine


_T = TypeVar("_T")

DEFAULT_BUDGETS: dict[str, int | float] = {
    "probes": 20,
    "time": 300,
    "requests": 200,
    "bytes": 8 * 1024 * 1024,
    "catalog": 1_000,
    "events": 1_000,
    "memory": 8 * 1024 * 1024,
}


def _safe_url(value: str) -> str:
    """Remove credentials, query parameters, and fragments from a public URL."""

    parsed = urlsplit(str(value))
    hostname = parsed.hostname or ""
    if parsed.port is not None:
        hostname = f"{hostname}:{parsed.port}"
    if parsed.scheme and hostname:
        return urlunsplit((parsed.scheme, hostname, parsed.path, "", ""))
    return str(value).split("?", 1)[0].split("#", 1)[0]


@dataclass(frozen=True)
class HydraSessionSnapshot:
    workspace_id: str
    session_id: str
    tenant_id: str
    target: str
    allowed_origins: tuple[str, ...]
    auth_handles: tuple[str, ...]
    registry: Mapping[str, Any]
    route_graph: Mapping[str, Any]
    created_at: datetime
    deadline_at: datetime
    state: LifecycleState
    event_version: int
    catalog_version: int
    page_url: str | None
    route: str | None
    drift_generation: int
    budgets: BudgetSnapshot
    telemetry: Mapping[str, int]
    events: tuple[RuntimeEvent, ...]
    failure: str | None
    cancelled: bool
    task_count: int
    lease_count: int


class RuntimeLease:
    """An asynchronous resource release callback that can run only once."""

    def __init__(
        self,
        name: str,
        release: Callable[[], Awaitable[object] | object],
    ) -> None:
        if not name:
            raise ValueError("lease name cannot be empty")
        if not callable(release):
            raise TypeError("lease release callback must be callable")
        self.name = name
        self._release = release
        self._released = False
        self._lock = asyncio.Lock()

    @property
    def released(self) -> bool:
        return self._released

    async def release(self) -> None:
        async with self._lock:
            if self._released:
                return
            result = self._release()
            if inspect.isawaitable(result):
                await result
            self._released = True


class HydraSessionRuntime:
    """Coordinate one session's lifecycle, tasks, resources, and inspection state."""

    def __init__(
        self,
        *,
        workspace_id: str,
        session_id: str,
        tenant_id: str,
        target: str,
        allowed_origins: tuple[str, ...],
        auth_handles: tuple[str, ...] = (),
        goal: str | None = None,
        deadline: timedelta | datetime | float | int | None = None,
        budgets: RuntimeBudgets | None = None,
        max_events: int = 256,
        close_timeout: float = 10.0,
    ) -> None:
        if not workspace_id or not session_id or not tenant_id:
            raise ValueError("workspace_id, session_id, and tenant_id are required")
        self._workspace_id = str(workspace_id)
        self._session_id = str(session_id)
        self._tenant_id = str(tenant_id)
        self._target = _safe_url(target)
        self._allowed_origins = tuple(_safe_url(origin) for origin in allowed_origins)
        self._auth_handles = tuple(str(handle) for handle in auth_handles)
        self._goal = goal
        self._fsm = RuntimeStateMachine()
        self._budgets = budgets or RuntimeBudgets(**DEFAULT_BUDGETS)
        self._created_at = datetime.now(timezone.utc)
        self._created_monotonic = time.monotonic()
        self._deadline_monotonic, self._deadline_at = self._make_deadline(deadline)
        self._close_timeout = max(0.0, float(close_timeout))
        event_limit = self._budgets.snapshot().limits.get("events")
        total_event_limit = int(event_limit) if event_limit is not None else None
        self._events = EventHistory(
            max_events=max_events,
            max_total_events=total_event_limit,
        )
        self._execution_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._cancel_scope = asyncio.Event()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._deadline_handle: asyncio.TimerHandle | None = None
        self._deadline_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._leases: list[RuntimeLease] = []
        self._registry: Mapping[str, Any] = MappingProxyType({})
        self._route_graph: Mapping[str, Any] = MappingProxyType({})
        self._registry_size = 0
        self._route_graph_size = 0
        self._catalog_version = 0
        self._page_url: str | None = None
        self._route: str | None = None
        self._drift_generation = 0
        self._failure: str | None = None
        self._telemetry: dict[str, int] = {}
        try:
            self._ensure_deadline_watchdog()
        except RuntimeError:
            # Synchronous construction is supported; the first async operation arms it.
            pass

    @property
    def execution_lock(self) -> asyncio.Lock:
        return self._execution_lock

    @property
    def cancelled(self) -> bool:
        return self._cancel_scope.is_set()

    @property
    def deadline_expired(self) -> bool:
        return time.monotonic() >= self._deadline_monotonic

    def _make_deadline(
        self,
        deadline: timedelta | datetime | float | int | None,
    ) -> tuple[float, datetime]:
        time_limit = self._budgets.snapshot().limits.get("time")
        if deadline is None:
            seconds = float(
                time_limit if time_limit is not None else DEFAULT_BUDGETS["time"]
            )
        elif isinstance(deadline, timedelta):
            seconds = deadline.total_seconds()
        elif isinstance(deadline, datetime):
            normalized = deadline
            if normalized.tzinfo is None:
                normalized = normalized.replace(tzinfo=timezone.utc)
            seconds = (normalized - self._created_at).total_seconds()
        elif isinstance(deadline, bool) or not isinstance(deadline, (int, float)):
            raise TypeError("deadline must be a timedelta, datetime, or seconds")
        else:
            seconds = float(deadline)
        if time_limit is not None:
            seconds = min(seconds, float(time_limit))
        return (
            self._created_monotonic + seconds,
            self._created_at + timedelta(seconds=seconds),
        )

    async def apply(
        self,
        event: LifecycleEvent,
        *,
        failure: BaseException | str | None = None,
    ) -> LifecycleState:
        if not isinstance(event, LifecycleEvent):
            raise TypeError("runtime lifecycle transitions require LifecycleEvent")
        if event in {LifecycleEvent.CLOSE, LifecycleEvent.CLOSED}:
            raise ValueError("cleanup events are internal; use close()")
        async with self._lifecycle_lock:
            state = self._transition(event)
            if event is LifecycleEvent.FAIL:
                self._failure = self._redact_failure(failure)
            self._ensure_deadline_watchdog()
            return state

    def _transition(
        self,
        event: LifecycleEvent,
        *,
        enforce_event_budget: bool = True,
    ) -> LifecycleState:
        previous = self._fsm.state
        reserved = False
        try:
            if enforce_event_budget:
                self._budgets.consume("events")
                reserved = True
            state = self._fsm.apply(event)
            self._events.record(
                RuntimeEventType.STATE_CHANGED,
                state,
                {"event": event.value, "previous_state": previous.value},
            )
        except BaseException:
            if self._fsm.state is not previous:
                self._fsm = RuntimeStateMachine(previous)
            if reserved:
                self._budgets.refund("events")
            raise
        return state

    def _transition_internal(self, event: LifecycleEvent) -> LifecycleState:
        """Apply a cleanup transition without publishing or consuming event budget."""

        return self._fsm.apply(event)

    def _ensure_deadline_watchdog(self) -> None:
        if (
            self._deadline_handle is not None
            or self._deadline_task is not None
            or self._fsm.state in {
                LifecycleState.CLOSING,
                LifecycleState.CLOSED,
            }
        ):
            return
        loop = asyncio.get_running_loop()
        delay = max(0.0, self._deadline_monotonic - time.monotonic())
        self._deadline_handle = loop.call_later(delay, self._deadline_reached)

    def _deadline_reached(self) -> None:
        self._deadline_handle = None
        if self._fsm.state in {LifecycleState.CLOSING, LifecycleState.CLOSED}:
            return
        self._deadline_task = asyncio.get_running_loop().create_task(self.cancel())

    async def add_task(self, coroutine: Coroutine[Any, Any, _T]) -> asyncio.Task[_T]:
        if not inspect.iscoroutine(coroutine):
            raise TypeError("add_task requires a coroutine object")
        async with self._lifecycle_lock:
            if self.deadline_expired:
                coroutine.close()
                raise TimeoutError("session deadline has expired")
            if self.cancelled or self._fsm.state in {
                LifecycleState.CLOSING,
                LifecycleState.CLOSED,
            }:
                coroutine.close()
                raise asyncio.CancelledError("session is cancelling or closed")
            self._ensure_deadline_watchdog()
            started = asyncio.Event()

            async def run_registered() -> _T:
                started.set()
                return await coroutine

            task = asyncio.create_task(run_registered())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        started_waiter = asyncio.get_running_loop().create_task(started.wait())
        try:
            await asyncio.wait(
                {task, started_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            task.cancel()
            if not started.is_set():
                coroutine.close()
            raise
        finally:
            started_waiter.cancel()
        if not started.is_set():
            coroutine.close()
        return task

    async def add_lease(self, lease: RuntimeLease) -> RuntimeLease:
        if not isinstance(lease, RuntimeLease):
            raise TypeError("lease must be a RuntimeLease")
        release_now = False
        async with self._lifecycle_lock:
            if self._fsm.state in {LifecycleState.CLOSING, LifecycleState.CLOSED}:
                release_now = True
            else:
                self._leases.append(lease)
                self._ensure_deadline_watchdog()
        if release_now:
            await self._release_one_bounded(lease)
        return lease

    async def cancel(self) -> None:
        self._cancel_scope.set()
        async with self._lifecycle_lock:
            if self._fsm.state not in {
                LifecycleState.CANCELLED,
                LifecycleState.CLOSING,
                LifecycleState.CLOSED,
            }:
                self._transition_internal(LifecycleEvent.CANCEL)
        await self._cancel_tasks(time.monotonic() + self._close_timeout)

    async def close(self) -> None:
        close_task: asyncio.Task[None]
        async with self._close_lock:
            if self._fsm.state is LifecycleState.CLOSED:
                return
            if self._close_task is None or self._close_task.done():
                self._close_task = asyncio.get_running_loop().create_task(
                    self._run_close()
                )
            close_task = self._close_task
        try:
            await asyncio.shield(close_task)
        finally:
            if close_task.done() and not close_task.cancelled():
                try:
                    failed = close_task.exception() is not None
                except asyncio.CancelledError:
                    failed = True
                if failed:
                    async with self._close_lock:
                        if self._close_task is close_task:
                            self._close_task = None

    async def _run_close(self) -> None:
        self._cancel_scope.set()
        deadline = time.monotonic() + self._close_timeout
        async with self._lifecycle_lock:
            if self._fsm.state is not LifecycleState.CLOSING:
                self._transition_internal(LifecycleEvent.CLOSE)

        deadline_handle = self._deadline_handle
        if deadline_handle is not None:
            deadline_handle.cancel()
            self._deadline_handle = None
        deadline_task = self._deadline_task
        if deadline_task is not None and deadline_task is not asyncio.current_task():
            deadline_task.cancel()

        pending_tasks = await self._cancel_tasks(deadline)
        release_errors, pending_leases = await self._release_leases(deadline)
        if pending_tasks or pending_leases:
            error = TimeoutError("runtime cleanup deadline exceeded")
            if self._failure is None:
                self._failure = self._redact_failure(error)
            raise error
        if release_errors:
            if self._failure is None:
                self._failure = self._redact_failure(release_errors[0])
            raise release_errors[0]

        async with self._lifecycle_lock:
            if self._fsm.state is LifecycleState.CLOSING:
                self._transition_internal(LifecycleEvent.CLOSED)

    async def _cancel_tasks(self, deadline: float) -> tuple[asyncio.Task[Any], ...]:
        current = asyncio.current_task()
        tasks = [task for task in tuple(self._tasks) if task is not current]
        for task in tasks:
            task.cancel()
        if not tasks:
            return ()
        _, pending = await asyncio.wait(
            tasks,
            timeout=max(0.0, deadline - time.monotonic()),
        )
        return tuple(pending)

    async def _release_leases(
        self,
        deadline: float,
    ) -> tuple[list[BaseException], tuple[asyncio.Task[Any], ...]]:
        release_tasks = [
            asyncio.create_task(lease.release())
            for lease in tuple(self._leases)
            if not lease.released
        ]
        if not release_tasks:
            return [], ()
        done, pending = await asyncio.wait(
            release_tasks,
            timeout=max(0.0, deadline - time.monotonic()),
        )
        for task in pending:
            task.cancel()
        errors: list[BaseException] = []
        for task in done:
            try:
                task.result()
            except BaseException as exc:
                errors.append(exc)
        return errors, tuple(pending)

    async def _release_one_bounded(self, lease: RuntimeLease) -> None:
        task = asyncio.create_task(lease.release())
        done, pending = await asyncio.wait({task}, timeout=self._close_timeout)
        if pending:
            task.cancel()
            raise TimeoutError("runtime cleanup deadline exceeded")
        task.result()

    def update_route(self, *, page_url: str | None, route: str | None) -> None:
        self._page_url = _safe_url(page_url) if page_url else None
        redacted_route = redact_sensitive(route) if route is not None else None
        self._route = str(redacted_route) if redacted_route is not None else None

    def bump_catalog_version(self) -> int:
        self._budgets.consume("catalog")
        self._catalog_version += 1
        return self._catalog_version

    def replace_registry(self, registry: Mapping[str, Any]) -> int:
        """Atomically publish a redacted immutable canonical registry snapshot."""

        staged, staged_size = freeze_redacted(registry)
        memory_delta = staged_size - self._registry_size
        memory_reserved = False
        catalog_reserved = False
        try:
            if memory_delta > 0:
                self._budgets.consume("memory", memory_delta)
                memory_reserved = True
            self._budgets.consume("catalog")
            catalog_reserved = True
            version = self._catalog_version + 1
            self.record_event(
                RuntimeEventType.CATALOG_CHANGED,
                {"catalog_version": version},
            )
        except BaseException:
            if catalog_reserved:
                self._budgets.refund("catalog")
            if memory_reserved:
                self._budgets.refund("memory", memory_delta)
            raise
        self._registry = staged
        self._registry_size = staged_size
        self._catalog_version = version
        if memory_delta < 0:
            self._budgets.refund("memory", -memory_delta)
        return version

    def replace_route_graph(self, route_graph: Mapping[str, Any]) -> None:
        """Atomically publish a redacted immutable route graph snapshot."""

        staged, staged_size = freeze_redacted(route_graph)
        memory_delta = staged_size - self._route_graph_size
        memory_reserved = False
        try:
            if memory_delta > 0:
                self._budgets.consume("memory", memory_delta)
                memory_reserved = True
            self.record_event(
                RuntimeEventType.ROUTE_CHANGED,
                {"route_graph_updated": True},
            )
        except BaseException:
            if memory_reserved:
                self._budgets.refund("memory", memory_delta)
            raise
        self._route_graph = staged
        self._route_graph_size = staged_size
        if memory_delta < 0:
            self._budgets.refund("memory", -memory_delta)

    def bump_drift_generation(self) -> int:
        self._drift_generation += 1
        return self._drift_generation

    def consume_budget(self, name: str, amount: int | float = 1) -> None:
        self._budgets.consume(name, amount)

    def increment_telemetry(self, name: str, amount: int = 1) -> int:
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
            raise ValueError("telemetry increments must be non-negative integers")
        if name not in self._telemetry and len(self._telemetry) >= 64:
            raise BudgetExceeded("telemetry counter cardinality budget exceeded")
        self._telemetry[name] = self._telemetry.get(name, 0) + amount
        return self._telemetry[name]

    def record_event(
        self,
        event_type: RuntimeEventType,
        data: dict[str, Any],
    ) -> RuntimeEvent:
        self._budgets.consume("events")
        try:
            return self._events.record(event_type, self._fsm.state, data)
        except Exception:
            self._budgets.refund("events")
            raise

    def snapshot(self) -> HydraSessionSnapshot:
        return HydraSessionSnapshot(
            workspace_id=self._workspace_id,
            session_id=self._session_id,
            tenant_id=self._tenant_id,
            target=self._target,
            allowed_origins=self._allowed_origins,
            auth_handles=self._auth_handles,
            registry=freeze(self._registry),
            route_graph=freeze(self._route_graph),
            created_at=self._created_at,
            deadline_at=self._deadline_at,
            state=self._fsm.state,
            event_version=self._events.version,
            catalog_version=self._catalog_version,
            page_url=self._page_url,
            route=self._route,
            drift_generation=self._drift_generation,
            budgets=self._budgets.snapshot(),
            telemetry=MappingProxyType(dict(self._telemetry)),
            events=self._events.snapshot(),
            failure=self._failure,
            cancelled=self.cancelled,
            task_count=sum(not task.done() for task in self._tasks),
            lease_count=sum(not lease.released for lease in self._leases),
        )

    @staticmethod
    def _redact_failure(failure: BaseException | str | None) -> str:
        if failure is None:
            return "runtime failed"
        redacted = str(redact_sensitive(failure))
        return re.sub(
            r"(?i)\b(?:token|secret|password|passwd|api[_-]?key|credential)\s*[:=]\s*\[REDACTED\]",
            "[REDACTED]",
            redacted,
        )
