"""Decision records and outcome-only labels (SPN-39, SPN-62).

Why: the layer learns from what the web confirmed, not from any model's
opinion. A deferred model choice counts as positive only when the step it chose
verified, as negative when it failed, and as nothing until then. Which part
deferred is kept, so training starts from the hardest decisions.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from typing import Literal

Kind = Literal["route", "rung", "shortlist", "parameter", "field_source", "binding", "grounding", "page_state",
               "observe", "done_check", "choose", "loop"]
"""The ten decision kinds of Table 26, plus "choose" and "loop"."""


@dataclass(frozen=True)
class DecisionRecord:
    id: str
    kind: Kind
    tier: int  # 1 rules, 2 retrieval and classifiers, 3 deferred to the model
    chosen: str | None
    options: tuple[str, ...] = ()
    scores: tuple[float, ...] = ()
    confidence: float = 0.0
    margin: float = 0.0
    verified: bool | None = None  # the web's answer; None until known

    @property
    def deferred(self) -> bool:
        return self.tier == 3


class DecisionLog:
    def __init__(self, limit: int = 10_000) -> None:
        self.limit = limit
        self.records: dict[str, DecisionRecord] = {}
        self._ids = itertools.count(1)

    def record(self, kind: Kind, *, tier: int, chosen: str | None, options: Sequence[str] = (),
               scores: Sequence[float] = (), confidence: float = 0.0, margin: float = 0.0) -> str:
        identifier = f"dec_{next(self._ids):06d}"
        self.records[identifier] = DecisionRecord(identifier, kind, tier, chosen, tuple(options), tuple(scores),
                                                  confidence, margin)
        while len(self.records) > self.limit:
            del self.records[next(iter(self.records))]
        return identifier

    def chose(self, identifier: str, option: str | None) -> None:
        """What the model (or the person) picked for a deferred decision."""

        if identifier in self.records:
            self.records[identifier] = replace(self.records[identifier], chosen=option)

    def confirm(self, identifier: str, verified: bool) -> None:
        if identifier in self.records:
            self.records[identifier] = replace(self.records[identifier], verified=verified)

    def labels(self) -> list[tuple[DecisionRecord, bool]]:
        """Only outcomes the web confirmed or refuted."""

        return [(r, r.verified) for r in self.records.values() if r.verified is not None and r.chosen is not None]

    def examples(self, kind: Kind) -> list[tuple[tuple[float, ...], int]]:
        """(scores, right option) pairs for calibration; -1 when only the top is known wrong."""

        out = []
        for record, verified in self.labels():
            if record.kind != kind or not record.scores or record.chosen not in record.options:
                continue
            chosen = record.options.index(record.chosen)
            top = max(range(len(record.scores)), key=record.scores.__getitem__)
            if verified:
                out.append((record.scores, chosen))
            elif top == chosen:
                out.append((record.scores, -1))
        return out

    def deferrals(self) -> list[DecisionRecord]:
        return [r for r in self.records.values() if r.deferred]

    def to_jsonl(self) -> str:
        return "".join(json.dumps(asdict(r), ensure_ascii=False) + "\n" for r in self.records.values())
