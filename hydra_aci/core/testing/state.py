"""In-memory clock, ids, sinks, store, kernel, leases and buckets.

Why: later parts are built in parallel; these follow the same rules the real
store and kernel must (first mapping wins, compare-and-set pause versions,
illegal transitions rejected and logged, one writer per account).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone

from ..ports import Event
from ..schema import (AccountLease, AccountRef, AdmittedServer, Caller, Capability, Checkpoint, ConstraintLedger, EffectEntry, Evidence,
                      IdentityMode, IllegalTransition, KernelUnit, LeaseState, NodeStatus, OperationClass,
                      Grant, OperationKey, PauseRecord, RunResult, SiteProfile, TaskNode, TaskRecord, TaskState,
                      TimedValue, constants, next_state, refuse_secrets)

START = datetime(2027, 1, 12, 13, 0, tzinfo=timezone.utc)


class FakeClock:
    """Time moves only when told to; ``sleep`` advances it instead of waiting."""

    def __init__(self, start: datetime = START) -> None:
        self._start = start
        self._elapsed = 0.0

    def now(self) -> datetime:
        return self._start + timedelta(seconds=self._elapsed)

    def monotonic(self) -> float:
        return self._elapsed

    def advance(self, seconds: float) -> None:
        self._elapsed += seconds

    async def sleep(self, seconds: float) -> None:
        self.advance(max(0.0, seconds))
        await asyncio.sleep(0)


class SequentialIds:
    def __init__(self) -> None:
        self._counts: dict[str, int] = {}

    def new_id(self, prefix: str) -> str:
        self._counts[prefix] = self._counts.get(prefix, 0) + 1
        return f"{prefix}_{self._counts[prefix]:04d}"


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[Event] = []

    async def emit(self, event: Event) -> None:
        self.events.append(event)

    def lines(self) -> list[str]:
        return [e.line for e in self.events if e.line]


class MemoryStore:
    """The whole :class:`~hydra_aci.core.ports.Store` in dictionaries."""

    def __init__(self) -> None:
        self.capabilities: dict[str, list[Capability]] = {}
        self.aliases: dict[str, str] = {}
        self.mappings: dict[tuple[str, str], str] = {}
        self.profiles: dict[str, SiteProfile] = {}
        self.tasks: dict[str, TaskRecord] = {}
        self.nodes: dict[str, tuple[str, TaskNode]] = {}
        self.evidence: dict[str, tuple[str, Evidence]] = {}
        self.ledger: dict[str, tuple[str, EffectEntry]] = {}
        self.ledgers: dict[str, ConstraintLedger] = {}
        self.checkpoints: dict[str, Checkpoint] = {}
        self.pauses: dict[str, PauseRecord] = {}
        self.consumed: set[str] = set()
        self.results: dict[str, RunResult] = {}
        self.rows: list[tuple[str, str | None, Mapping[str, TimedValue]]] = []
        self.callers: dict[str, tuple[Caller, Grant]] = {}  # token hash -> caller
        self.servers: dict[str, AdmittedServer] = {}

    async def close(self) -> None:
        return None

    async def put_capability(self, capability: Capability) -> None:
        versions = self.capabilities.setdefault(capability.id, [])
        versions.append(capability)
        del versions[: -constants.VERSIONS_PER_DESCRIPTOR]

    def _resolve(self, capability_id: str) -> str:
        seen = set()
        while capability_id in self.aliases and capability_id not in seen:
            seen.add(capability_id)
            capability_id = self.aliases[capability_id]
        return capability_id

    async def get_capability(self, capability_id: str) -> Capability | None:
        versions = self.capabilities.get(self._resolve(capability_id))
        return versions[-1] if versions else None

    def _latest(self) -> list[Capability]:
        return [v[-1] for v in self.capabilities.values() if v]

    async def capabilities_for_site(self, site: str, *, include_retired: bool = False) -> list[Capability]:
        now = datetime.now(timezone.utc)
        return [c for c in self._latest() if c.site == site
                and (include_retired or not c.validation.is_retired(now))]

    async def capabilities_of_class(self, op_class: OperationClass) -> list[Capability]:
        return [c for c in self._latest() if c.op_class == op_class]

    async def find_command(self, site: str, name: str) -> Capability | None:
        for capability in self._latest():
            if capability.site != site:
                continue
            if capability.name == name or any(a.old == name for a in capability.provenance.aliases):
                return capability
        return None

    async def alias_capability(self, old_id: str, new_id: str) -> None:
        self.aliases[old_id] = new_id
        self.capabilities.pop(old_id, None)

    async def delete_capability(self, capability_id: str) -> None:
        self.capabilities.pop(capability_id, None)

    async def capability_versions(self, capability_id: str) -> list[Capability]:
        return list(self.capabilities.get(self._resolve(capability_id), []))

    async def sites(self) -> list[str]:
        return sorted({c.site for c in self._latest()} | set(self.profiles))

    async def pinned_name(self, site: str, label: str) -> str | None:
        return self.mappings.get((site, label))

    async def pin_name(self, site: str, label: str, canonical: str) -> str:
        return self.mappings.setdefault((site, label), canonical)

    async def get_profile(self, site: str) -> SiteProfile | None:
        return self.profiles.get(site)

    async def put_profile(self, profile: SiteProfile) -> None:
        self.profiles[profile.site] = profile

    async def put_task(self, task: TaskRecord) -> None:
        self.tasks[task.id] = task

    async def get_task(self, task_id: str) -> TaskRecord | None:
        return self.tasks.get(task_id)

    async def put_node(self, task_id: str, node: TaskNode) -> None:
        self.nodes[node.id] = (task_id, node)

    async def get_node(self, node_id: str) -> TaskNode | None:
        found = self.nodes.get(node_id)
        return found[1] if found else None

    async def task_nodes(self, task_id: str) -> list[TaskNode]:
        return [node for task, node in self.nodes.values() if task == task_id]

    async def append_evidence(self, task_id: str, evidence: Evidence) -> None:
        refuse_secrets(evidence.to_dict())
        if evidence.id in self.evidence:
            raise ValueError(f"evidence {evidence.id} already recorded (append only)")
        self.evidence[evidence.id] = (task_id, evidence)

    async def get_evidence(self, evidence_id: str) -> Evidence | None:
        found = self.evidence.get(evidence_id)
        return found[1] if found else None

    async def evidence_for_task(self, task_id: str, *, node: str | None = None) -> list[Evidence]:
        return [e for t, e in self.evidence.values() if t == task_id and (node is None or e.node == node)]

    async def put_effect(self, task_id: str, entry: EffectEntry) -> None:
        self.ledger[entry.intent_id] = (task_id, entry)

    async def effects(self, task_id: str) -> list[EffectEntry]:
        return [e for t, e in self.ledger.values() if t == task_id]

    async def effect_by_intent(self, intent_id: str) -> EffectEntry | None:
        found = self.ledger.get(intent_id)
        return found[1] if found else None

    async def effects_for_operation(self, operation: OperationKey, *, since: datetime) -> list[EffectEntry]:
        return [e for _, e in self.ledger.values() if e.operation == operation and e.at >= since]

    async def put_constraints(self, task_id: str, ledger: ConstraintLedger) -> None:
        refuse_secrets(ledger.to_dict())
        self.ledgers[task_id] = ledger

    async def constraints(self, task_id: str) -> ConstraintLedger:
        return self.ledgers.get(task_id, ConstraintLedger())

    async def save_checkpoint(self, checkpoint: Checkpoint) -> None:
        self.checkpoints[checkpoint.task] = checkpoint

    async def latest_checkpoint(self, task_id: str) -> Checkpoint | None:
        return self.checkpoints.get(task_id)

    async def put_pause(self, record: PauseRecord) -> None:
        self.pauses[record.id] = record

    async def get_pause(self, pause_id: str) -> PauseRecord | None:
        return self.pauses.get(pause_id)

    async def update_pause(self, record: PauseRecord, *, expected_version: int) -> bool:
        current = self.pauses.get(record.id)
        if current is None or current.version != expected_version:
            return False
        self.pauses[record.id] = record
        return True

    async def open_pauses(self, task_id: str | None = None) -> list[PauseRecord]:
        return [p for p in self.pauses.values()
                if p.id not in self.consumed and (task_id is None or p.task == task_id)]

    async def consume_pause(self, pause_id: str) -> bool:
        if pause_id not in self.pauses or pause_id in self.consumed:
            return False
        self.consumed.add(pause_id)
        return True

    async def close_pause(self, pause_id: str) -> bool:
        return await self.consume_pause(pause_id)

    async def put_result(self, task_id: str, result: RunResult) -> None:
        self.results[task_id] = result

    async def get_result(self, task_id: str) -> RunResult | None:
        return self.results.get(task_id)

    async def put_rows(self, site: str, account_id: str | None, rows: Sequence[Mapping[str, TimedValue]]) -> None:
        for row in rows:
            refuse_secrets({k: v.to_dict() for k, v in row.items()})
            self.rows.append((site, account_id, dict(row)))


    async def put_caller(self, caller: Caller, grant: Grant, *, token_hash: str) -> None:
        self.callers[token_hash] = (caller, grant)

    async def find_caller(self, token_hash: str) -> tuple[Caller, Grant] | None:
        return self.callers.get(token_hash)

    async def list_callers(self) -> list[tuple[Caller, Grant]]:
        return list(self.callers.values())

    async def revoke_caller(self, caller_id: str) -> None:
        self.callers = {k: v for k, v in self.callers.items() if v[0].caller_id != caller_id}

    async def put_server(self, server: AdmittedServer) -> None:
        self.servers[server.id] = server

    async def get_server(self, server_id: str) -> AdmittedServer | None:
        return self.servers.get(server_id)

    async def list_servers(self) -> list[AdmittedServer]:
        return list(self.servers.values())


class MemoryKernel:
    """Task and node states driven by the schema's tables; rejections are logged."""

    def __init__(self) -> None:
        self.states: dict[tuple[KernelUnit, str], str] = {}
        self.rejected: list[IllegalTransition] = []

    def _apply(self, unit: KernelUnit, unit_id: str, start: str, event: str, to: str | None) -> str:
        current = self.states.get((unit, unit_id), start)
        try:
            after = next_state(unit, current, event, to)
        except IllegalTransition as error:
            self.rejected.append(error)
            raise
        self.states[(unit, unit_id)] = after
        return after

    async def apply_task(self, task_id: str, event: str, *, to: TaskState | None = None) -> TaskState:
        return TaskState(self._apply(KernelUnit.TASK, task_id, TaskState.CREATED, event, to))

    async def apply_node(self, task_id: str, node_id: str, event: str, *, to: NodeStatus | None = None) -> NodeStatus:
        return NodeStatus(self._apply(KernelUnit.NODE, node_id, NodeStatus.PENDING, event, to))

    async def state_of(self, unit: KernelUnit, unit_id: str) -> str | None:
        return self.states.get((unit, unit_id))


