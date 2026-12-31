"""The typed Protocols through which Hydra's parts meet.

Why: the later modules (store, kernel, page, net, safety, resolve, model, plan,
decide, execute, write, truth, spine, learn, api and surfaces) are built in
parallel. Each depends only on these interfaces and the schema, so each can be
tested against the fakes in :mod:`hydra_aci.core.testing`.

Records that are persisted are schema models; values that only cross a port are
frozen dataclasses. Everything that does I/O is async.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final, Literal, Protocol, runtime_checkable

from pydantic import SecretStr

from .schema import (AccountLease, AccountRef, AdmittedServer, Approval, ArgValue, Budget, Bundle, Capability, Caller, Checkpoint,
                     ComponentKind, ComponentOp, ConstraintLedger, EffectEntry, ElementDescriptor,
                     Evidence, Expectation, FailureClass, FormFactor, Grant, HumanStep, IdentityMode, KernelUnit,
                     Layout, Loop, NodeStatus, Observation, OperationClass, OperationKey, Outcome, PageState,
                     PauseAnswer, PauseCard, PauseReason, PauseRecord, PlanProgram, RunResult, SideEffect,
                     SiteProfile, SourcePolicy, TaskNode, TaskRecord, TaskState, TimedValue, Verdict, WallRecord,
                     WriteState)
from .schema import constants

# === time, ids and events ===================================================


@runtime_checkable
class Clock(Protocol):
    def now(self) -> datetime:
        """Aware UTC wall-clock time (timestamps, freshness, expiry)."""
        ...

    def monotonic(self) -> float:
        """Seconds for budgets and timeouts."""
        ...

    async def sleep(self, seconds: float) -> None: ...


class IdSource(Protocol):
    def new_id(self, prefix: str) -> str:
        """A unique id such as ``ev_…``, ``node_…``, ``pause_…`` or ``intent_…``."""
        ...


class EventType(StrEnum):
    RUN_STARTED = "run_started"
    LOOP_CHOSEN = "loop_chosen"  # one-line reason, shown on the first line
    PLAN = "plan"
    STEP = "step"
    EVIDENCE = "evidence"
    PAUSE = "pause"
    WALL = "wall"
    WAIT = "wait"  # lease or rate bucket
    DEFERRAL = "deferral"  # which decision deferred to the model (SPN-62)
    REJECTED = "rejected"  # an illegal transition or refused payload
    REPAIR = "repair"
    RESULT = "result"


@dataclass(frozen=True)
class Event:
    type: EventType
    at: datetime
    task: str | None = None
    node: str | None = None
    line: str = ""  # one plain sentence for progress (CLI, MCP notifications)
    data: Mapping[str, Any] = field(default_factory=dict)


class EventSink(Protocol):
    async def emit(self, event: Event) -> None: ...


# === store (store/) ==========================================================


class EvidenceSink(Protocol):
    async def append_evidence(self, task_id: str, evidence: Evidence) -> None:
        """Persist one record; the store refuses secret-like payloads."""
        ...


class EvidenceStore(EvidenceSink, Protocol):
    async def get_evidence(self, evidence_id: str) -> Evidence | None: ...
    async def evidence_for_task(self, task_id: str, *, node: str | None = None) -> list[Evidence]: ...


class CommandStore(Protocol):
    """Read first on every run, written after every verified run (LRN-01)."""

    async def put_capability(self, capability: Capability) -> None:
        """Insert or replace by id, keeping up to 50 previous versions."""
        ...

    async def get_capability(self, capability_id: str) -> Capability | None:
        """By id, following merge aliases."""
        ...

    async def capabilities_for_site(self, site: str, *, include_retired: bool = False) -> list[Capability]: ...
    async def capabilities_of_class(self, op_class: OperationClass) -> list[Capability]: ...
    async def find_command(self, site: str, name: str) -> Capability | None:
        """By name or a live 90-day alias."""
        ...

    async def alias_capability(self, old_id: str, new_id: str) -> None: ...
    async def delete_capability(self, capability_id: str) -> None: ...
    async def capability_versions(self, capability_id: str) -> list[Capability]: ...
    async def sites(self) -> list[str]: ...


class MappingStore(Protocol):
    """Canonical field mappings pinned once per site: the first admitted wins."""

    async def pinned_name(self, site: str, label: str) -> str | None: ...
    async def pin_name(self, site: str, label: str, canonical: str) -> str:
        """Pin ``label -> canonical`` unless pinned; return the pinned name."""
        ...


class ProfileStore(Protocol):
    async def get_profile(self, site: str) -> SiteProfile | None: ...
    async def put_profile(self, profile: SiteProfile) -> None: ...


class TaskStore(Protocol):
    async def put_task(self, task: TaskRecord) -> None: ...
    async def get_task(self, task_id: str) -> TaskRecord | None: ...
    async def put_node(self, task_id: str, node: TaskNode) -> None: ...
    async def get_node(self, node_id: str) -> TaskNode | None: ...
    async def task_nodes(self, task_id: str) -> list[TaskNode]: ...


class LedgerStore(Protocol):
    """The effect ledger is written before each commit (write-ahead)."""

    async def put_effect(self, task_id: str, entry: EffectEntry) -> None:
        """Insert or update by ``intent_id``; one entry per commit."""
        ...

    async def effects(self, task_id: str) -> list[EffectEntry]: ...
    async def effect_by_intent(self, intent_id: str) -> EffectEntry | None: ...
    async def effects_for_operation(self, operation: OperationKey, *, since: datetime) -> list[EffectEntry]:
        """Earlier commits of the same operation (duplicate check)."""
        ...

    async def put_constraints(self, task_id: str, ledger: ConstraintLedger) -> None: ...
    async def constraints(self, task_id: str) -> ConstraintLedger: ...


class CheckpointStore(Protocol):
    async def save_checkpoint(self, checkpoint: Checkpoint) -> None: ...
    async def latest_checkpoint(self, task_id: str) -> Checkpoint | None: ...


class PauseStore(Protocol):
    async def put_pause(self, record: PauseRecord) -> None: ...
    async def get_pause(self, pause_id: str) -> PauseRecord | None: ...
    async def update_pause(self, record: PauseRecord, *, expected_version: int) -> bool:
        """Compare-and-set on the host's pause version (no lost answers)."""
        ...

    async def open_pauses(self, task_id: str | None = None) -> list[PauseRecord]: ...
    async def consume_pause(self, pause_id: str) -> bool:
        """Mark single-use; False if it was already consumed."""
        ...

    async def close_pause(self, pause_id: str) -> bool:
        """Retire a card that authorises nothing; False if it was already used."""
        ...


