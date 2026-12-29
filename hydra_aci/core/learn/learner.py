"""The Learner port: health after every use, and commands from verified runs (§15.2, §15.4).

Why one object: the executor, spine and write protocol report uses to it, and at
a run's end it compiles the verified path, records what the run proved, repairs
commands whose fallback verified, and keeps workflows no healthier than their
parts. It never runs a write.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from ..ports import Clock, CommandStore, IdSource, RequestTemplater, RunTrace, SideEffectClassifier
from ..schema import (Capability, Evidence, Layout, Outcome, UnknownCapability, ValidationRun, Verb, Verdict)
from .acts import VerifiedPath, verified_paths
from .admit import Admitter, operation_of
from .compiler import Compiler, param_map
from .lifecycle import after_use
from .protocols import AtomicCommands, Registrar, default_register
from .repair import Repairer, RepairDecision, RepairProposal
from .validate import ValidationOutcome, Validator
from .workflow import cascade, compile_workflow

logger = logging.getLogger("hydra_aci.core.learn")


def default_templater() -> RequestTemplater:
    from ..resolve import TrafficTemplater

    return TrafficTemplater()


def default_classifier() -> SideEffectClassifier:
    from ..safety import EffectClassifier

    return EffectClassifier()


class HydraLearner:
    """:class:`hydra_aci.core.ports.Learner`."""

    def __init__(self, store: CommandStore, *, clock: Clock, ids: IdSource, templater: RequestTemplater | None = None,
                 classifier: SideEffectClassifier | None = None, validator: Validator | None = None,
                 registrar: Registrar = default_register) -> None:
        self.store = store
        self.clock = clock
        self.ids = ids
        classifier = classifier or default_classifier()
        self.compiler = Compiler(templater=templater or default_templater(), classifier=classifier, clock=clock)
        self.repairer = Repairer(classifier=classifier)
        self.admitter = Admitter(store, registrar=registrar)
        self.validator = validator
        self.started = clock.now()  # a use before this was made by an earlier session

    # -- every use --------------------------------------------------------------------

    async def record_outcome(self, capability_id: str, outcome: Outcome, *,
                             layout: Layout | None = None) -> Capability:
        """h' = .8h + .2r, demotion and retirement; workflows follow their parts."""

        now = self.clock.now()

        def change(current: Capability) -> Capability:
            return after_use(current, outcome, at=now, layout=layout, session_started=self.started)

        if isinstance(self.store, AtomicCommands):
            updated = await self.store.update_capability(capability_id, change)
        else:
            current = await self.store.get_capability(capability_id)
            updated = None if current is None else change(current)
            if updated is not None:
                await self.store.put_capability(updated)
        if updated is None:
            raise UnknownCapability(capability_id)
        await cascade(self.store, updated, at=now)
        return updated

    # -- after a verified run ---------------------------------------------------------

    async def compile_run(self, trace: RunTrace) -> list[Capability]:
        """Commands from the verified path only, stored Learned; repairs where a fallback held."""

        compiled: dict[str, Capability] = {}
        for path in verified_paths(trace):
            await self._repairs(path, trace)
            for command in self.compiler.compile_path(path):
                stored = await self.admitter.admit(command, at=self.clock.now(), run=self._teaching_run(path, command,
                                                                                                        trace))
                compiled[stored.id] = stored
            workflow = await self._workflow(path)
            if workflow is not None:
                compiled[workflow.id] = workflow
        for capability_id, capability in list(compiled.items()):
            validated = await self._validate_page_read(capability, trace)
            compiled[capability_id] = validated
        return list(compiled.values())

    def _teaching_run(self, path: VerifiedPath, command: Capability, trace: RunTrace) -> ValidationRun | None:
        """A confirmed write is one clean run with the person's pause answered (Table 40)."""

        if not command.side_effect.is_write or not path.confirmed:
            return None
        confirms = tuple(e.id for e in trace.evidence if e.node == path.node and e.action.verb == "confirm")
        return ValidationRun(at=self.clock.now(), verdict=Verdict.PASSED, fresh_session=False, pause_answered=True,
                             evidence=confirms[:8])

    async def _workflow(self, path: VerifiedPath) -> Capability | None:
        if not path.calls:
            return None
        parts: dict[str, Capability] = {}
        for evidence in path.calls:
            assert evidence.capability is not None
            found = await self.store.get_capability(evidence.capability)
            if found is not None:
                parts[evidence.capability] = found
        workflow = compile_workflow(path, parts, at=self.clock.now())
        return None if workflow is None else await self.admitter.admit(workflow, at=self.clock.now())

    async def _validate_page_read(self, capability: Capability, trace: RunTrace) -> Capability:
        """A page-only read is validated by a fresh run whose exact postconditions hold."""

        if self.validator is None or self.validator.pages is None or capability.side_effect.is_write \
                or capability.request_bindings():
            return capability
        args: dict[str, Any] = {}
        for path in verified_paths(trace):
            args |= {p.name: path.inputs[p.name] for p in capability.params if p.name in path.inputs}
        if len(args) != len(capability.params):
            return capability
        return (await self.validator.validate_read(capability, args, None)).capability

    async def validate(self, capability_id: str, args: Mapping[str, Any], page_text: str | None,
                       *, expected_rows: int | None = None) -> ValidationOutcome:
        """Re-validate on request: a demoted or imported read, against what the page shows."""

        if self.validator is None:
            raise ValueError("no validator is configured")
        capability = await self.store.get_capability(capability_id)
        if capability is None:
            raise UnknownCapability(capability_id)
        outcome = await self.validator.validate_read(capability, args, page_text, expected_rows=expected_rows)
        await cascade(self.store, outcome.capability, at=self.clock.now())
        return outcome

    # -- repair ------------------------------------------------------------------------

    async def _repairs(self, path: VerifiedPath, trace: RunTrace) -> None:
        """Commands whose attempt failed and whose fallback then verified (§15.4.4)."""

        node = [e for e in trace.evidence if e.node == path.node and e.capability]
        for capability_id in dict.fromkeys(e.capability for e in node):
            assert capability_id is not None
            steps = sorted((e for e in node if e.capability == capability_id), key=lambda e: (e.step, e.at))
            failed = next((i for i, e in enumerate(steps) if Verdict.FAILED in (e.check.pre, e.check.post)), None)
            if failed is None:
                continue
            fallback = [e for e in steps[failed + 1:] if e.check.post is Verdict.PASSED]
            if not fallback:
                continue
            capability = await self.store.get_capability(capability_id)
            if capability is None:
                continue
            proposal = self._proposal(capability, path, fallback)
            if proposal is not None:
                await self.repair(capability, proposal, expected=fallback)

    def _proposal(self, capability: Capability, path: VerifiedPath,
                  fallback: Sequence[Evidence]) -> RepairProposal | None:
        humans = [e for e in fallback if e.action.verb in {v.value for v in Verb} and e.observed.element is not None]
        recorded = [s.human for s in capability.steps if s.human is not None and s.human.target is not None
                    and s.human.verb is not Verb.OPEN]
        elements = {}
        if len(humans) == len(recorded):
            for old, evidence in zip(recorded, humans, strict=True):
                new = evidence.observed.element
                assert old.target is not None and new is not None
                if evidence.action.verb == old.verb.value and new.fingerprint != old.target.fingerprint:
                    elements[str(old.target.fingerprint)] = new.evolve(near=(), name_vec=None)
        binding = None
        if capability.binding is not None and path.requests:
            values = {k: v for k, v in path.inputs.items() if not isinstance(v, (dict, list))}
            for candidate in self.compiler.from_requests(path.requests, values):
                if candidate.op_key.merge_key == capability.op_key.merge_key and candidate.binding is not None \
                        and {p.name for p in capability.params} <= set(param_map(candidate, path.requests, values)
                                                                       .values()) \
                        and operation_of(candidate) != operation_of(capability):
                    binding = candidate.binding
                    break
        if not elements and binding is None:
            return None
        return RepairProposal(binding=binding, elements=elements, reason="a fallback verified in a run")

    async def repair(self, capability: Capability, proposal: RepairProposal, *,
                     expected: Sequence[Evidence] = ()) -> RepairDecision:
        """Apply the acceptance rules and store the outcome, accepted or counted as rejected."""

        async def rerun(repaired: Capability) -> tuple[bool, str]:
            if self.validator is None:
                return False, "nothing can re-run it"
            args, text = _values_shown(repaired, expected)
            if args is None:
                return False, "the run shows no values to re-run it with"
            outcome = await self.validator.run_fresh(repaired, args)
            verdict, reason = self.validator.judge(repaired, outcome, text)
            return verdict is Verdict.PASSED, reason

        now = self.clock.now()
        decision = await self.repairer.propose(capability, proposal, at=now, rerun=rerun)
        if decision.capability != capability:
            await self.store.put_capability(decision.capability)
            await cascade(self.store, decision.capability, at=now)
        if not decision.accepted:
            logger.info("repair of %s rejected: %s", capability.id, decision.reason)
        return decision


def _values_shown(capability: Capability, evidence: Sequence[Evidence]) -> tuple[dict[str, Any] | None, str]:
    """The inputs the fallback used and the page text it saw."""

    args: dict[str, Any] = {}
    texts: list[str] = []
    for record in evidence:
        args.update({a.name: a.value for a in record.action.args if a.value is not None and a.handle is None})
        if record.verbatim is not None:
            texts.append(record.verbatim.text)
        elif record.observed.value is not None:
            texts.append(str(record.observed.value))
    wanted = {p.name for p in capability.params if p.required}
    if not wanted <= set(args):
        return None, ""
    return {k: v for k, v in args.items() if k in {p.name for p in capability.params}}, "\n".join(texts)