class MemoryLeases:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.held: dict[AccountRef, AccountLease] = {}

    async def holder(self, account: AccountRef) -> AccountLease | None:
        lease = self.held.get(account)
        if lease is not None and lease.expires_at <= self.clock.now():
            del self.held[account]
            return None
        return lease

    async def try_acquire(self, account: AccountRef, task_id: str, *, attended: bool) -> AccountLease | None:
        lease = await self.holder(account)
        if lease is not None and lease.task != task_id and not (lease.suspended and attended):
            return None
        now = self.clock.now()
        new = AccountLease(account=account, task=task_id, attended=attended, acquired_at=now, renewed_at=now,
                           expires_at=now + timedelta(seconds=constants.LEASE_TTL_S))
        self.held[account] = new
        return new

    async def renew(self, account: AccountRef, task_id: str) -> AccountLease:
        lease = await self.holder(account)
        if lease is None or lease.task != task_id:
            raise IllegalTransition(KernelUnit.LEASE, LeaseState.FREE, "renew")
        now = self.clock.now()
        lease = lease.evolve(renewed_at=now, expires_at=now + timedelta(seconds=constants.LEASE_TTL_S))
        self.held[account] = lease
        return lease

    async def release(self, account: AccountRef, task_id: str) -> None:
        lease = await self.holder(account)
        if lease is None or lease.task != task_id:
            raise IllegalTransition(KernelUnit.LEASE, LeaseState.FREE, "release")
        del self.held[account]

    async def suspend(self, task_id: str) -> None:
        hold = self.clock.now() + timedelta(seconds=constants.LEASE_SUSPENDED_HOLD_S)
        for account, lease in list(self.held.items()):
            if lease.task == task_id:
                self.held[account] = lease.evolve(suspended=True, expires_at=hold)