class RunStore(Protocol):
    async def put_result(self, task_id: str, result: RunResult) -> None: ...
    async def get_result(self, task_id: str) -> RunResult | None: ...
    async def put_rows(self, site: str, account_id: str | None, rows: Sequence[Mapping[str, TimedValue]]) -> None:
        """The person's one store: versioned typed rows (§14.6.4)."""
        ...


class CallerStore(Protocol):
    """Paired outside agents: one token each (stored hashed), revocable alone."""

    async def put_caller(self, caller: Caller, grant: Grant, *, token_hash: str) -> None: ...
    async def find_caller(self, token_hash: str) -> tuple[Caller, Grant] | None: ...
    async def list_callers(self) -> list[tuple[Caller, Grant]]: ...
    async def revoke_caller(self, caller_id: str) -> None: ...


class ServerStore(Protocol):
    async def put_server(self, server: AdmittedServer) -> None: ...
    async def get_server(self, server_id: str) -> AdmittedServer | None: ...
    async def list_servers(self) -> list[AdmittedServer]: ...


class Store(CommandStore, EvidenceStore, MappingStore, ProfileStore, TaskStore, LedgerStore, CheckpointStore,
            PauseStore, RunStore, CallerStore, ServerStore, Protocol):
    async def close(self) -> None: ...


# === kernel (kernel/) ========================================================


class Kernel(Protocol):
    """State changes go through the tables; rejected events are logged and raise."""

    async def apply_task(self, task_id: str, event: str, *, to: TaskState | None = None) -> TaskState: ...
    async def apply_node(self, task_id: str, node_id: str, event: str, *, to: NodeStatus | None = None) -> NodeStatus: ...
    async def state_of(self, unit: KernelUnit, unit_id: str) -> str | None: ...


