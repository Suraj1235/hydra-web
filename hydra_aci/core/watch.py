"""Watches: a saved routine or a collection run again on a schedule, reporting only what changed (task 16).

Why this cannot act: a watch runs with nobody at the screen, so a write pauses
unanswered, and behind a gate that arms no write. A run that needs the person is
withdrawn and says so.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from .access.signin import SignIns
from .api import Hydra, named_private_destination
from .collect import collect
from .net.addresses import AllowList
from .ports import ModelProvider, RunOptions
from .safety.gate import CommitGate, ReadRequest
from .safety.vault import Vault, protect_goal
from .schema import Caller, jsonable, site_key, thaw_json
from .spine.values import digest
from .store.sqlite import SqliteStore
from .surfaces.callers import private_destinations

__all__ = ["MIN_EVERY_S", "ReadOnlyGate", "add", "compare", "listing", "parse_every", "remove", "run_due",
           "run_watch"]

MIN_EVERY_S = 60
_WATCH, _RUN = "watch:", "watchrun:"
_NEEDS_PERSON = ("needs_confirmation", "needs_auth", "needs_clarification")


class ReadOnlyGate(CommitGate):
    """A gate that arms no write, so none can leave whatever a plan says."""

    def expect(self, intent_id: str, requests: Sequence[Any]) -> None:
        if not all(isinstance(r, ReadRequest) for r in requests):
            raise ValueError("a watch never writes")
        super().expect(intent_id, requests)


def parse_every(text: str) -> int:
    """``90s``, ``15m``, ``1h``, ``2d`` as seconds."""

    found = re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", text)
    seconds = int(found[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[found[2]] if found else 0
    if seconds < MIN_EVERY_S:
        raise ValueError(f"an interval is a number with s, m, h or d, at least {MIN_EVERY_S}s: {text!r}")
    return seconds


# -- the schedule, kept in the store ------------------------------------------


async def add(store: SqliteStore, now: datetime, what: str, url: str, every: str, *, collection: bool = False,
              caller: str | None = None, allow_private: Sequence[str] = ()) -> dict[str, Any]:
    """Keep a watch; the same words and address again only change its interval."""

    every_s = parse_every(every)
    what = what.strip()[:2000]
    url = url if "://" in url else f"https://{url}"
    site_key(url)  # raises ValueError for what is not a site address
    if not what:
        raise ValueError("say what to watch")
    if protect_goal(what, Vault())[0] != what:
        raise ValueError("a watch holds no secrets; take the secret out of its words")
    watch_id = "w" + digest([what, url, collection, caller])[:10]
    kept = await store.get_routine(_WATCH + watch_id)
    watch = {**(kept or {"id": watch_id, "what": what, "url": url, "collection": collection, "caller": caller,
                         "next_due": now.isoformat(), "runs": 0, "values": None}),
             "every_s": every_s, "allow_private": list(allow_private)}
    await store.put_routine(_WATCH + watch_id, watch)
    return watch


async def listing(store: SqliteStore, *, caller: str | None = None) -> list[dict[str, Any]]:
    """Every watch with its last result; a ``caller`` sees only its own."""

    out = []
    for watch in await store.list_records(_WATCH):
        if caller is None or watch["caller"] == caller:
            last = await store.get_routine(f"{_RUN}{watch['id']}:{watch['runs']:08d}")
            out.append({**{k: watch[k] for k in ("id", "what", "url", "collection", "every_s", "next_due", "runs")},
                        "last": {k: v for k, v in last.items() if k != "values"} if last else None})
    return out


async def remove(store: SqliteStore, watch_id: str, *, caller: str | None = None) -> bool:
    watch = await store.get_routine(_WATCH + watch_id)
    if watch is None or (caller is not None and watch["caller"] != caller):
        return False
    for number in range(1, watch["runs"] + 1):
        await store.drop_routine(f"{_RUN}{watch_id}:{number:08d}")
    await store.drop_routine(_WATCH + watch_id)
    return True


# -- what changed -------------------------------------------------------------


def compare(old: Mapping[str, list[Any]], new: Mapping[str, list[Any]], *, complete: bool
            ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[Any]]]:
    """``(changes, values to keep)``; each name holds ``[value, source]`` pairs.

    Order and source alone are no change. Nothing is called gone unless the read was complete.
    """

    changes: dict[str, list[dict[str, Any]]] = {"added": [], "changed": [], "gone": []}

    def same(value: Any) -> str:
        return json.dumps(value, sort_keys=True)

    for name in [*new, *(n for n in old if n not in new)]:
        before, after = old.get(name, []), new.get(name, [])
        if len(before) == 1 and len(after) == 1:
            if same(before[0][0]) != same(after[0][0]):
                changes["changed"].append({"name": name, "was": before[0][0], "value": after[0][0],
                                           "source": after[0][1]})
            continue
        left = [same(value) for value, _ in before]
        for value, source in after:
            if same(value) in left:
                left.remove(same(value))
            else:
                changes["added"].append({"name": name, "value": value, "source": source})
        if complete or name in new:
            for value, source in before:
                if same(value) in left:
                    left.remove(same(value))
                    changes["gone"].append({"name": name, "value": value, "source": source})
    return changes, dict(new) if complete else {**old, **new}


# -- running ------------------------------------------------------------------


async def _read(hydra: Hydra, watch: Mapping[str, Any], asked_by: Caller) -> dict[str, Any]:
    """One rerun: ``status``, ``detail``, ``values`` by name, ``complete`` and ``model_calls``."""

    what, url = watch["what"], watch["url"]
    values: dict[str, list[Any]] = {}
    if watch["collection"]:
        found = await collect(hydra, what, url)
        for row in found.rows:
            for name, value in row["values"].items():
                if value is not None:
                    values[f"{row['key']} / {name}"] = [[jsonable(value), row["sources"].get(name, url)]]
        return {"status": found.status, "detail": found.reason, "values": values,
                "complete": found.status == "complete", "model_calls": found.model_calls}
    # Not ``read_only``: that never replays a routine. Nobody is attending and the gate arms no write.
    result = await hydra.run(what, url, RunOptions(asked_by=asked_by))
    status = result.status.value
    for value in result.answer.values if result.answer else ():
        record = await hydra.store.get_evidence(value.evidence)
        source = record.source.url if record and record.source.url else url
        data = thaw_json(value.model_dump(mode="json", by_alias=True)["value"])
        values.setdefault(value.name or "answer", []).append([data, source])
    detail = "; ".join(c.detail for c in result.causes)
    if status in _NEEDS_PERSON:
        needed = "; ".join(p.card.title for p in result.pauses) or detail
        for pause in result.pauses:  # nothing from a watch is left waiting for an approval
            await hydra.resume(pause.id, withdraw=True)
        detail = f"stopped, this needs you: {needed}. Run it yourself with `hydra run`."
    return {"status": status, "detail": detail, "values": values, "complete": status == "verified",
            "model_calls": result.cost.model_calls}


async def _open(store: SqliteStore, watch: Mapping[str, Any], model: ModelProvider,
                sessions: SignIns | None) -> tuple[Hydra, Caller]:
    """A Hydra with the authority of whoever added the watch, and no more."""

    caller, grant = Caller(), None
    if watch["caller"] is not None:  # a caller's watch: its grant as it stands now, and no sign-in of yours
        for known, held in await store.list_callers():
            if known.caller_id == watch["caller"]:
                caller, grant = known, held
        if grant is None or grant.site(site_key(watch["url"])) is None:
            raise PermissionError("the caller that added this watch may no longer read this site")
        sessions, allow = SignIns(Vault()), private_destinations([grant])
    else:
        allow = named_private_destination(watch["url"])
        if watch["allow_private"]:
            more = AllowList.of(*watch["allow_private"])
            allow = AllowList(hosts=allow.hosts | more.hosts, endpoints=allow.endpoints | more.endpoints,
                              networks=allow.networks + more.networks)
    return Hydra(model, store_path=store.db.path, allow=allow, sessions=sessions, gate=ReadOnlyGate()), caller


async def run_watch(store: SqliteStore, watch_id: str, *, model: ModelProvider, clock: Any,
                    sessions: SignIns | None = None,
                    read: Callable[..., Awaitable[dict[str, Any]]] | None = None) -> dict[str, Any] | None:
    """Run one watch now, store the result and return it; None when there is no such watch.

    A due run moves the schedule to the next time after now and reports the times it missed.
    """

    watch = await store.get_routine(_WATCH + watch_id)
    if watch is None:
        return None
    now, due = clock.now(), datetime.fromisoformat(watch["next_due"])
    gap = None
    if now >= due:
        every = watch["every_s"]
        missed = math.floor((now - due).total_seconds() / every)
        if missed and watch["runs"]:
            gap = {"from": due.isoformat(), "to": now.isoformat(), "missed_runs": missed}
        watch["next_due"] = (due + timedelta(seconds=every * (missed + 1))).isoformat()
    try:
        if read is None:
            hydra, caller = await _open(store, watch, model, sessions)
            async with hydra:
                found = await _read(hydra, watch, caller)
        else:
            found = await read(watch)
    except Exception as error:  # noqa: BLE001 - one failed run must not end the schedule; the type only
        found = {"status": "failed", "detail": f"{type(error).__name__}: "
                 f"{error if isinstance(error, PermissionError) else 'the run could not finish'}",
                 "values": {}, "complete": False, "model_calls": 0}
    changes, first = None, watch["values"] is None
    if found["status"] in ("verified", "complete", "partial"):
        compared, kept = compare(watch["values"] or {}, found["values"], complete=found["complete"])
        changes = None if first else compared
        if found["values"] or found["complete"]:
            watch["values"] = kept
    watch["runs"] += 1
    run = {"watch": watch_id, "at": now.isoformat(), "status": found["status"], "detail": found["detail"],
           "model_calls": found["model_calls"], "first": first, "changes": changes, "gap": gap,
           "values": found["values"]}
    await store.put_routine(f"{_RUN}{watch_id}:{watch['runs']:08d}", run)
    if await store.get_routine(_WATCH + watch_id) is not None:  # removed while it ran: stays removed
        await store.put_routine(_WATCH + watch_id, watch)
    else:
        await store.drop_routine(f"{_RUN}{watch_id}:{watch['runs']:08d}")
    return run


async def run_due(store: SqliteStore, *, model: ModelProvider, clock: Any, report: Callable[[dict[str, Any]], None],
                  only: str | None = None, sessions: SignIns | None = None,
                  sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                  read: Callable[..., Awaitable[dict[str, Any]]] | None = None) -> None:
    """Run watches as they fall due until none is left (``only``: just that one)."""

    while True:
        watches = [w for w in await store.list_records(_WATCH) if only is None or w["id"] == only]
        if not watches:
            return
        now = clock.now()
        for watch in watches:
            if datetime.fromisoformat(watch["next_due"]) <= now:
                run = await run_watch(store, watch["id"], model=model, clock=clock, sessions=sessions, read=read)
                if run is not None:
                    report(run)
        watches = [w for w in await store.list_records(_WATCH) if only is None or w["id"] == only]
        if watches:
            next_due = min(datetime.fromisoformat(w["next_due"]) for w in watches)
            # wake at least once a minute: watches added or removed elsewhere are then seen
            await sleep(min(60.0, max(0.0, (next_due - clock.now()).total_seconds())))