class MemoryRateLimiter:
    """One request a second per site for agents, four for the person's session."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self._next: dict[tuple[str, IdentityMode], float] = {}
        self._slowed_until: dict[tuple[str, IdentityMode], float] = {}
        self.waits: list[tuple[str, float]] = []

    def _interval(self, key: tuple[str, IdentityMode]) -> float:
        rate = constants.AGENT_REQUESTS_PER_S if key[1] is IdentityMode.AGENT else constants.PERSON_REQUESTS_PER_S
        if self._slowed_until.get(key, 0.0) > self.clock.monotonic():
            rate /= 2
        return 1.0 / rate

    async def acquire(self, site: str, identity: IdentityMode, *, page_load: bool = False) -> float:
        key = (site, identity)
        wait = max(0.0, self._next.get(key, 0.0) - self.clock.monotonic())
        if wait:
            await self.clock.sleep(wait)
        self._next[key] = self.clock.monotonic() + self._interval(key)
        self.waits.append((site, wait))
        return wait

    def penalize(self, site: str, identity: IdentityMode, retry_after_s: float | None = None) -> float:
        key = (site, identity)
        retry = constants.RATE_RETRY_DEFAULT_S if retry_after_s is None else retry_after_s
        self._slowed_until[key] = self.clock.monotonic() + constants.RATE_LIMIT_HALVING_S
        self._next[key] = max(self._next.get(key, 0.0), self.clock.monotonic() + retry)
        return retry