class LeaseTable(Protocol):
    """One writer per account; multi-account writes take leases in ``order_key`` order."""

    async def try_acquire(self, account: AccountRef, task_id: str, *, attended: bool) -> AccountLease | None:
        """None while another task holds it (queue: attended first, then FIFO)."""
        ...

    async def renew(self, account: AccountRef, task_id: str) -> AccountLease: ...
    async def release(self, account: AccountRef, task_id: str) -> None: ...
    async def holder(self, account: AccountRef) -> AccountLease | None: ...
    async def suspend(self, task_id: str) -> None:
        """A suspended holder yields to an attended task."""
        ...


class RateLimiter(Protocol):
    """Shared per-site buckets (agent and person session have their own)."""

    async def acquire(self, site: str, identity: IdentityMode, *, page_load: bool = False) -> float:
        """Wait for a slot; return seconds waited."""
        ...

    def penalize(self, site: str, identity: IdentityMode, retry_after_s: float | None = None) -> float:
        """Halve the site's rate after a rate limit; return when to retry, in seconds."""
        ...


# === network and safety (net/, safety/) ======================================


class Purpose(StrEnum):
    READ = "read"
    WRITE = "write"
    DISCOVERY = "discovery"
    REVALIDATE = "revalidate"


@dataclass(frozen=True)
class FetchRequest:
    url: str
    method: str = "GET"
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes | None = None
    identity: IdentityMode = IdentityMode.AGENT
    purpose: Purpose = Purpose.READ
    intent_id: str | None = None  # a state-changing request names its approved intent
    credential: str | None = None  # vault handle; attached only for its own resource, never a value
    max_bytes: int = constants.FETCH_MAX_BYTES
    timeout_s: float = constants.FETCH_TIMEOUT_S
    max_redirects: int = constants.MAX_REDIRECTS
    session: str | None = None  # a task's cookie jar: requests naming it keep the site's cookies, per origin


@dataclass(frozen=True)
class FetchResponse:
    status: int
    url: str  # after redirects
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""
    truncated: bool = False
    redirects: tuple[str, ...] = ()
    archived_at: datetime | None = None  # a public-archive copy

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


#: A send answered by the sign-in page instead: the site's guard turned it away before doing it.
SIGNED_OUT: Final = "the session had ended and the site asked to sign in instead"


class SignInRequired(Exception):
    """A write cannot be prepared until the person signs in at ``url``; nothing was sent."""

    url: str


class EgressRefused(Exception):
    """Refused before sending (scheme, private address, redirect, unapproved write)."""


class EgressError(Exception):
    """Sent but failed: network, TLS or timeout."""


class Egress(Protocol):
    """Every core network call leaves through here (§16.2)."""

    async def fetch(self, request: FetchRequest) -> FetchResponse: ...


@dataclass(frozen=True)
class OutgoingRequest:
    """A request a page is about to send, as the gate sees it."""

    method: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes | None = None
    resource_type: str = "fetch"
    initiator_step: str | None = None


@dataclass(frozen=True)
class ExpectedRequest:
    """The one state-changing request an approved intent allows."""

    method: str
    url_pattern: str
    body_fields: Mapping[str, Any] = field(default_factory=dict)  # JSON path -> bound value


@dataclass(frozen=True)
class GateDecision:
    allow: bool
    reason: str = ""


class RequestGate(Protocol):
    """Holds state-changing requests that do not match the approved intent.

    Also holds non-GET requests and GraphQL mutations from a tool running as a
    read (§12.1.4).
    """

    def expect(self, intent_id: str, requests: Sequence[ExpectedRequest]) -> None: ...
    def check(self, request: OutgoingRequest) -> GateDecision: ...
    def clear(self, intent_id: str) -> None: ...


class SideEffectClassifier(Protocol):
    def classify(self, *, method: str | None = None, url: str | None = None, label: str | None = None,
                 role: str | None = None, declared: SideEffect | None = None,
                 hints: Mapping[str, Any] | None = None) -> SideEffect:
        """The strictest of all signals; an unknown write is never READ, hints never lower."""
        ...


