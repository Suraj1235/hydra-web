"""The core API (§22.1): build the parts once and run a goal through the one path.

Why here: every surface (command line, MCP server, testbed adapter) goes through
this module, so they share the same types, statuses, pauses and evidence. It only
wires modules together; each module's behaviour stays in its own package.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar, cast
from urllib.parse import urlsplit

from pydantic import SecretStr

from .access.challenge import ChallengeWaiter
from .access.signin import SignIns
from .decide.choose import narrowed
from .decide.layer import LocalDecisionLayer
from .decide.retrieval import HybridRetriever
from .completion import unmet
from .stepper import replay_trail, take_over
from .toolrun import run_tools
from .contents import checked
from .extreme import ranked_rows
from .filling import complete_answer
from .execute import HydraExecutor
from .execute.mcp import EgressMcpCaller
from .kernel.states import SqliteKernel
from .learn.admit import Admitter
from .learn.compiler import Compiler
from .learn.explore import HydraExplorer
from .learn.lane import CompileLane
from .learn.learner import HydraLearner
from .learn.protocols import fresh_pages
from .learn.validate import Validator
from .model.extractor import QuarantinedExtractor
from .model.providers import BaseProvider, OpenAICompatibleProvider
from .model.scripted import ScriptedProvider
from .model.prompts import CallKind
from .net.addresses import AllowList
from .net.egress import HttpEgress
from .plan.compiler import HydraPlanCompiler
from .plan.decide_bridge import read_goal
from .plan.planner import NodePlanner
from .ports import Event, ModelProvider, PauseChannel, PauseReply, RunOptions
from .resolve import DiscoveryService
from .resolve.admission import ServerAdmissions
from .resolve.template import TrafficTemplater
from .safety.effects import EffectClassifier
from .safety.gate import CommitGate
from .safety.policy import ApprovalMode, HydraPolicy
from .safety.vault import HANDLE_PREFIX, Vault, protect_goal
from .schema import (AnswerTemplate, CallOp, Caller, Capability, DoneOp, ExpiredPause, FormFactor, Grant, LiteralValue,
                     IdentityMode, PauseRecord, PlanProgram, RunResult, SiteProfile, SourcePolicy, UnknownCapability)
from .spine import Spine, SpineDeps
from .spine.context import RUN_KEY
from .store.clock import SystemClock, UuidIds
from .store.sqlite import SqliteStore
from .truth.grounding import EvidenceGrounder
from .write import (ApprovalDesk, AutoSender, CapabilityReadBack, FormDriver, FormSender, HttpSender, HydraWriter,
                    FormRequests, McpSender, PageQuoter, RecordQuoter, StepSender, StoreInverses, Transaction)
from .write.pagetool import PageToolQuoter, PageToolSender
from .write.press import PressQuoter, PressSender
from .write.quote import Quoter
from .write.send import Sender

logger = logging.getLogger("hydra_aci.core.api")

if TYPE_CHECKING:
    from .page.host import ChromiumHost

_T = TypeVar("_T")


class Unattended:
    """A pause channel for runs nobody is watching: it never answers, so writes and questions suspend."""

    device = "unattended"

    def attended(self) -> bool:
        return False

    async def present(self, record: PauseRecord) -> None:
        return None

    async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
        return None

    async def withdraw(self, pause_id: str) -> None:
        return None

    async def notify(self, message: str) -> None:
        logger.info("%s", message)


class _Events:
    def __init__(self, listener: Callable[[Event], None] | None) -> None:
        self.listener = listener
        self.events: list[Event] = []

    async def emit(self, event: Event) -> None:
        self.events.append(event)
        if self.listener is not None:
            self.listener(event)


@dataclass
class Timings:
    """Seconds spent in each phase of one run, and every request that left the machine."""

    seconds: dict[str, float] = field(default_factory=dict)
    requests: int = 0

    def timed(self, phase: str, call: Callable[..., Awaitable[_T]]) -> Callable[..., Awaitable[_T]]:
        async def wrapper(*args: Any, **kwargs: Any) -> _T:
            start = time.monotonic()
            try:
                return await call(*args, **kwargs)
            finally:
                self.seconds[phase] = self.seconds.get(phase, 0.0) + time.monotonic() - start

        return wrapper

    def counted(self, call: Callable[..., Awaitable[_T]]) -> Callable[..., Awaitable[_T]]:
        async def wrapper(*args: Any, **kwargs: Any) -> _T:
            self.requests += 1
            return await call(*args, **kwargs)

        return wrapper


def model_from_env(env: Mapping[str, str] | None = None) -> ModelProvider | None:
    """The model in ``HYDRA_LLM_BASE_URL``/``HYDRA_LLM_API_KEY`` (``HYDRA_LLM_MODEL`` names it)."""

    env = os.environ if env is None else env
    base = env.get("HYDRA_LLM_BASE_URL", "").strip()
    if not base:
        return None
    key = env.get("HYDRA_LLM_API_KEY", "").strip()
    images = env.get("HYDRA_LLM_IMAGES", "").strip().lower() in ("1", "true", "yes")  # the model reads pictures
    return OpenAICompatibleProvider(base, env.get("HYDRA_LLM_MODEL", "").strip() or "default",
                                    api_key=SecretStr(key) if key else None, supports_images=images)


def _unhandled(goal: str) -> str:
    """A goal with its vault handles blanked: each run stores its secrets under new names."""

    return re.sub(re.escape(HANDLE_PREFIX) + r"goal_[0-9a-f]+", HANDLE_PREFIX, goal)


def scripted_model(plan: str) -> ModelProvider:
    """A hand-written plan in place of a model: it proves the wiring and says nothing about a model."""

    return ScriptedProvider({CallKind.PLAN: [plan, plan]})


def named_private_destination(url: str | None) -> AllowList:
    """Open exactly the loopback or private address the person typed as the target, nothing else.

    A name is never opened this way: only a literal address or ``localhost``, so a
    rebinding host name cannot reach the private network (SAF-20).
    """

    if not url:
        return AllowList()
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    try:
        private = not ipaddress.ip_address(host).is_global
    except ValueError:
        private = host == "localhost"
    if not private:
        return AllowList()
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return AllowList.of(f"[{host}]:{port}" if ":" in host else f"{host}:{port}")


class Hydra:
    """One store, one egress, one model: ``async with Hydra(...) as hydra: await hydra.run(...)``."""

    def __init__(self, model: ModelProvider, *, store_path: Path | str | None = None,
                 allow: AllowList | None = None, person: PauseChannel | None = None,
                 on_event: Callable[[Event], None] | None = None, today: date | None = None,
                 sessions: SignIns | None = None, screen: FormFactor = FormFactor.WIDE,
                 person_browser: str | None = None, gate: CommitGate | None = None,
                 approvals: ApprovalMode = "all") -> None:
        #: which writes ask the person: "all", or "payments" only. Set here by the program, never by a run
        self.approvals: ApprovalMode = approvals
        self.gate = gate
        self.model = model
        self.store_path = store_path
        self.allow = allow or AllowList()
        self.person = person or Unattended()
        self.on_event = on_event
        self.today = today
        #: the debugging address of the person's running Chrome or Edge: their own runs work in a tab there
        self.person_browser = person_browser
        self.screen = screen  # the size of the person's own screen: pages open at it (no user agent changes)
        if sessions is None:  # beside the store when there is one; in memory only without a durable key
            sessions = SignIns(Vault.open(Path(store_path).with_name("vault.json")) if store_path else Vault())
        self.sessions = sessions
        self.timings = Timings()
        self._spine: Spine | None = None
        self._upkeep: tuple[asyncio.Event, asyncio.Task[None]] | None = None  # the kernel's lease renewal and reaper
        self._grants: dict[str, Grant] = {}  # paired outside callers, by caller id; none means refused
        self._browser: ChromiumHost | None = None

    async def __aenter__(self) -> Hydra:
        await self.open()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def open(self) -> None:
        clock = SystemClock()
        today = self.today or clock.now().astimezone().date()
        self.events = _Events(self.on_event)
        self.store = SqliteStore(self.store_path, clock=clock)
        self.kernel = SqliteKernel(self.store, clock=clock, events=self.events)
        await self.kernel.recover()  # a run cut off by a crash is suspended, never silently resent
        stop = asyncio.Event()
        self._upkeep = (stop, asyncio.create_task(self.kernel.maintain(stop)))
        gate = self.gate or CommitGate()  # one gate for egress and executor, so only an armed request is sent
        classifier = EffectClassifier()
        policy = HydraPolicy(clock=clock, grants=self._grant_of, approvals=self.approvals)
        await self.refresh_grants()
        self.egress = HttpEgress(allow=self.allow, gate=gate, limiter=self.kernel.rates, clock=clock,
                                 vault=self.sessions.vault)
        self.egress.fetch = self.timings.counted(self.egress.fetch)  # type: ignore[assignment, method-assign]
        retriever = HybridRetriever(self.store, mappings=self.store, clock=clock)
        decider = LocalDecisionLayer(retriever=retriever, events=self.events, clock=clock)
        planner = NodePlanner(self.model, retriever, compiler=HydraPlanCompiler(today=today), clock=clock,
                              events=self.events, policy=policy, classifier=classifier)
        planner.plan = self._granted(self.timings.timed("plan", planner.plan))  # type: ignore[assignment, method-assign]
        executor = HydraExecutor(egress=self.egress, safety=policy, classifier=classifier, clock=clock,
                                 ids=UuidIds(), evidence=self.store, events=self.events, store=self.store,
                                 ledger=self.store, profiles=self.store, servers=self.store, gate=gate,
                                 vault=self.sessions.vault, credentials=self.sessions)
        learner = HydraLearner(self.store, clock=clock, ids=UuidIds(), classifier=classifier)
        executor.run = self.timings.timed("execute", executor.run)  # type: ignore[assignment, method-assign]
        # No limiter here: the egress charges the shared bucket for every request it sends.
        discovery = DiscoveryService(self.egress, store=self.store, gate=gate, clock=clock, events=self.events,
                                     sessions=self.sessions.handle_at,
                                     pages=True)  # server-rendered sites become typed commands too
        discovery.discover = self.timings.timed("discover", discovery.discover)  # type: ignore[assignment, method-assign]
        self._discovery = discovery
        ids = UuidIds()
        self._browser = browser = _browser_host(self.allow, self.screen, self.person_browser)
        waiter = None
        if browser is not None:
            browser.checks = self.sessions.checks
            browser.signins = self.sessions
            waiter = ChallengeWaiter(browser, self.egress, self.sessions)
        forms = FormDriver(self.egress, clock=clock, ids=ids, credentials=self.sessions,  # the site's own POST forms
                           waiter=waiter)
        sender: Sender = AutoSender(
            form=FormSender(forms, self.egress, clock=clock, ids=ids),
            http=HttpSender(self.egress, clock=clock, ids=ids, vault=self.sessions.vault, credentials=self.sessions),
            mcp=McpSender(EgressMcpCaller(self.egress, self.store, gate=gate), clock=clock, ids=ids,
                          vault=self.sessions.vault),
            step=StepSender(clock=clock, ids=ids))
        quoter: Quoter = RecordQuoter(self.store, executor, pages=PageQuoter(clock=clock, ids=ids, requests=FormRequests()), forms=forms)
        if browser is not None:  # a page tool's or button's write: held once to see its request, then sent once
            sender = PageToolSender(sender, clock=clock, ids=ids)
            quoter = PageToolQuoter(quoter, browser, evidence=self.store, clock=clock, ids=ids)
            quoter = press = PressQuoter(quoter, browser, evidence=self.store, clock=clock, ids=ids,
                                         limiter=self.kernel.rates)
            sender = PressSender(sender, press, clock=clock, ids=ids, commands=self.store)
        # The spine claims each answer before it asks for a commit, so the desk accepts that claim.
        writer = HydraWriter(
            ledger=self.store, evidence=self.store, leases=self.kernel.leases, recorder=self.kernel,
            fence=self.kernel.leases.fence, desk=ApprovalDesk(self.store, clock=clock, ids=ids, claimed_by_host=True),
            policy=policy, sender=sender, clock=clock, ids=ids, commands=self.store, tasks=self.store,
            quoter=quoter,
            readback=CapabilityReadBack(self.store, executor, credentials=self.sessions, forms=forms),
            inverses=StoreInverses(self.store, forms),
            executor=executor, vault=self.sessions.vault, events=self.events, today=today)
        extractor = QuarantinedExtractor(self.model) if isinstance(self.model, BaseProvider) else None
        explorer = compile_lane = points = None
        if browser is not None:
            from .page.vision import PageVision

            points = PageVision(Path(self.store_path).with_name("crops") if self.store_path else None)
            compiler = Compiler(templater=TrafficTemplater(classifier=classifier, clock=clock),
                                classifier=classifier, clock=clock)
            validator = Validator(executor=executor, store=self.store, clock=clock, ids=ids,
                                  pages=fresh_pages(browser))

            def inputs(goal: str) -> Mapping[str, Any]:
                return cast("Mapping[str, Any]", read_goal(goal, today))

            explorer = HydraExplorer(store=self.store, browser=browser, compiler=compiler,
                                     admitter=Admitter(self.store), clock=clock, ids=ids, validator=validator,
                                     discovery=discovery, retriever=retriever, inputs=inputs,
                                     limiter=self.kernel.rates, events=self.events)
            explorer.explore = self.timings.timed("explore", explorer.explore)  # type: ignore[assignment, method-assign]
            compile_lane = CompileLane(compiler=compiler, admitter=Admitter(self.store), clock=clock,
                                       validator=validator, inputs=inputs)
        self._spine = Spine(SpineDeps(
            store=self.store, kernel=self.kernel, clock=clock, ids=UuidIds(), events=self.events, planner=planner,
            model=self.model, executor=executor, retriever=retriever, decider=decider, person=self.person,
            policy=policy, classifier=classifier, writer=writer, transactions=Transaction(writer),
            leases=self.kernel.leases, limiter=self.kernel.rates,
            gate_factory=lambda: gate, discovery=discovery, extractor=extractor, grounder=EvidenceGrounder(),
            learner=learner, admissions=ServerAdmissions(self.store, self.store, clock=clock),
            inputs=lambda goal: read_goal(goal, today), completion=unmet, fill=complete_answer,
            takeover=take_over, replay=replay_trail, tools=run_tools,
            rank=ranked_rows, compose=checked, meters=self.kernel, stalls=self.kernel.stall,
            browser=browser, explorer=explorer, compile_lane=compile_lane, narrow=narrowed,
            waiter=waiter, points=points,
            routines=self.store))

    @property
    def browser(self) -> ChromiumHost | None:
        return self._browser

    async def refresh_grants(self) -> None:
        """Read the paired callers again, so a grant or a revocation takes effect at once (§20.5.6)."""

        self._grants = {caller.caller_id: grant for caller, grant in await self.store.list_callers()
                        if caller.caller_id}

    def _grant_of(self, caller: Caller) -> Grant | None:
        return self._grants.get(caller.caller_id or "")

    def _granted(self, plan: Callable[..., Awaitable[_T]]) -> Callable[..., Awaitable[_T]]:
        async def wrapper(goal: str, **kwargs: Any) -> _T:
            caller = kwargs.get("asked_by")
            if caller is not None and caller.outside:  # the plan is checked against this caller's grant
                kwargs["grant"] = self._grant_of(caller)
            return await plan(goal, **kwargs)

        return wrapper

    def _protect(self, goal: str) -> str:
        """Secrets typed into a goal go to the vault before the store or the model sees it (§16.9, SAF-94)."""

        return protect_goal(goal, self.sessions.vault)[0]

    async def run(self, goal: str, target: str | None = None, options: RunOptions | None = None) -> RunResult:
        if self._spine is None:
            await self.open()
        assert self._spine is not None
        goal = self._protect(goal)
        options = options or RunOptions()
        # Their browser was turned on for their own runs; an outside caller's reads never use their sign-ins.
        if self.person_browser and options.identity is None and not options.asked_by.outside:
            options = replace(options, identity=IdentityMode.PERSON_SESSION)
        start = time.monotonic()
        try:
            return await self._spine.run(goal, target, options)
        finally:
            self.timings.seconds["total"] = time.monotonic() - start

    async def commands(self, site: str) -> list[Capability]:
        """What is known for ``site``, with each command's validation record (§22.1)."""

        if self._spine is None:
            await self.open()
        return await self.store.capabilities_for_site(site)

    async def explore(self, target: str, *, force: bool = False) -> SiteProfile:
        """Learn a site's published interfaces and server-rendered reads; sends nothing that changes it."""

        if self._spine is None:
            await self.open()
        start = time.monotonic()
        try:
            found = await self._discovery.discover(target, force=force)
        finally:
            self.timings.seconds["total"] = time.monotonic() - start
        await self.store.put_profile(found.profile)
        for capability in found.capabilities:
            if await self.store.get_capability(capability.id) is None:
                await self.store.put_capability(capability)
        return found.profile

    async def call(self, capability_id: str, args: Mapping[str, Any], options: RunOptions | None = None, *,
                   target: str | None = None) -> RunResult:
        """Run one command with no model call: the same checks, pause, evidence and status as a plan step."""

        if self._spine is None:
            await self.open()
        assert self._spine is not None
        capability = await self.store.get_capability(capability_id)
        if capability is None:
            raise UnknownCapability(capability_id)
        options = options or RunOptions()
        source = SourcePolicy.CALLER if options.asked_by.outside else SourcePolicy.GOAL
        program = PlanProgram(ops=(
            CallOp(cap=capability.id, bind="r",
                   args={name: LiteralValue(value=value, policy=source) for name, value in args.items()}),
            DoneOp(answer=AnswerTemplate(text="{r}"))))
        goal = self._protect(f"{capability.name} on {capability.site} "
                             + json.dumps(dict(args), ensure_ascii=False, sort_keys=True))
        start = time.monotonic()
        try:
            return await self._spine.run(goal, target, options, program=program)
        finally:
            self.timings.seconds["total"] = time.monotonic() - start

    async def admit(self, url: str, options: RunOptions | None = None) -> RunResult:
        """Ask the person to admit the MCP server at ``url`` (§22.1): their card, no model call."""

        if self._spine is None:
            await self.open()
        assert self._spine is not None
        start = time.monotonic()
        try:
            return await self._spine.admit(url, options)
        finally:
            self.timings.seconds["total"] = time.monotonic() - start

    async def recover(self, goal: str) -> RunResult | None:
        """Continue the run of ``goal`` that a stop cut off: replay it and read back any send; None if none."""

        if self._spine is None:
            await self.open()
        assert self._spine is not None
        goal = _unhandled(self._protect(goal)[:2000])
        for task in await self.store.suspended_tasks():
            if _unhandled(task.goal) == goal and not task.asked_by.outside:
                start = time.monotonic()
                try:
                    return await self._spine.recover(task.id)
                except ExpiredPause:  # nothing was saved, so nothing was sent: the goal starts again
                    return None
                finally:
                    self.timings.seconds["total"] = time.monotonic() - start
        return None

    async def cancel(self, task_id: str) -> RunResult | None:
        """Stop a run at its next step (the person's Stop button); a prepared write is not sent."""

        if self._spine is None:
            await self.open()
        assert self._spine is not None
        return await self._spine.cancel(task_id)

    async def resume(self, pause_id: str, *, withdraw: bool = False, asked_by: Caller | None = None) -> RunResult:
        """Collect the rest of a run once the person answers on their own surface; never answers for them.

        ``asked_by`` names the outside caller collecting: another caller's pause is refused.
        """

        if self._spine is None:
            await self.open()
        assert self._spine is not None
        await self.refresh_grants()
        start = time.monotonic()
        try:
            return await self._spine.resume(pause_id, withdraw=withdraw, asked_by=asked_by)
        finally:
            self.timings.seconds["total"] = time.monotonic() - start

    async def close(self) -> None:
        if self._spine is None:
            return
        self._spine = None
        if self._upkeep is not None:
            stop, task = self._upkeep
            stop.set()
            await task
            self._upkeep = None
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        await self.egress.aclose()
        await self.store.close()


