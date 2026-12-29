"""What every rung shares: the collaborators, the safety check, the write ledger and recording.

Why in one place: a rule enforced by only some rungs is not a rule. Each act is
checked against the plan's policy, a state change is ledgered before it is sent
and never sent twice, and every value read is stamped and recorded the same way.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from pydantic import SecretStr

from ..ports import (ActRequest, BoundArg, Clock, Egress, ExecutionContext, ExpectedRequest, IdSource,
                     LedgerStore, ModelProvider, PolicyDecision, RateLimiter, RequestGate, SafetyPolicy,
                     SecretVault, ServerStore, CommandStore, SideEffectClassifier, ValueProvenance, Verifier)
from ..schema import (Capability, CheckOutcome, DescriptorState, EffectEntry, EffectState, Evidence, FreshnessClass, Observation, OfferLevel, Rung, SideEffect, SourceRef, TimedValue, Validator,
                      canonical_json, jsonable, normalize_origin, origin_of, site_key)
from .evidence import Recorder, action_summary, chunk_rows, fit_json
from .failures import Ladders
from .lessons import Lessons
from .types import (CallMeter, CredentialProvider, ExecutorOptions, McpCaller, OriginProvider, SessionFetcher)
from .values import Shaped, stamp

__all__ = ["Call", "Commit", "Services", "body_leaves", "is_validated", "refusal"]

logger = logging.getLogger("hydra_aci.core.execute")


@dataclass(frozen=True)
class Recipe:
    """How the values of one evidence record were read, so they can be read again (§15.8)."""

    capability: Capability
    args: Mapping[str, BoundArg]
    pages: int | None
    cells: Mapping[str, tuple[str | None, str]]  # value name -> (row key or None, field)


class RecipeBook:
    """The last recipes, oldest dropped first."""

    def __init__(self, limit: int = 5_000) -> None:
        self.limit = limit
        self._entries: OrderedDict[str, Recipe] = OrderedDict()

    def put(self, evidence_id: str, recipe: Recipe) -> None:
        self._entries[evidence_id] = recipe
        while len(self._entries) > self.limit:
            self._entries.popitem(last=False)

    def get(self, evidence_id: str) -> Recipe | None:
        return self._entries.get(evidence_id)


@dataclass
class Services:
    """The executor's collaborators (ports; optional ones refuse or drop a rung when absent)."""

    egress: Egress
    safety: SafetyPolicy
    classifier: SideEffectClassifier
    clock: Clock
    ids: IdSource
    recorder: Recorder
    verifier: Verifier
    lessons: Lessons
    options: ExecutorOptions = field(default_factory=ExecutorOptions)
    ladders: Ladders = field(default_factory=Ladders)
    recipes: RecipeBook = field(default_factory=RecipeBook)
    store: CommandStore | None = None
    ledger: LedgerStore | None = None
    servers: ServerStore | None = None
    vault: SecretVault | None = None
    mcp: McpCaller | None = None
    session: SessionFetcher | None = None
    credentials: CredentialProvider | None = None
    origins: OriginProvider | None = None
    meter: CallMeter | None = None
    model: ModelProvider | None = None
    limiter: RateLimiter | None = None
    gate: RequestGate | None = None


def is_validated(capability: Capability, now: datetime) -> bool:
    record = capability.validation
    return (record.state in (DescriptorState.VALIDATED, DescriptorState.ADMITTED)
            and record.offer_level(now) is OfferLevel.VALIDATED)


@dataclass
class Call:
    """One command being run."""

    context: ExecutionContext
    capability: Capability
    args: dict[str, BoundArg]  # the command's parameters only
    pages: int | None  # pages to walk; None: only the first
    validated: bool
    deadline: float  # monotonic: the node's wall time
    depth: int = 0

    def values(self) -> dict[str, Any]:
        """Plain values by parameter (secrets are released separately, at the field)."""

        return {name: jsonable(arg.value) for name, arg in self.args.items()
                if arg.handle is None and arg.value is not None}

    def remaining(self, clock: Clock) -> float:
        return max(0.0, self.deadline - clock.monotonic())

    def timeout(self, clock: Clock, cap: float | None = None) -> float:
        cap = self.context.budget.step_seconds if cap is None else cap
        return max(0.001, min(cap, self.remaining(clock)))

    @property
    def site(self) -> str:
        return self.capability.site

    @property
    def rung(self) -> Rung:
        return self.capability.rung