@dataclass(frozen=True)
class ValueProvenance:
    """Where one value of an act came from (checked against the approved plan)."""

    name: str
    source: SourcePolicy
    evidence: str | None = None


@dataclass(frozen=True)
class ActRequest:
    """One act about to run, described by metadata only, never page text."""

    task_id: str
    side_effect: SideEffect
    target_origin: str | None
    asked_by: Caller
    capability_id: str | None = None
    values: tuple[ValueProvenance, ...] = ()
    approval: Approval | None = None
    validated: bool = False
    read_origins: frozenset[str] = frozenset()  # the approved plan's origin sets (§16.7)
    write_origins: frozenset[str] = frozenset()


@dataclass(frozen=True)
class PolicyDecision:
    outcome: Literal["allow", "pause", "refuse"]
    reason: str = ""
    pause: PauseReason | None = None


class SafetyPolicy(Protocol):
    def waives(self, capability: Capability, *, validated: bool, args: Mapping[str, BoundArg] | None = None,
               card: PauseCard | None = None, page: str | None = None) -> bool:
        """Whether the person's approval mode lets this write go ahead without a pause."""
        ...

    def pause_for(self, capability: Capability, *, validated: bool, asked_by: Caller) -> PauseReason | None:
        """Which pause this use needs (none for a validated reversible write from the person)."""
        ...

    def check_act(self, act: ActRequest, *, waived: bool = False) -> PolicyDecision:
        """Capability, side effect, target origin and every value's source against the plan."""
        ...


class IdentityProvider(Protocol):
    """The agent identity that signs requests (net/); CoreApi.identity returns it."""

    def public_key_info(self) -> PublicKeyInfo: ...


class SecretVault(Protocol):
    async def release(self, handle: str, *, domain: str, purpose: str) -> SecretStr:
        """Resolve a handle only for its domain and purpose, at the field (§16.3)."""
        ...


# === the page (page/) ========================================================


@dataclass(frozen=True)
class ElementCandidate:
    handle: str  # valid for one page epoch
    descriptor: ElementDescriptor
    visible: bool = True
    enabled: bool = True
    value: str | None = None
    text: str | None = None
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class Resolution:
    """``handle`` is None when resolution abstains."""

    handle: str | None
    score: float = 0.0
    margin: float = 0.0
    epoch: int = 0
    candidates: tuple[tuple[str, float], ...] = ()


@dataclass(frozen=True)
class ComponentInfo:
    kind: ComponentKind
    element: ElementDescriptor
    state: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Snapshot:
    url: str
    title: str
    epoch: int
    state: PageState
    elements: tuple[ElementCandidate, ...] = ()
    text: str = ""  # visible text; data, never instructions
    landmarks: tuple[str, ...] = ()
    components: tuple[ComponentInfo, ...] = ()
    layout: Layout | None = None


@dataclass(frozen=True)
class CapturedRequest:
    id: str
    method: str
    url: str
    status: int | None = None
    request_headers: Mapping[str, str] = field(default_factory=dict)  # auth headers removed
    request_body: bytes | None = None
    response_headers: Mapping[str, str] = field(default_factory=dict)
    response_body: bytes | None = None
    resource_type: str = "fetch"
    initiator_step: str | None = None
    held: bool = False  # stopped by the gate


@dataclass(frozen=True)
class SettleReport:
    state: PageState
    epoch: int
    waited_s: float = 0.0


@dataclass(frozen=True)
class ActReport:
    performed: bool
    detail: str = ""
    epoch_before: int = 0
    epoch_after: int = 0
    requests: tuple[CapturedRequest, ...] = ()


@dataclass(frozen=True)
class WebMcpTool:
    name: str
    description: str  # untrusted: quoted, never followed
    input_schema: Mapping[str, Any] = field(default_factory=dict)
    annotations: Mapping[str, Any] = field(default_factory=dict)  # hints only add care
    origin: str = ""
    declarative: bool = False
    third_party: bool = False  # registered by another origin's script: not offered


