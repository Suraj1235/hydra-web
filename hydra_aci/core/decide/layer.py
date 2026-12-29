"""The decision layer (``ports.DecisionLayer``): tier 1 rules, tier 2 meaning, tier 3 defer.

Why: most choices in a task are frequent and small. Exact rules and typed facts
answer what they can (the cheapest offer is arithmetic, not a model call),
similarity answers only with lexical evidence or a threshold fitted on labels,
and everything else returns None, which costs one choose call, never a wrong
action. Every decision is recorded; only the web's outcomes label them.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from ..ports import (Clock, ElementCandidate, Event, EventSink, EventType, LoopChoice, Observation, Option, Snapshot,
                     WebMcpTool)
from ..schema import Capability, Expectation, PageState, Rung, SiteProfile, Verdict
from .calibrate import Calibration, softmax
from .choose import NEGATION, discriminators, rank_by_facts, satisfying, superlative
from .donecheck import judge
from .encoder import Encoder, default_encoder
from .labels import DecisionLog, Kind
from .loops import choose_loop
from .pagestate import classify_page
from .retrieval import HybridRetriever
from .rungs import RungChoice, choose_rung
from .text import content_terms, fold, similarity


class LocalDecisionLayer:
    """Local decisions; ``None``/UNSURE means ask the plugged model."""

    def __init__(self, *, retriever: HybridRetriever | None = None, encoder: Encoder | None = None,
                 events: EventSink | None = None, log: DecisionLog | None = None, clock: Clock | None = None,
                 calibrations: Mapping[str, Calibration] | None = None) -> None:
        self.retriever = retriever
        self.encoder = encoder if encoder is not None else (retriever.encoder if retriever else default_encoder())
        self.events = events
        self.log = log or DecisionLog()
        self.clock = clock
        self.calibrations = dict(calibrations or {})
        self.last_decision: str | None = None  # id in the log, to confirm with the outcome

    def _now(self) -> datetime:
        return self.clock.now() if self.clock else datetime.now(timezone.utc)

    def _log(self, kind: Kind, tier: int, chosen: str | None, *, options: Sequence[str] = (),
             scores: Sequence[float] = (), confidence: float = 0.0, margin: float = 0.0) -> str:
        self.last_decision = self.log.record(kind, tier=tier, chosen=chosen, options=options, scores=scores,
                                             confidence=confidence, margin=margin)
        return self.last_decision

    async def _record(self, kind: Kind, tier: int, chosen: str | None, *, options: Sequence[str] = (),
                      scores: Sequence[float] = (), confidence: float = 0.0, margin: float = 0.0,
                      why: str = "") -> None:
        record = self._log(kind, tier, chosen, options=options, scores=scores, confidence=confidence, margin=margin)
        if tier == 3 and self.events is not None:
            await self.events.emit(Event(EventType.DEFERRAL, self._now(), line=f"asking the model: {why or kind}",
                                         data={"decision": kind, "record": record}))

    async def choose_loop(self, goal: str, *, profile: SiteProfile | None,
                          commands: Sequence[Capability]) -> LoopChoice:
        ranked = None
        if self.retriever is not None and commands:
            top = self.retriever.rank(goal, list(commands))
            goal_words = content_terms(goal)
            ranked = [s.capability for s in top[:3] if goal_words & content_terms(
                f"{s.capability.name} {s.capability.description} {s.capability.op_key.entity}".replace("_", " "))] or None
        choice = choose_loop(goal, profile=profile, commands=commands, now=self._now(), ranked=ranked)
        await self._record("loop", 1, choice.loop.value)
        return choice

    def page_state(self, snapshot: Snapshot) -> PageState:
        state = classify_page(snapshot)
        self._log("page_state", 1, state.value)
        return state

    async def rung(self, capability: Capability | None, *, profile: SiteProfile | None = None,
                   page: Snapshot | None = None, webmcp_tools: Sequence[WebMcpTool] = (),
                   failed: Collection[Rung] = (), reads_images: bool = False,
                   found_in_this_run: bool = False) -> RungChoice:
        """The route and rung for one step (Table 26)."""

        choice = choose_rung(capability, now=self._now(), profile=profile, page=page, webmcp_tools=webmcp_tools,
                             failed=failed, reads_images=reads_images, found_in_this_run=found_in_this_run)
        await self._record("rung", 1, choice.rung.value if choice.rung else choice.route)
        return choice

    async def ground(self, query: str, candidates: Sequence[ElementCandidate], *,
                     write: bool = False) -> ElementCandidate | None:
        """One element for the words, or None (defer to the model with the candidates)."""

        retriever = self.retriever or HybridRetriever(encoder=self.encoder)
        ranked = await retriever.ground(query, candidates, write=write)
        picked = retriever.bind(query, candidates, ranked, write=write)
        scores = tuple(score for _, score in ranked[:5])
        await self._record("grounding", 3 if picked is None else 1 if scores[0] >= 0.99 else 2,
                           None if picked is None else picked.handle,
                           options=tuple(c.handle for c, _ in ranked[:5]), scores=scores,
                           confidence=scores[0] if scores else 0.0,
                           margin=scores[0] - scores[1] if len(scores) > 1 else 0.0, why=query[:120])
        return picked

    async def done_check(self, expect: Expectation, observation: Observation) -> Verdict:
        verdict = judge(expect, observation)
        await self._record("done_check", 1 if verdict is not Verdict.UNSURE else 3,
                           None if verdict is Verdict.UNSURE else verdict.value, why="the step's result")
        return verdict

    async def choose(self, question: str, options: Sequence[Option]) -> str | None:
        """Typed facts, then words only one option says, then a fitted head; else defer."""

        ids = [o.id for o in options]
        if not options:
            return None
        if len(options) == 1:
            fits = satisfying(question, options) == list(options) and not NEGATION.search(fold(question))
            await self._record("choose", 1 if fits else 3, ids[0] if fits else None, options=ids,
                               why=question[:120])
            return ids[0] if fits else None
        exact = rank_by_facts(question, options)
        if exact is not None:
            await self._record("choose", 1, exact, options=ids, confidence=1.0, margin=1.0)
            return exact
        scores = self._similarities(question, options)
        calibration = self.calibrations.get("choose", Calibration())
        probabilities = softmax(scores, calibration.temperature)
        best = max(range(len(scores)), key=scores.__getitem__)
        margin = probabilities[best] - sorted(probabilities)[-2]
        chosen: str | None = None
        if not NEGATION.search(fold(question)) and not superlative(question):  # arithmetic, not likeness
            named = list(discriminators(question, options).values())
            only = set.intersection(*named) if named else set()
            if only == {ids[best]}:
                chosen = ids[best]  # the words single one out, and meaning agrees
            elif calibration.fitted and probabilities[best] >= calibration.threshold:
                chosen = ids[best]
        await self._record("choose", 2 if chosen else 3, chosen, options=ids, scores=scores,
                           confidence=probabilities[best], margin=margin, why=question[:120])
        return chosen

    def _similarities(self, question: str, options: Sequence[Option]) -> list[float]:
        texts = [f"{o.label} {' '.join(f'{k} {v}' for k, v in o.facts.items())}" for o in options]
        lexical = [similarity(question, t) for t in texts]
        if self.encoder is None:
            return lexical
        query = self.encoder.embed([f"query: {question}"])[0]
        dense = self.encoder.embed([f"passage: {t}" for t in texts])
        return [float(d @ query) + 0.05 * lex for d, lex in zip(dense, lexical, strict=True)]

    def confirm(self, verified: bool, decision: str | None = None) -> None:
        """The web's answer to a decision; only this makes it a label."""

        identifier = decision or self.last_decision
        if identifier:
            self.log.confirm(identifier, verified)

    def calibrate(self, kind: Kind, *, precision: float = 0.99) -> Calibration:
        """Fit a head's threshold on the outcomes collected so far (SPN-47)."""

        fitted = Calibration.fit(self.log.examples(kind), precision=precision)
        self.calibrations[kind] = fitted
        return fitted


def decision_facts(value: Any) -> dict[str, Any]:
    """A result row's typed fields as option facts."""

    return dict(value) if isinstance(value, Mapping) else {"value": value}


__all__ = ["LocalDecisionLayer", "decision_facts", "rank_by_facts"]