@dataclass
class StepCall:
    """A plan's own human step: no command, so it is never validated and never writes unasked."""

    context: ExecutionContext
    args: dict[str, BoundArg]
    deadline: float  # monotonic
    site: str
    rung: Rung = Rung.L1
    validated: bool = False

    def remaining(self, clock: Clock) -> float:
        return max(0.0, self.deadline - clock.monotonic())

    def timeout(self, clock: Clock, cap: float | None = None) -> float:
        cap = self.context.budget.step_seconds if cap is None else cap
        return max(0.001, min(cap, self.remaining(clock)))


def step_args(step_value: Any, args: Mapping[str, BoundArg]) -> dict[str, BoundArg]:
    """The one argument a human step refers to."""

    name = getattr(step_value, "key", None) or getattr(step_value, "name", None)
    return {name: args[name]} if isinstance(name, str) and name in args else {}


def _default_origins(capability: Capability, target: str | None) -> frozenset[str]:
    """The command's own origins, plus the target when it is on the command's site."""

    found = set(capability.request_origins())
    for origin in capability.provenance.origins:
        try:
            found.add(normalize_origin(origin))
        except ValueError:
            continue
    if target is not None:
        try:
            if site_key(target) == capability.site:
                found.add(target)
        except ValueError:
            pass
    return frozenset(found)


def check_act(services: Services, context: ExecutionContext, *, side_effect: SideEffect, target: str | None,
              capability: Capability | None, args: Mapping[str, BoundArg], validated: bool,
              also: frozenset[str] = frozenset()) -> PolicyDecision:
    """Ask the safety policy about one act: class, target origin and every value's source.

    ``also`` adds read origins the site's own manifest declares (a UCP endpoint).
    """

    origin = None
    if target:
        try:
            origin = origin_of(target)
        except ValueError:
            return PolicyDecision("refuse", "the target origin cannot be read")
    sets = services.origins.origins(context.task_id) if services.origins is not None else None
    if sets is None:
        own = (_default_origins(capability, origin) if capability is not None
               else frozenset([origin] if origin else []))
        read, write = own | also, own
    else:
        read, write = sets
    values = tuple(ValueProvenance(name=name, source=arg.source, evidence=arg.evidence) for name, arg in args.items())
    return services.safety.check_act(ActRequest(
        task_id=context.task_id, side_effect=side_effect, target_origin=origin, asked_by=context.asked_by,
        capability_id=capability.id if capability is not None else None, values=values, validated=validated,
        read_origins=read, write_origins=write))


def refusal(decision: PolicyDecision) -> str:
    """Why the policy did not let an act through, in a sentence for the result."""

    if decision.outcome == "pause":
        reason = decision.pause.value if decision.pause is not None else "confirmation"
        return f"needs the person ({reason}): {decision.reason}; a write runs through the write protocol"
    return f"refused: {decision.reason}"


def body_leaves(data: Any, path: str = "$") -> dict[str, Any]:
    """Every field of a request body by JSON path, so a gate can require exactly these."""

    if isinstance(data, Mapping) and data:
        out: dict[str, Any] = {}
        for key, value in data.items():
            key = str(key)
            child = f"{path}.{key}" if re.fullmatch(r"[\w-]+", key) else \
                path + "['" + key.replace("\\", "\\\\").replace("'", "\\'") + "']"
            out.update(body_leaves(value, child))
        return out
    if isinstance(data, (list, tuple)) and data:
        out = {}
        for index, value in enumerate(data):
            out.update(body_leaves(value, f"{path}[{index}]"))
        return out
    return {} if data is None and path == "$" else {path: data}


def arm_write(services: Services, context: ExecutionContext, intent_id: str, *, method: str, url: str,
              data: Any) -> RequestGate | None:
    """Arm the gate for exactly this request and nothing else; None when there is no gate."""

    gate = context.gate or services.gate
    if gate is not None:
        gate.expect(intent_id, [ExpectedRequest(method=method, url_pattern=url, body_fields=body_leaves(data))])
    return gate


def arm_read(services: Services, context: ExecutionContext, read_id: str, *, url: str, data: Any) -> RequestGate | None:
    """A validated read that posts (a search form, a GraphQL query) sends exactly its body."""

    gate = context.gate or services.gate
    if gate is not None:
        from ..safety import ReadRequest

        gate.expect(read_id, [ReadRequest(method="POST", url_pattern=url, body_fields=body_leaves(data))])
    return gate