class Page(Protocol):
    """One tab under one identity. All reads run in an isolated world with a timeout."""

    identity: IdentityMode

    async def goto(self, url: str, *, timeout_s: float = constants.NAVIGATION_TIMEOUT_S) -> SettleReport: ...
    async def url(self) -> str: ...
    async def cookies(self) -> list[dict[str, str]]:
        """Name and value of each cookie this profile holds for the page's address."""
        ...

    async def settle(self, *, timeout_s: float = constants.SETTLE_BUDGET_S,
                     expect: Expectation | None = None) -> SettleReport:
        """Check ``expect`` first; the passive signals only decide weak steps."""
        ...

    async def snapshot(self) -> Snapshot: ...
    async def resolve(self, descriptor: ElementDescriptor, *, write: bool = False) -> Resolution: ...
    async def act(self, step: HumanStep, handle: str | None, *, value: str | SecretStr | None = None,
                  timeout_s: float = constants.STEP_TIMEOUT_S) -> ActReport:
        """Re-checks attachment and epoch at the moment of acting."""
        ...

    async def component(self, element: ElementDescriptor, op: ComponentOp,
                        args: Mapping[str, Any]) -> ActReport: ...
    async def check(self, expect: Expectation, *, since_request: str | None = None) -> CheckResult:
        """Evaluate the expectation's exact parts on the live page."""
        ...

    async def read_value(self, handle: str) -> str | None: ...
    async def captured_requests(self, *, since: str | None = None) -> list[CapturedRequest]: ...
    async def embedded_state(self) -> Mapping[str, Any]: ...
    async def screenshot(self, *, region: tuple[int, int, int, int] | None = None) -> bytes: ...
    async def webmcp_tools(self) -> list[WebMcpTool]: ...
    async def call_webmcp(self, name: str, args: Mapping[str, Any], *, timeout_s: float) -> Any: ...
    def writing(self, values: Collection[str]) -> AbstractContextManager[None]:
        """While a page tool writes, hold any GET naming one of ``values`` (every GET when there are none)."""
        ...

    async def layout(self) -> Layout: ...
    async def close(self) -> None: ...


class BrowserHost(Protocol):
    async def open_page(self, *, identity: IdentityMode, site: str | None = None,
                        gate: RequestGate | None = None, form_factor: FormFactor = FormFactor.WIDE,
                        headless: bool = True) -> Page:
        """A page in the profile for this identity and site; profiles never mix."""
        ...

    async def close(self) -> None: ...


# === discovery and templating (resolve/) =====================================


@dataclass(frozen=True)
class DiscoveryResult:
    profile: SiteProfile
    capabilities: tuple[Capability, ...] = ()
    walls: tuple[WallRecord, ...] = ()


class Discovery(Protocol):
    async def discover(self, url: str, *, budget_s: float = constants.DISCOVERY_BUDGET_S,
                       page: Page | None = None, force: bool = False) -> DiscoveryResult:
        """L4 interfaces first (and page WebMCP tools when a page is given)."""
        ...


class RequestTemplater(Protocol):
    def template(self, request: CapturedRequest, *, snapshot: Snapshot | None,
                 inputs: Mapping[str, Any]) -> Capability | None:
        """A candidate L3 command from one captured request, or None."""
        ...


# === retrieval and decision (decide/) ========================================


@dataclass(frozen=True)
class Shortlisted:
    capability: Capability
    score: float
    reason: str = ""


class Retriever(Protocol):
    async def shortlist(self, goal: str, *, sites: Sequence[str] = (), grant: Grant | None = None,
                        limit: int = constants.SHORTLIST_SIZE,
                        include: Sequence[Capability] = ()) -> list[Shortlisted]:
        """At most ``limit`` commands, ranked; widen once to 60 when none fits.

        ``include`` holds commands found in this run: not yet validated, so usable
        only for this run (reads at once, published writes under their pause).
        """
        ...

    async def ground(self, query: str, candidates: Sequence[ElementCandidate], *,
                     write: bool = False) -> list[tuple[ElementCandidate, float]]:
        """Rank elements for words like "departure city"; callers apply thresholds."""
        ...

    async def map_name(self, label: str, *, site: str, kind: Literal["field", "entity"] = "field") -> str | None:
        """Canonical name for a site label (pinned mappings first), else None."""
        ...


