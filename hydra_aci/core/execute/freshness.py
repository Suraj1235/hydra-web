"""The one re-read pass when a result leaves (§15.8 rules 5-8).

Why one pass and never a loop: each value past its window is read again once,
longest windows first and shortest last, at most 10 requests a site and 20
seconds; what is not reached, or whose window passed again, leaves dated and
marked stale. A value bound into a write is always read again.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field

from ..ports import BoundArg, ExecutionContext, FetchRequest, Purpose, StepResult
from ..schema import (Capability, HttpBinding, Method, TimedValue, Verdict, canonical_json, constants,
                      freshness_window, jsonable)
from .base import Recipe, Services
from .request import BuildError, build_http

__all__ = ["RereadReport", "reread"]

logger = logging.getLogger("hydra_aci.core.execute")

RunRead = Callable[[Capability, Mapping[str, BoundArg], ExecutionContext, int | None, float], Awaitable[StepResult]]


@dataclass(frozen=True)
class RereadReport:
    values: tuple[TimedValue, ...]  # in the order given, each fresh, stale or current
    changed: tuple[tuple[TimedValue, TimedValue], ...] = ()  # (as read before, as read now)
    stale: tuple[str, ...] = ()
    requests: int = 0
    notes: tuple[str, ...] = field(default=())


def _group_key(recipe: Recipe) -> bytes:
    args = {k: arg.handle or jsonable(arg.value) for k, arg in recipe.args.items()}
    return canonical_json([recipe.capability.id, args, recipe.pages])


async def _conditional(services: Services, recipe: Recipe, value: TimedValue,
                       context: ExecutionContext) -> bool | None:
    """True when the site says it is unchanged (304); None when it cannot be asked."""

    binding = recipe.capability.binding
    if value.validator is None or not isinstance(binding, HttpBinding) or binding.method is not Method.GET \
            or binding.derived or any(arg.handle for arg in recipe.args.values()):
        return None
    headers = {}
    if value.validator.etag:
        headers["If-None-Match"] = value.validator.etag
    elif value.validator.last_modified:
        headers["If-Modified-Since"] = value.validator.last_modified
    else:
        return None
    values = {k: jsonable(a.value) for k, a in recipe.args.items() if a.value is not None}
    try:
        built = build_http(binding, recipe.capability.params, values, identity=recipe.capability.identity,
                           purpose=Purpose.REVALIDATE)
    except BuildError:
        return None
    request = built.request
    response = await services.egress.fetch(FetchRequest(
        url=request.url, method="GET", headers={**request.headers, **headers}, identity=request.identity,
        purpose=Purpose.REVALIDATE, credential=request.credential,
        timeout_s=min(constants.REREAD_MAX_S, context.budget.step_seconds)))
    return response.status == 304


async def reread(services: Services, values: Sequence[TimedValue], context: ExecutionContext, run_read: RunRead, *,
                 write_bound: Collection[str] = (), max_age_s: float | None = None) -> RereadReport:
    """``write_bound`` names values a write is about to use: always revalidated, then CURRENT.
    ``max_age_s`` is the task's own limit, read again even inside the class window."""

    clock = services.clock
    now = clock.now()
    deadline = clock.monotonic() + constants.REREAD_MAX_S
    due = [i for i, v in enumerate(values) if (v.name or "") in write_bound or not v.is_fresh(now)
           or max_age_s is not None and (now - v.read_at).total_seconds() > max_age_s]
    groups: dict[bytes, list[int]] = {}
    recipes: dict[bytes, Recipe] = {}
    notes: list[str] = []
    for index in due:
        recipe = services.recipes.get(values[index].evidence)
        if recipe is None or (values[index].name or "") not in recipe.cells:
            continue
        key = _group_key(recipe)
        groups.setdefault(key, []).append(index)
        recipes[key] = recipe
    ordered = sorted(groups, key=lambda k: -max(freshness_window(values[i].class_) for i in groups[k]))
    updated: dict[int, TimedValue] = {}
    spent: dict[str, int] = {}
    requests = 0
    limits: dict[str, asyncio.Semaphore] = {}

    async def one(key: bytes) -> None:
        nonlocal requests
        recipe = recipes[key]
        site = recipe.capability.site
        async with limits.setdefault(site, asyncio.Semaphore(constants.PARALLEL_READS_PER_SITE)):
            left = deadline - clock.monotonic()
            if left <= 0 or spent.get(site, 0) >= constants.REREAD_MAX_REQUESTS_PER_SITE:
                notes.append(f"the re-read allowance ran out before {recipe.capability.name}")
                return
            indexes = groups[key]
            spent[site] = spent.get(site, 0) + 1
            requests += 1
            try:
                async with asyncio.timeout(left):
                    unchanged = await _conditional(services, recipe, values[indexes[0]], context)
                    if unchanged:
                        for i in indexes:
                            updated[i] = values[i].evolve(read_at=clock.now(), status=None, fresh_until=None)
                        return
                    if unchanged is not None:
                        spent[site] += 1
                        requests += 1
                    result = await run_read(recipe.capability, recipe.args, context, recipe.pages, left)
            except (TimeoutError, OSError, ValueError, LookupError) as error:
                notes.append(f"re-reading {recipe.capability.name} failed: {type(error).__name__}")
                return
            if result.verdict is not Verdict.PASSED:
                notes.append(f"re-reading {recipe.capability.name} did not pass: {result.detail[:200]}")
                return
            found: dict[tuple[str | None, str], TimedValue] = {}
            for value in [*result.values.values(), *(v for row in result.rows for v in row.values())]:
                fresh_recipe = services.recipes.get(value.evidence)
                if fresh_recipe is not None and value.name is not None and value.name in fresh_recipe.cells:
                    found[fresh_recipe.cells[value.name]] = value
            for i in indexes:
                name = values[i].name or ""
                replacement = found.get(recipe.cells[name])
                if replacement is not None:
                    updated[i] = replacement
                else:
                    notes.append(f"{values[i].name} is no longer on the site")

    await asyncio.gather(*(one(key) for key in ordered))

    out: list[TimedValue] = []
    changed: list[tuple[TimedValue, TimedValue]] = []
    stale: list[str] = []
    returned = clock.now()
    for index, value in enumerate(values):
        current = updated.get(index, value)
        if current.value != value.value:
            changed.append((value, current))
        if (value.name or "") in write_bound:
            if index in updated:
                out.append(current.revalidated(current.read_at))
                continue
            stale.append(value.name or "")
            out.append(current.evolve(status="stale", fresh_until=None))
            continue
        final = current.at_return(returned)
        if final.status is not None and final.status.value == "stale":
            stale.append(value.name or "")
        out.append(final)
    return RereadReport(values=tuple(out), changed=tuple(changed), stale=tuple(stale), requests=requests,
                        notes=tuple(notes))