class Commit:
    """One write the policy lets run without a pause: ledgered first, sent at most once.

    The intent is the task, the command and the bound values, so a retry, a
    re-plan or a resumed task finds the earlier send instead of repeating it.
    """

    def __init__(self, services: Services, call: Call) -> None:
        self.services = services
        self.call = call
        bound = {name: arg.handle or jsonable(arg.value) for name, arg in sorted(call.args.items())}
        digest = hashlib.sha256(canonical_json([call.context.task_id, call.capability.id, bound])).hexdigest()
        self.intent_id = f"intent_{digest[:32]}"

    async def prior(self) -> EffectEntry | None:
        assert self.services.ledger is not None
        return await self.services.ledger.effect_by_intent(self.intent_id)

    async def put(self, state: EffectState, read_back: str | None = None) -> None:
        """Write the ledger entry; raises when the store refuses (then nothing may be sent)."""

        assert self.services.ledger is not None
        capability = self.call.capability
        await self.services.ledger.put_effect(self.call.context.task_id, EffectEntry(
            site=capability.site, intent_id=self.intent_id, operation=capability.op_key,
            at=self.services.clock.now(), state=state, read_back=read_back, cannot_undo=True))


async def release(services: Services, handle: str, *, url: str, purpose: str) -> SecretStr:
    if services.vault is None:
        raise LookupError(f"no vault to release {handle}")
    return await services.vault.release(handle, domain=urlsplit(url).hostname or "", purpose=purpose)


async def record_shaped(services: Services, context: ExecutionContext, shaped: Shaped, *, command: Capability,
                        rung: Rung, verb: str, description: str, args: Mapping[str, BoundArg], source: SourceRef,
                        check: CheckOutcome, read_at: datetime, validator: Validator | None, status: int | None = None,
                        fields: Sequence[str] = (), at: datetime | None = None, first_row: int = 0,
                        pages: int | None = None,
                        ) -> tuple[dict[str, TimedValue], list[dict[str, TimedValue]], list[Evidence]]:
    """Record a response and stamp every value in it with its read time and record."""

    capability = command.id
    rows_data = shaped.row_data()
    slices = chunk_rows(rows_data) or [(0, 0)]
    leaf = "rows"
    if shaped.items_path and shaped.items_path != "$":
        leaf = shaped.items_path.rsplit(".", 1)[-1].strip("[]'\"") or "rows"
    values: dict[str, TimedValue] = {}
    rows: list[dict[str, TimedValue]] = []
    records: list[Evidence] = []
    action = action_summary(verb, description, args)
    for number, (start, stop) in enumerate(slices):
        cells = list(shaped.scalars if number == 0 else ())
        cells += [c for row in shaped.rows[start:stop] for c in row]
        cls = _shortest(c.cls for c in cells)
        payload: dict[str, Any] = {"values": shaped.scalar_data()} if number == 0 else {}
        if shaped.rows:
            payload |= {"rows": rows_data[start:stop], "first_row": first_row + start}
        evidence = await services.recorder.record(
            context, rung=rung, capability=capability, action=action, source=source, check=check, read_at=read_at,
            cls=cls, validator=validator, at=at,
            observed=Observation(kind="response" if status is not None else "value", value=fit_json(payload),
                                 status=status, fields=tuple(fields)[:200]))
        records.append(evidence)
        held: dict[str, tuple[str | None, str]] = {}
        if number == 0:
            values = stamp(shaped.scalars, read_at=read_at, evidence=evidence.id, validator=validator)
            held = {name: (None, name) for name in values}
        for index in range(start, stop):
            prefix = f"{leaf}[{first_row + index}]."
            row = stamp(shaped.rows[index], read_at=read_at, evidence=evidence.id, validator=validator, prefix=prefix)
            rows.append(row)
            held |= {f"{prefix}{name}": (shaped.keys[index], name) for name in row}
        if not command.side_effect.is_write:
            services.recipes.put(evidence.id, Recipe(capability=command, args=dict(args), pages=pages, cells=held))
    return values, rows, records


def _shortest(classes: Any) -> FreshnessClass:
    """The class with the shortest window among the values one record holds."""

    from ..schema import freshness_window

    found = list(classes)
    return min(found, key=freshness_window) if found else FreshnessClass.BALANCE_STATUS