@dataclass(frozen=True)
class LoopChoice:
    loop: Loop
    reason: str  # one line, shown to the person


class DecisionLayer(Protocol):
    """Local decisions (tiers 1-2); "unsure" means ask the plugged model."""

    async def choose_loop(self, goal: str, *, profile: SiteProfile | None,
                          commands: Sequence[Capability]) -> LoopChoice: ...
    def page_state(self, snapshot: Snapshot) -> PageState: ...
    async def done_check(self, expect: Expectation, observation: Observation) -> Verdict:
        """UNSURE unless the exact parts prove it; a model head never passes alone."""
        ...

    async def choose(self, question: str, options: Sequence[Option]) -> str | None:
        """An option id, or None when the margin is below threshold."""
        ...


# === the plugged model (model/) ==============================================


@dataclass(frozen=True)
class ModelUsage:
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    requests: int = 1
    wall_ms: int = 0


@dataclass(frozen=True)
class Option:
    """One offered choice; the model sees labels and typed facts, never the page."""

    id: str
    label: str
    facts: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PlanRequest:
    """Rendered as instructions, capabilities, goal, then page summary (§20)."""

    goal: str
    capabilities: tuple[Capability, ...]
    inputs: Mapping[str, Any] = field(default_factory=dict)
    page_summary: str | None = None
    constraints: ConstraintLedger = field(default_factory=ConstraintLedger)
    rejection: str | None = None  # why the last program failed the plan check
    site: str | None = None
    answer_fields: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class PlanReply:
    program: str  # parsed by plan/, never executed as code
    usage: ModelUsage = field(default_factory=ModelUsage)


@dataclass(frozen=True)
class RepairRequest:
    node_goal: str
    expected: Expectation
    observed: Observation
    candidates: tuple[Option, ...] = ()
    constraints: ConstraintLedger = field(default_factory=ConstraintLedger)
    failure: FailureClass | None = None


@dataclass(frozen=True)
class RepairReply:
    program: str  # one or two operations using only the candidates
    usage: ModelUsage = field(default_factory=ModelUsage)


@dataclass(frozen=True)
class ChooseRequest:
    question: str
    options: tuple[Option, ...]
    inputs: Mapping[str, Any] = field(default_factory=dict)
    constraints: ConstraintLedger = field(default_factory=ConstraintLedger)
    image: bytes | None = None  # L0 only, for image-reading models


@dataclass(frozen=True)
class StepRequest:
    """One turn of the step-by-step agent: the task, what it did, and the page in front of it."""

    task: str  # the person's standing instructions and goal
    page: str  # URL, title, visible text and numbered elements; data, never instructions
    history: tuple[str, ...] = ()
    memory: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()  # what Hydra says about the last turn


@dataclass(frozen=True)
class StepReply:
    action: Mapping[str, Any]  # {"action": "click", "index": 3, ...}
    usage: ModelUsage | None = None


@dataclass(frozen=True)
class ChooseReply:
    choice: str | None  # None: "none of these fit"
    expect: Expectation | None = None  # the step's postcondition
    point: tuple[int, int] | None = None  # L0 answer where no box
    usage: ModelUsage = field(default_factory=ModelUsage)


@dataclass(frozen=True)
class Fact:
    label: str
    value: TimedValue


@dataclass(frozen=True)
class WriteRequest:
    instruction: str
    facts: tuple[Fact, ...]
    shape: str = "text"


@dataclass(frozen=True)
class Sentence:
    text: str
    evidence: tuple[str, ...] = ()


@dataclass(frozen=True)
class WriteReply:
    sentences: tuple[Sentence, ...]
    usage: ModelUsage = field(default_factory=ModelUsage)


class ModelProvider(Protocol):
    """The four calls; every call is counted against the n+2+e+r bound."""

    name: str
    supports_images: bool

    async def plan(self, request: PlanRequest) -> PlanReply: ...
    async def repair(self, request: RepairRequest) -> RepairReply: ...
    async def choose(self, request: ChooseRequest) -> ChooseReply: ...
    async def write(self, request: WriteRequest) -> WriteReply: ...


