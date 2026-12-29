"""The labelled evaluation sets of the decision layer, and how they are scored.

Why here: every number the layer claims (input extraction, intent, shortlist
recall, grounding, loop choice) is measured on cases written down with their
answers, so it can be re-run. ``*_dev`` sets were used while fixing the rules,
so they are optimistic; ``*_heldout`` sets were written after the rules were
frozen and are the honest estimate.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from hydra_aci.core.decide.choose import rank_by_facts
from hydra_aci.core.decide.donecheck import judge
from hydra_aci.core.decide.inputs import extract_inputs
from hydra_aci.core.decide.intent import goal_intent
from hydra_aci.core.decide.loops import choose_loop
from hydra_aci.core.decide.pagestate import classify_page
from hydra_aci.core.decide.retrieval import HybridRetriever
from hydra_aci.core.ports import ElementCandidate, Option, Snapshot
from hydra_aci.core.schema import (Capability, ElementDescriptor, Expectation, Observation, OperationVerb,
                                   OutputSchema, PageState, PredicateOp, SideEffect, SiteProfile, ValuePredicate)
from hydra_aci.core.testing import make_capability, make_key, make_param
from hydra_aci.core.testing.state import START

DATA = Path(__file__).parent / "data"


def load(name: str) -> dict[str, Any]:
    return json.loads((DATA / f"{name}.json").read_text(encoding="utf-8"))


@dataclass
class Score:
    """Field-level precision and recall, plus cases answered exactly."""

    correct: int = 0
    produced: int = 0
    expected: int = 0
    exact: int = 0
    cases: int = 0
    misses: list[str] = field(default_factory=list)

    @property
    def precision(self) -> float:
        return self.correct / self.produced if self.produced else 1.0

    @property
    def recall(self) -> float:
        return self.correct / self.expected if self.expected else 1.0

    @property
    def exact_rate(self) -> float:
        return self.exact / self.cases if self.cases else 1.0

    def line(self) -> str:
        return (f"precision {self.precision:.3f} ({self.correct}/{self.produced}), recall {self.recall:.3f} "
                f"({self.correct}/{self.expected}), exact {self.exact_rate:.3f} ({self.exact}/{self.cases})")


def _canon(value: Any) -> Any:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, (list, tuple)):
        return [_canon(v) for v in value]
    if isinstance(value, dict):
        return {k: _canon(v) for k, v in value.items()}
    return value


def _pairs(inputs: dict[str, Any]) -> set[str]:
    return {f"{name}={json.dumps(_canon(value), ensure_ascii=False, sort_keys=True)}" for name, value in inputs.items()}


def score_extraction(name: str) -> Score:
    data = load(name)
    today = date.fromisoformat(data["today"])
    score = Score()
    for case in data["cases"]:
        produced = _pairs(dict(extract_inputs(case["goal"], today)))
        expected = _pairs(case["inputs"])
        score.cases += 1
        score.produced += len(produced)
        score.expected += len(expected)
        score.correct += len(produced & expected)
        if produced == expected:
            score.exact += 1
        else:
            score.misses.append(f"[{case['lang']}] {case['goal']}\n    missing {sorted(expected - produced)}"
                                f"\n    extra   {sorted(produced - expected)}")
    return score


def score_intent(name: str) -> Score:
    score = Score()
    for case in load(name)["cases"]:
        intent = goal_intent(case["goal"])
        permitted = {e.value for e in intent.permitted}
        forbidden = {e.value for e in getattr(intent, "forbidden", frozenset())}
        score.cases += 1
        score.produced += len(permitted)
        score.expected += len(case["permitted"])
        score.correct += len(permitted & set(case["permitted"]))
        right = (permitted == set(case["permitted"]) and forbidden >= set(case["forbidden"])
                 and intent.known == case["known"])
        if right:
            score.exact += 1
        else:
            score.misses.append(f"{case['goal']}: got {sorted(permitted)} forbidding {sorted(forbidden)} "
                                f"known={intent.known}; want {case['permitted']} / {case['forbidden']}")
    return score


def catalogue(name: str) -> list[Capability]:
    """The labelled command set as admitted capabilities."""

    out = []
    for c in load(name)["commands"]:
        key = make_key(OperationVerb(c["verb"]), c["entity"], c["site"], SideEffect(c["effect"]), c["by"])
        fields = c.get("returns") or []
        output = OutputSchema(schema_={"type": "array", "items": {"type": "object", "properties":
                                                                 {n: {"type": "string"} for n in fields}}})
        out.append(make_capability(key=key, name=c["name"], description=c["description"], output=output,
                                   intent_tags=tuple(c["tags"]), params=tuple(make_param(n) for n in c["params"])))
    return out


@dataclass
class Recall:
    """Retrieval measures over labelled goals: gold commands found in the top k."""

    hit1: int = 0
    recall5: float = 0.0
    recall20: float = 0.0
    complete20: int = 0
    cases: int = 0
    misses: list[str] = field(default_factory=list)

    def line(self) -> str:
        n = max(1, self.cases)
        return (f"top-1 {self.hit1 / n:.3f}, recall@5 {self.recall5 / n:.3f}, recall@20 {self.recall20 / n:.3f}, "
                f"complete@20 {self.complete20 / n:.3f} ({self.complete20}/{self.cases})")


async def score_shortlist(name: str, retriever: HybridRetriever) -> Recall:
    data = load(name)
    retriever.index(catalogue(name))
    score = Recall()
    for case in data["cases"]:
        ranked = [s.capability.name for s in await retriever.shortlist(case["goal"], limit=20)]
        gold = set(case["gold"])
        score.cases += 1
        score.hit1 += bool(ranked) and ranked[0] in gold
        score.recall5 += len(gold & set(ranked[:5])) / len(gold)
        score.recall20 += len(gold & set(ranked)) / len(gold)
        score.complete20 += gold <= set(ranked)
        if not gold <= set(ranked) or ranked[0] not in gold:
            score.misses.append(f"[{case['lang']}] {case['goal']} gold={sorted(gold)} top={ranked[:4]}")
    return score


@dataclass
class Grounding:
    """Picks that were right, wrong (bound a wrong element: the costly error) or abstained."""

    right: int = 0
    wrong: int = 0
    abstained: int = 0  # abstained although an element fitted
    correct_abstain: int = 0
    cases: int = 0
    misses: list[str] = field(default_factory=list)

    @property
    def precision(self) -> float:
        return self.right / (self.right + self.wrong) if self.right + self.wrong else 1.0

    @property
    def coverage(self) -> float:
        answerable = self.right + self.abstained
        return self.right / answerable if answerable else 1.0

    def line(self) -> str:
        return (f"precision {self.precision:.3f}, coverage {self.coverage:.3f} ({self.right}/{self.right + self.abstained}), "
                f"wrong binds {self.wrong}, correct abstentions {self.correct_abstain}, cases {self.cases}")


def elements(rows: list[dict[str, Any]]) -> list[ElementCandidate]:
    return [ElementCandidate(handle=f"h{i}", descriptor=ElementDescriptor(**row)) for i, row in enumerate(rows)]


async def score_grounding(name: str, retriever: HybridRetriever) -> Grounding:
    score = Grounding()
    for case in load(name)["cases"]:
        candidates = elements(case["elements"])
        picked = await retriever.pick(case["query"], candidates, write=case["write"])
        chosen = None if picked is None else int(picked.handle[1:])
        gold = case["gold"]
        score.cases += 1
        if chosen is None:
            score.correct_abstain += gold is None
            score.abstained += gold is not None
        elif chosen == gold:
            score.right += 1
        else:
            score.wrong += 1
        if chosen != gold:
            ranked = [(int(c.handle[1:]), s) for c, s in await retriever.ground(case["query"], candidates)]
            score.misses.append(f"{case['query']!r} write={case['write']} gold={gold} got={chosen} scores={ranked[:3]}")
    return score


def score_loops(name: str, commands: list[Capability]) -> Score:
    score = Score()
    for case in load(name)["cases"]:
        profile = None
        if case["stale"] is not None:
            profile = SiteProfile(site="skyhop.example", last_explored=START - timedelta(days=30 if case["stale"] else 1))
        choice = choose_loop(case["goal"], profile=profile, commands=commands if case["known"] else [], now=START)
        _count(score, choice.loop.value, case["expected"], case["goal"])
    return score


def score_pages(name: str) -> Score:
    score = Score()
    for case in load(name)["cases"]:
        found = tuple(ElementCandidate(f"h{i}", ElementDescriptor(role=r, name=n, attrs=a))
                      for i, (r, n, a) in enumerate(case["elements"]))
        snapshot = Snapshot(url="https://x.example/", title=case["title"], epoch=1, state=PageState(case["state"]),
                            elements=found, text=case["text"])
        _count(score, classify_page(snapshot).value, case["expected"], case["title"])
    return score


def score_choices(name: str) -> Score:
    """A wrong pick counts against precision; an abstention against recall only."""

    score = Score()
    for case in load(name)["cases"]:
        options = [Option(o["id"], o["label"], o["facts"]) for o in case["options"]]
        picked = rank_by_facts(case["question"], options)
        score.cases += 1
        score.produced += picked is not None
        score.expected += case["expected"] is not None
        score.correct += picked is not None and picked == case["expected"]
        if picked == case["expected"]:
            score.exact += 1
        else:
            score.misses.append(f"{case['question']}: got {picked}, want {case['expected']}")
    return score


def score_done(name: str) -> Score:
    score = Score()
    for case in load(name)["cases"]:
        expect = Expectation(value=ValuePredicate(op=PredicateOp(case["op"]), expected=case["expected"]))
        verdict = judge(expect, Observation(kind="value", value=case["observed"]))
        _count(score, verdict.value, case["verdict"], f"{case['expected']!r} vs {case['observed']!r}")
    return score


def _count(score: Score, got: str, want: str, label: str) -> None:
    score.cases += 1
    score.produced += 1
    score.expected += 1
    score.correct += got == want
    score.exact += got == want
    if got != want:
        score.misses.append(f"{label}: got {got}, want {want}")


if __name__ == "__main__":  # python -m tests.core.decide.evalsets [dev|heldout]
    import sys

    split = sys.argv[1] if len(sys.argv) > 1 else "dev"
    for label, result in (("extraction", score_extraction(f"extract_{split}")),
                          ("intent", score_intent(f"intent_{split}"))):
        print(label, result.line())
        for miss in result.misses:
            print("  ", miss)
    for label, retriever in (("shortlist e5", HybridRetriever()), ("shortlist lexical", HybridRetriever(encoder=None))):
        result_ = asyncio.run(score_shortlist(f"shortlist_{split}", retriever))
        print(label, result_.line())
        for miss in result_.misses:
            print("  ", miss)
    for label, encoder in (("grounding e5", "default"), ("grounding lexical", None)):
        grounding = asyncio.run(score_grounding(f"grounding_{split}", HybridRetriever(encoder=encoder)))
        print(label, grounding.line())
        for miss in grounding.misses:
            print("  ", miss)
