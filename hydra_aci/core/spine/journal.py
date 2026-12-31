"""The replay journal: what each operation already did, saved in checkpoints.

Why replay and not a saved program counter: a resumed run walks the plan again,
and every finished operation is answered from here without touching the site.
That gives prefix continuation and exactly-once effects (the two properties
agent frameworks most often break on resume, arXiv 2608.03836), and nested
loops and branches need no special cursor. It lives in ``Checkpoint.bindings``,
so any store that keeps checkpoints can resume a run after a restart.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..ports import BoundArg, ExpectedRequest, PreparedWrite
from ..schema import (Capability, GoalValue, OperationKey, PauseCard, SourcePolicy, TimedValue, find_secrets,
                      jsonable, thaw_json)
from .values import Result

_ENTRY, _ROW = "@j:", "@r:"
_STATE_KEYS = frozenset({"kind", "stage", "verdict", "write_state", "intent_id", "pause_id", "capability", "sending"})


def args_record(args: Mapping[str, BoundArg]) -> dict[str, Any]:
    return {name: {"value": jsonable(a.value), "source": a.source.value, "evidence": a.evidence, "handle": a.handle,
                   "planned": a.planned}
            for name, a in args.items()}


def args_from(record: Mapping[str, Any]) -> dict[str, BoundArg]:
    return {name: BoundArg(value=thaw_json(a.get("value")), source=SourcePolicy(a["source"]),
                           evidence=a.get("evidence"), handle=a.get("handle"),
                           planned=bool(a.get("planned")))
            for name, a in record.items()}


def prepared_record(prepared: PreparedWrite) -> dict[str, Any]:
    return {
        "capability": prepared.capability.to_dict(), "args": args_record(prepared.args),
        "intent_id": prepared.intent_id, "operation": prepared.operation.to_dict(), "card": prepared.card.to_dict(),
        "bound": [v.to_dict() for v in prepared.bound],
        "expected": [{"method": r.method, "url_pattern": r.url_pattern, "body_fields": jsonable(r.body_fields)}
                     for r in prepared.expected_requests],
    }


def prepared_from(record: Mapping[str, Any]) -> PreparedWrite:
    data = thaw_json(record)
    return PreparedWrite(
        capability=Capability.model_validate(data["capability"]), args=args_from(data["args"]),
        intent_id=data["intent_id"], operation=OperationKey.model_validate(data["operation"]),
        card=PauseCard.model_validate(data["card"]),
        bound=tuple(TimedValue.model_validate(v) for v in data["bound"]),
        expected_requests=tuple(ExpectedRequest(r["method"], r["url_pattern"], r["body_fields"])
                                for r in data["expected"]),
    )


class Journal:
    """One entry per operation key (plan path plus loop indices)."""

    def __init__(self) -> None:
        self._entries: dict[str, dict[str, Any]] = {}
        self._results: dict[str, Result] = {}

    def get(self, key: str) -> dict[str, Any] | None:
        return self._entries.get(key)

    def entries(self) -> list[dict[str, Any]]:
        return list(self._entries.values())

    def result(self, key: str) -> Result | None:
        return self._results.get(key)

    def record(self, key: str, result: Result | None = None, **fields: Any) -> None:
        entry = self._entries.setdefault(key, {})
        entry.update({k: jsonable(v) for k, v in fields.items()})
        if result is not None:
            self._results[key] = result

    def keys(self) -> tuple[str, ...]:
        return tuple(self._entries)

    def bindings(self) -> dict[str, GoalValue]:
        """For ``Checkpoint.bindings``; an entry holding anything secret-like is left out."""

        out: dict[str, GoalValue] = {}

        def put(name: str, value: Any) -> None:
            if find_secrets(value):
                if not name.startswith(_ENTRY):
                    return
                # What was done must survive even if its detail cannot: a write is never repeated.
                value = {k: v for k, v in value.items() if k in _STATE_KEYS}
            out[name] = GoalValue(value=value, source=SourcePolicy.PERSON_SAVED)

        for key, entry in self._entries.items():
            record = dict(entry)
            result = self._results.get(key)
            if result is not None:
                record["result"] = {
                    "values": {n: v.to_dict() for n, v in result.values.items()}, "rows": len(result.rows),
                    "capability": result.capability, "args": args_record(result.args),
                    "chosen_by_model": result.chosen_by_model, "primary": result.primary,
                }
                for index, row in enumerate(result.rows):
                    put(f"{_ROW}{key}:{index}", {n: v.to_dict() for n, v in row.items()})
            put(f"{_ENTRY}{key}", record)
        return out

    @classmethod
    def restore(cls, bindings: Mapping[str, Any]) -> Journal:
        journal = cls()
        for name, value in bindings.items():
            if not name.startswith(_ENTRY):
                continue
            key = name[len(_ENTRY):]
            record = thaw_json(value.value)
            stored = record.pop("result", None)
            journal._entries[key] = record
            if stored is None:
                continue
            rows = []
            for index in range(stored["rows"]):
                row = bindings.get(f"{_ROW}{key}:{index}")
                if row is None:  # a row could not be saved: this step runs again
                    journal._entries.pop(key)
                    break
                rows.append({n: TimedValue.model_validate(v) for n, v in thaw_json(row.value).items()})
            else:
                journal._results[key] = Result(
                    values={n: TimedValue.model_validate(v) for n, v in stored["values"].items()}, rows=rows,
                    capability=stored.get("capability"), args=args_from(stored.get("args") or {}),
                    chosen_by_model=stored.get("chosen_by_model", False), primary=stored.get("primary"))
        return journal