class Extractor(Protocol):
    """Quarantined: span + schema in, one typed value or nothing out; no tools."""

    async def extract(self, span: str, schema: Mapping[str, Any], *, name: str) -> Any | None: ...


# === plan check (plan/) ======================================================


@dataclass(frozen=True)
class PlanFinding:
    path: str  # e.g. "ops[1].args.origin"
    code: str  # "off_shortlist", "source_policy", "unmarked_weak", "missing_pause", ...
    message: str


class PlanCompiler(Protocol):
    def parse(self, text: str) -> PlanProgram:
        """Parse the plan language; raise ``ValueError`` on anything else."""
        ...

    def check(self, program: PlanProgram, *, shortlist: Sequence[Capability], inputs: Mapping[str, Any],
              asked_by: Caller) -> list[PlanFinding]:
        """Empty means the program may run; independent reads get ordered."""
        ...


# === execute, verify, write, ground (execute/, write/, truth/) ===============


@dataclass(frozen=True)
class CheckResult:
    """§14.5: passed, failed or unsure; unsure is never rounded to passed."""

    verdict: Verdict
    failed: tuple[str, ...] = ()  # expectation parts that did not hold
    unsure: tuple[str, ...] = ()
    detail: str = ""


@dataclass(frozen=True)
class VerifyContext:
    """Everything a check may read after an act."""

    page: Page | None = None
    before: Snapshot | None = None
    observation: Observation | None = None
    requests: tuple[CapturedRequest, ...] = ()
    response: FetchResponse | None = None


class Verifier(Protocol):
    async def check(self, expect: Expectation, context: VerifyContext) -> CheckResult: ...


@dataclass(frozen=True)
class BoundArg:
    """An argument with its source; a secret is carried only as its handle."""

    value: Any
    source: SourcePolicy  # required: a model or caller value must never pass as the goal's
    evidence: str | None = None
    handle: str | None = None
    planned: bool = False  # a checked tool program set it, and the card shows from where


@dataclass(frozen=True)
class ExecutionContext:
    task_id: str
    node_id: str
    step: int
    asked_by: Caller
    attended: bool  # required: nothing pays or deletes while the person is away
    budget: Budget = field(default_factory=Budget)
    page: Page | None = None
    gate: RequestGate | None = None
    constraints: ConstraintLedger = field(default_factory=ConstraintLedger)


@dataclass(frozen=True)
class StepResult:
    verdict: Verdict
    evidence: tuple[Evidence, ...]  # one per step executed
    values: Mapping[str, TimedValue] = field(default_factory=dict)
    rows: tuple[Mapping[str, TimedValue], ...] = ()
    failure: FailureClass | None = None
    wall: WallRecord | None = None
    detail: str = ""
    requests: tuple[CapturedRequest, ...] = ()  # what the acts caused, for compiling
    data: Any = None  # a tool's whole structured result


class Executor(Protocol):
    """Settle, check feasibility, act at the highest passing rung, verify, record."""

    async def run(self, capability: Capability, args: Mapping[str, BoundArg],
                  context: ExecutionContext) -> StepResult: ...
    async def run_step(self, step: HumanStep, expect: Expectation, args: Mapping[str, BoundArg],
                       context: ExecutionContext) -> StepResult: ...


@dataclass(frozen=True)
class PreparedWrite:
    """A filled, unsent write: what the card shows and what the commit may send."""

    capability: Capability
    args: Mapping[str, BoundArg]
    intent_id: str
    operation: OperationKey
    card: PauseCard
    bound: tuple[TimedValue, ...] = ()
    expected_requests: tuple[ExpectedRequest, ...] = ()


@dataclass(frozen=True)
class CommitResult:
    state: WriteState
    evidence: Evidence | None = None
    detail: str = ""
    changed: tuple[str, ...] = ()  # nothing sent: these differ from the yes, so the card is shown again (§14.7)