def _browser_host(allow: AllowList, screen: FormFactor = FormFactor.WIDE,
                  person_browser: str | None = None) -> ChromiumHost | None:
    """Chromium behind the same private-address allow list; it starts only when a page is first opened."""

    try:
        from .page.host import ChromiumHost
    except ImportError:  # the browser extra is not installed: no page rung, no exploring
        if person_browser:
            raise
        logger.info("playwright is not installed; pages are not opened")
        return None
    return ChromiumHost(allow=allow, form_factor=screen, person_browser=person_browser)


async def paused(pause_id: str, *, store_path: Path | str | None = None) -> tuple[PauseRecord, str | None] | None:
    """A stored pause and the address the person typed for its run, before anything is opened for it."""

    async with SqliteStore(store_path) as store:
        record = await store.get_pause(pause_id)
        if record is None:
            return None
        checkpoint = await store.latest_checkpoint(record.task)
        saved = checkpoint.bindings.get(RUN_KEY) if checkpoint else None
        return record, saved.value.get("target") if saved else None


async def run(goal: str, target: str | None = None, options: RunOptions | None = None, *,
              model: ModelProvider | None = None, store_path: Path | str | None = None,
              allow: AllowList | None = None) -> RunResult:
    """``run(goal, target, options) -> RunResult`` with the model from the environment (§22.1)."""

    model = model or model_from_env()
    if model is None:
        raise ValueError("no model: set HYDRA_LLM_BASE_URL and HYDRA_LLM_API_KEY, or pass model=")
    async with Hydra(model, store_path=store_path, allow=allow) as hydra:
        return await hydra.run(goal, target, options)
