"""Validation before admission (§15.3, Table 40, LRN-43..50).

Why separate from compiling: a compiled command is a claim. It becomes validated
only when a second, fresh run of it agrees with what the site itself shows:

* published (L4) read: one acceptance call that succeeds and matches its schema
  (the executor checks the schema);
* learned read: one read-only re-run in which every bound field matches the page;
* workflow of reads (including a request that first looks a value up): a run
  with the same values and one with different values, both matching;
* acts: two clean runs with the person's pause answered. A write is never run to
  validate it; its runs come from real, approved uses.

Re-runs use a fresh session: a command that passes only with the learning run's
warm state is not validated (LRN-47).
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..ports import BoundArg, Clock, CommandStore, ExecutionContext, Executor, IdSource, Page, StepResult
from ..schema import (PERSON, Budget, Capability, IdentityMode, SourcePolicy, ValidationRun, Verdict,
                      canonical_json, jsonable)
from .compare import Comparison, page_shows
from .lifecycle import add_run
from .protocols import PageTruth, SessionPages

logger = logging.getLogger("hydra_aci.core.learn")

VALIDATION_WALL_S = 60.0


@dataclass(frozen=True)
class ValidationOutcome:
    capability: Capability  # with the run recorded (and promoted, if its rule is met)
    passed: bool
    reason: str = ""
    result: StepResult | None = None


def args_digest(args: Mapping[str, Any]) -> str:
    """Tells two validation runs' inputs apart without keeping the values."""

    return "args_" + hashlib.sha256(canonical_json(jsonable(dict(args)))).hexdigest()[:16]


def rows_of(result: StepResult) -> list[dict[str, Any]]:
    return [{name: value.value for name, value in row.items()} for row in result.rows]


def values_of(result: StepResult) -> dict[str, Any]:
    return {name: value.value for name, value in result.values.items()}


class Validator:
    def __init__(self, *, executor: Executor, store: CommandStore, clock: Clock, ids: IdSource,
                 pages: SessionPages | None = None) -> None:
        self.executor = executor
        self.store = store
        self.clock = clock
        self.ids = ids
        self.pages = pages

    async def run_fresh(self, capability: Capability, args: Mapping[str, Any]) -> StepResult:
        """One read-only run with nothing carried over from the run that taught the command."""

        if capability.side_effect.is_write:
            raise ValueError("a write is never run to validate it")
        task = self.ids.new_id("validate")
        page: Page | None = None
        if self.pages is not None and (not capability.request_bindings()
                                       or capability.identity is IdentityMode.PERSON_SESSION):
            page = await self.pages(capability.identity, capability.site)
        try:
            context = ExecutionContext(task_id=task, node_id=f"{task}_node", step=0, asked_by=PERSON,
                                       attended=False, budget=Budget(wall_seconds=VALIDATION_WALL_S), page=page)
            bound = {name: BoundArg(value, SourcePolicy.GOAL) for name, value in args.items()}
            return await self.executor.run(capability, bound, context)
        finally:
            if page is not None:
                await page.close()

    def judge(self, capability: Capability, result: StepResult, page_text: str | None,
              *, expected_rows: int | None = None) -> tuple[Verdict, str]:
        """The verdict of one validation re-run against what the page showed."""

        if result.verdict is not Verdict.PASSED:
            return result.verdict, result.detail or "the run did not pass its postcondition"
        paths = capability.output.source_paths
        if capability.source.is_published or (not capability.request_bindings()):
            return Verdict.PASSED, ""  # the schema, or every exact page postcondition, held
        if page_text is None or not paths:
            return Verdict.UNSURE, "nothing to compare the answer with"
        scale = capability.output.scale.factor if capability.output.scale else 1.0
        comparison: Comparison = page_shows(rows_of(result), values_of(result), paths, page_text, scale=scale,
                                            expected_rows=expected_rows)
        if comparison.matched:
            return Verdict.PASSED, ""
        return Verdict.FAILED, comparison.reason

    async def validate_read(self, capability: Capability, args: Mapping[str, Any], page_text: str | None, *,
                            expected_rows: int | None = None) -> ValidationOutcome:
        """One fresh re-run compared with the page; the run is recorded and stored."""

        if capability.side_effect.is_write:
            return ValidationOutcome(capability, False, "a write is validated only by approved uses")
        try:
            result = await self.run_fresh(capability, args)
        except Exception as error:  # noqa: BLE001 - a broken validation run is a failed run, not a crash
            logger.warning("validation of %s did not run: %s", capability.id, error)
            return ValidationOutcome(capability, False, f"the run did not happen: {type(error).__name__}")
        verdict, reason = self.judge(capability, result, page_text, expected_rows=expected_rows)
        run = ValidationRun(at=self.clock.now(), verdict=verdict, fresh_session=True, params_digest=args_digest(args),
                            evidence=tuple(e.id for e in result.evidence)[:8])
        updated = add_run(capability, run)
        await self.store.put_capability(updated)
        return ValidationOutcome(updated, verdict is Verdict.PASSED, reason, result)

    async def validate_variant(self, capability: Capability, args: Mapping[str, Any],
                               truth: PageTruth) -> ValidationOutcome:
        """The second run of a workflow of reads: different inputs, compared with the page for them."""

        try:
            page_text = await truth(capability, args)
        except Exception as error:  # noqa: BLE001 - no second opinion, so nothing is promoted
            logger.warning("no page truth for %s: %s", capability.id, error)
            page_text = None
        if page_text is None:
            return ValidationOutcome(capability, False, "the page could not be read for other values")
        return await self.validate_read(capability, args, page_text)