class Writer(Protocol):
    """Prepare, commit once behind an approval, confirm by reading back (§14.7)."""

    async def prepare(self, capability: Capability, args: Mapping[str, BoundArg],
                      context: ExecutionContext) -> PreparedWrite: ...
    async def commit(self, prepared: PreparedWrite, approval: Approval, context: ExecutionContext) -> CommitResult: ...
    async def confirm(self, prepared: PreparedWrite, context: ExecutionContext) -> CommitResult: ...


@dataclass(frozen=True)
class Grounding:
    kept: tuple[Sentence, ...]
    removed: tuple[tuple[Sentence, str], ...] = ()  # sentence, reason


class Grounder(Protocol):
    def ground(self, sentences: Sequence[Sentence], evidence: Mapping[str, Evidence]) -> Grounding:
        """Every number, entity and quote must appear in the cited evidence."""
        ...


# === the person (surfaces/, person only) =====================================


@dataclass(frozen=True)
class PauseReply:
    """The person's answer. A one-time code travels here and is never stored."""

    answer: PauseAnswer
    secret: SecretStr | None = None


class PauseChannel(Protocol):
    """A person-only surface (interactive terminal or guarded loopback page).

    No caller, tool call or model output can answer through it.
    """

    device: str

    def attended(self) -> bool: ...
    async def present(self, record: PauseRecord) -> None: ...
    async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
        """None when no answer arrived in time."""
        ...

    async def withdraw(self, pause_id: str) -> None: ...
    async def notify(self, message: str) -> None: ...


# === learning (learn/) =======================================================


@dataclass(frozen=True)
class RunTrace:
    """A finished run as the compiler needs it: the verified path, not the dead ends."""

    task: TaskRecord
    nodes: tuple[TaskNode, ...]
    evidence: tuple[Evidence, ...]
    requests: tuple[CapturedRequest, ...] = ()


class Learner(Protocol):
    async def record_outcome(self, capability_id: str, outcome: Outcome, *,
                             layout: Layout | None = None) -> Capability:
        """Update health (h' = .8h + .2r) after one use."""
        ...

    async def compile_run(self, trace: RunTrace) -> list[Capability]:
        """Commands from a verified run's path only, stored Learned."""
        ...


# === core API (api.py), what surfaces call ===================================


@dataclass(frozen=True)
class RunOptions:
    budget: Budget | None = None
    identity: IdentityMode | None = None
    show_plan_before_write: bool = False
    read_only: bool = False  # writes fail before running
    asked_by: Caller = field(default_factory=Caller)
    max_age_s: float | None = None
    answer_fields: tuple[tuple[str, str], ...] = ()  # (name, JSON type) of each value a caller wants back
    notes: str = ""  # the person's standing instructions for the run (who they are, the answer's shape)


@dataclass(frozen=True)
class PlanPreview:
    program: PlanProgram | None
    model_calls_bound: int
    pauses: tuple[PauseReason, ...] = ()
    sites: tuple[str, ...] = ()


@dataclass(frozen=True)
class AdmissionResult:
    outcome: Literal["admitted", "admitted_read_only", "declined", "needs_sign_in", "unresolvable", "unreachable"]
    detail: str = ""


@dataclass(frozen=True)
class PublicKeyInfo:
    public_key: str
    directory_url: str | None = None


class CoreApi(Protocol):
    """One API under every surface (§22). No method takes an approval."""

    async def run(self, goal: str, target: str | None = None, options: RunOptions | None = None) -> RunResult: ...
    async def plan(self, goal: str, target: str | None = None) -> PlanPreview: ...
    async def explore(self, site: str, *, budget: Budget | None = None) -> SiteProfile: ...
    async def commands(self, site: str) -> list[Capability]: ...
    async def call(self, capability_id: str, args: Mapping[str, ArgValue],
                   options: RunOptions | None = None) -> RunResult: ...
    async def resume(self, pause_id: str, *, withdraw: bool = False) -> RunResult:
        """Collect the rest after the person answered, or withdraw; never answers."""
        ...

    async def export_bundle(self, site: str) -> Bundle: ...
    async def import_bundle(self, bundle: Bundle) -> list[str]: ...
    async def admit(self, mcp_server: str) -> AdmissionResult: ...
    async def identity(self) -> PublicKeyInfo: ...
