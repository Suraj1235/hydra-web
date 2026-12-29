"""What an outside caller may ask of the core (§20.5, §22.3): both MCP servers go through here.

Why one place: the grant check, the typed result and the "only the person
answers" rule are then the same whichever tool name a client used. Every call
enters the core API with ``asked_by`` set to the caller, so the pause rules,
plan check and policy treat its words as the caller's and never the person's.
No method here takes an answer to a pause.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import re
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import watch
from ..access.signin import SignIns
from ..api import Hydra
from ..collect import MAX_PAGES, collect
from ..decide.retrieval import HybridRetriever, usable
from ..execute.base import is_validated
from ..model.providers import ModelError
from ..net.addresses import AllowList
from ..ports import ModelProvider, RunOptions
from ..safety.vault import Vault
from ..safety.policy import ApprovalMode
from ..schema import (Caller, Capability, FormBinding, Grant, HydraError, OfferLevel, PauseReason, PauseRecord,
                      PauseState, RunResult, RunStatus, Trust, schema_errors, site_key)
from ..store.clock import SystemClock
from .answer import typed_answer
from .approval_page import PagePerson
from .callers import private_destinations, site_url
from .pages import PageReads
from .terminal import APPROVALS, card_text

__all__ = ["Gateway", "Refused", "tool_names"]

logger = logging.getLogger("hydra_aci.core.surfaces.gateway")

_WAITING = (RunStatus.NEEDS_CONFIRMATION, RunStatus.NEEDS_CLARIFICATION, RunStatus.NEEDS_AUTH)
_NAME = re.compile(r"[^a-z0-9_]")
_NAME_LIMIT = 64


MAX_REPLY_ROWS = 200  # records in one tool reply; the count says how many there are


class Refused(Exception):
    """A call that could not start (§22.1.4): the code, and the field or value at fault."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def offered(command: Capability, grant: Grant, now: datetime) -> bool:
    """Whether a command is a tool for a caller holding ``grant`` (§20.5.1, §22.3.2)."""

    if is_validated(command, now):
        return usable(command, grant, now)
    # §11.10.3: a write the site itself declares (a published interface or its own form) may be prepared
    # before any run of it, and every call stops for the person. Learned writes wait until validated.
    declared = isinstance(command.binding, FormBinding) or (command.trust is Trust.PUBLISHED
                                                             and command.source.is_published)
    return (command.side_effect.is_write and declared and not command.validation.results_disagree
            and command.validation.offer_level(now) is OfferLevel.UNVALIDATED
            and usable(command, grant, now, found_in_this_run=True))


def tool_names(commands: Sequence[Capability]) -> dict[str, Capability]:
    """``<site>__<command>`` within ``^[A-Za-z0-9_-]{1,64}$``; a cut or clashing name gets its id's hash."""

    base = {c.id: f"{_NAME.sub('_', c.site.lower())}__{_NAME.sub('_', c.name.lower())}" for c in commands}
    counts: dict[str, int] = {}
    for name in base.values():
        counts[name[:_NAME_LIMIT]] = counts.get(name[:_NAME_LIMIT], 0) + 1
    named: dict[str, Capability] = {}
    for command in commands:
        name = base[command.id]
        if len(name) > _NAME_LIMIT or counts[name[:_NAME_LIMIT]] > 1:
            suffix = "_" + hashlib.sha256(command.id.encode()).hexdigest()[:8]
            name = name[: _NAME_LIMIT - len(suffix)] + suffix
        named[name] = command
    return dict(sorted(named.items()))


@dataclass(frozen=True)
class _Entry:
    caller: Caller
    grant: Grant


class Gateway:
    """One store, one model and one approval page for every caller of a server."""

    def __init__(self, model: ModelProvider, *, store_path: Path | str | None = None,
                 grants: Sequence[Grant] = (), person: PagePerson | None = None,
                 allow_private: Sequence[str] = (), person_browser: str | None = None,
                 approvals: ApprovalMode = "all") -> None:
        self._opened = AllowList.of(*allow_private)  # networks the person opened for every caller
        allow = self._allowing(grants)
        self.person = person or PagePerson()
        self.store_path = Path(store_path) if store_path else None
        # No sign-in of the person's is ever loaded: a caller reads public pages only (§20.5.6).
        # With ``person_browser``, only what runs as the person goes there: a write they approve.
        self.hydra = Hydra(model, store_path=store_path, allow=allow, person=self.person, sessions=SignIns(Vault()),
                           person_browser=person_browser, approvals=approvals)

    def _allowing(self, grants: Sequence[Grant]) -> AllowList:
        """The private destinations these grants name, and the networks the person opened."""

        named, opened = private_destinations(grants), self._opened
        return AllowList(hosts=named.hosts | opened.hosts, endpoints=named.endpoints | opened.endpoints,
                         networks=opened.networks)

    async def open(self) -> None:
        await self.hydra.open()

    async def close(self) -> None:
        await self.hydra.close()
        self.person.close()

    # --- the grant ----------------------------------------------------------------

    async def _entry(self, caller: Caller) -> _Entry:
        await self.hydra.refresh_grants()
        for known, grant in await self.hydra.store.list_callers():
            if known.caller_id == caller.caller_id:
                return _Entry(known, grant)
        raise Refused("revoked", "this caller is not paired (or was revoked)")

    def _site(self, entry: _Entry, value: str, field: str) -> str:
        try:
            site = site_key(value)
        except ValueError:
            raise Refused("bad_argument", f"{field}: not a site address: {value!r}") from None
        if entry.grant.site(site) is None:
            granted = ", ".join(g.site for g in entry.grant.sites) or "none"
            raise Refused("not_granted", f"{field}: the person has not granted {site} to this caller "
                          f"(granted: {granted}). Only the person can add it, by pairing.")
        return site

    def _url(self, entry: _Entry, value: str, field: str) -> tuple[str, str]:
        url = value if "://" in value else site_url(value.strip("/"))
        if not url.lower().startswith(("http://", "https://")):
            raise Refused("bad_argument", f"{field}: an http or https address is needed")
        return self._site(entry, url, field), url

    async def may_use_store(self, caller: Caller) -> None:
        """The person's own stored pages: only with their permission (§20.5.6)."""

        if not (await self._entry(caller)).grant.may_use_store:
            raise Refused("not_granted", "the person has not let this caller use their stored pages")

    async def may_read_store(self, caller: Caller, site: str) -> None:
        """The person's own stored pages: only with store access, and only for a granted site."""

        await self.may_use_store(caller)
        entry = await self._entry(caller)
        if not site:
            raise Refused("bad_argument", "name the domain or target")
        self._url(entry, site, "target")

    async def reads(self, caller: Caller, tool: str) -> PageReads:
        """Page reads for one tool call: this caller's sites and private destinations only."""

        entry = await self._entry(caller)
        return PageReads(self.hydra, entry.caller, entry.grant, self._allowing([entry.grant]), tool,
                         functools.partial(self._page_url, entry))

    def _page_url(self, entry: _Entry, value: str, field: str) -> str:
        """``value`` as the address of a page on a granted site; its path is kept as given."""

        url = value
        if "://" not in url:
            url = f"{site_url(url.split('/', 1)[0]).split('://', 1)[0]}://{url}"
        if not url.lower().startswith(("http://", "https://")):
            raise Refused("bad_argument", f"{field}: an http or https address is needed")
        self._site(entry, url, field)
        return url

    # --- the core functions -------------------------------------------------------

    async def run(self, caller: Caller, goal: str, target: str | None = None, *,
                  max_age: float | None = None) -> dict[str, Any]:
        entry = await self._entry(caller)
        if target:
            _, target = self._url(entry, target, "target")
        elif len(entry.grant.sites) == 1:
            target = site_url(entry.grant.sites[0].site)
        elif not entry.grant.sites:
            raise Refused("not_granted", "the person has granted this caller no site")
        options = RunOptions(asked_by=entry.caller, max_age_s=max_age)
        try:
            result = await self.hydra.run(goal, target, options)
        except ModelError as error:
            raise Refused("model", f"the model could not be used: {error}") from None
        return await self.report(result)

    async def extract(self, caller: Caller, target: str, schema: Mapping[str, Any], prompt: str = "") -> tuple[
            dict[str, Any], dict[str, Any]]:
        """A read run shaped to ``schema``: ``(fields found with evidence, the run's report)``."""

        entry = await self._entry(caller)
        _, url = self._url(entry, target, "target")
        fields = ", ".join(schema.get("properties") or {}) or "the fields asked for"
        goal = f"{prompt.strip() or 'Read'} ({fields}) on {url}"
        try:
            result = await self.hydra.run(goal[:2000], url, RunOptions(asked_by=entry.caller, read_only=True))
        except ModelError as error:
            raise Refused("model", f"the model could not be used: {error}") from None
        values = result.answer.values if result.answer else ()
        return typed_answer(values, schema), await self.report(result)

    async def collect(self, caller: Caller, what: str, target: str, *, schema: Mapping[str, Any] | None = None,
                      limit: int | None = None, pages: int | None = None,
                      page_only: bool = False) -> dict[str, Any]:
        """Every record of a kind on a granted site; a caller reads public pages only."""

        entry = await self._entry(caller)
        _, url = self._url(entry, target, "target")
        try:
            found = await collect(self.hydra, what[:2000], url, schema=schema, limit=limit, page_only=page_only,
                                  max_pages=min(pages or MAX_PAGES, MAX_PAGES))
        except ValueError as error:
            raise Refused("bad_argument", str(error)) from None
        report = found.to_dict()
        if len(found.rows) > MAX_REPLY_ROWS:
            report["rows"] = found.rows[:MAX_REPLY_ROWS]
            report["cut"] = f"{MAX_REPLY_ROWS} of {len(found.rows)} records are in this reply"
        return report

    async def watch_add(self, caller: Caller, what: str, target: str, every: str, *,
                        collection: bool = False) -> dict[str, Any]:
        entry = await self._entry(caller)
        _, url = self._url(entry, target, "target")
        try:
            added = await watch.add(self.hydra.store, SystemClock().now(), what, url, every, collection=collection,
                                    caller=entry.caller.caller_id)
        except ValueError as error:
            raise Refused("bad_argument", str(error)) from None
        return {"status": "added", "id": added["id"], "next_due": added["next_due"]}

    async def watch_list(self, caller: Caller) -> dict[str, Any]:
        entry = await self._entry(caller)
        return {"status": "listed",
                "watches": await watch.listing(self.hydra.store, caller=entry.caller.caller_id)}

    async def watch_remove(self, caller: Caller, watch_id: str) -> dict[str, Any]:
        entry = await self._entry(caller)
        if not await watch.remove(self.hydra.store, watch_id, caller=entry.caller.caller_id):
            raise Refused("bad_argument", "you have no watch with that id")
        return {"status": "removed", "id": watch_id}

    async def search(self, caller: Caller, goal: str, limit: int = 10) -> list[dict[str, Any]]:
        """Listed site tools ranked against ``goal``, with no model call."""

        listed = await self.listed(caller)
        names = {c.id: n for n, c in listed.items()}
        entry = await self._entry(caller)
        retriever = HybridRetriever(self.hydra.store, mappings=self.hydra.store, clock=SystemClock())
        found = await retriever.shortlist(goal, sites=[g.site for g in entry.grant.sites], grant=entry.grant,
                                          limit=max(1, min(limit, 20)))
        return [{"tool": names[s.capability.id], "name": s.capability.name, "site": s.capability.site,
                 "side_effect": s.capability.side_effect.value, "score": s.score}
                for s in found if s.capability.id in names]

    async def explore(self, caller: Caller, site: str, *, force: bool = False) -> dict[str, Any]:
        entry = await self._entry(caller)
        key, url = self._url(entry, site, "site")
        profile = await self.hydra.explore(url, force=force)
        listing = await self._listing(entry, key)
        walls = sorted({w.kind.value for w in profile.walls})
        return {"status": "explored", **listing, "walls": walls}

    async def commands(self, caller: Caller, site: str) -> dict[str, Any]:
        entry = await self._entry(caller)
        key, _ = self._url(entry, site, "site")
        return {"status": "listed", **await self._listing(entry, key)}

    async def listed(self, caller: Caller) -> dict[str, Capability]:
        """The site tools for this caller: the commands its grant may call (:func:`offered`), sorted by name."""

        entry = await self._entry(caller)
        now = datetime.now(timezone.utc)
        found = [c for grant in entry.grant.sites for c in await self.hydra.commands(grant.site)
                 if offered(c, entry.grant, now)]
        return tool_names(found)

    async def _listing(self, entry: _Entry, site: str) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        known = await self.hydra.commands(site)
        readable = Grant(sites=entry.grant.sites, may_prepare_writes=True)  # list writes too; say who may call
        shown = [c for c in known if usable(c, readable, now, found_in_this_run=True)]
        names = {c.id: n for n, c in (await self.listed(entry.caller)).items()}
        commands = []
        for command in sorted(shown, key=lambda c: c.name):
            commands.append({
                "name": command.name, "tool": names.get(command.id), "side_effect": command.side_effect.value,
                "validated": is_validated(command, now), "health": round(command.validation.health, 3),
                "callable": command.id in names, "rung": command.rung.value, "source": command.source.value,
                "params": [{"name": p.name, "type": p.ty.get("type"), "required": p.required} for p in command.params]})
        return {"site": site, "commands": commands, "withheld": len(known) - len(shown)}

    async def call(self, caller: Caller, tool: str, args: Mapping[str, Any], *,
                   max_age: float | None = None) -> dict[str, Any]:
        """A listed site tool, or a command id: the same grant and validation rules either way."""

        listed = await self.listed(caller)
        command = listed.get(tool) or next((c for c in listed.values() if c.id == tool), None)
        if command is None:
            raise Refused("unknown_tool", f"{tool!r} is not a command this caller may call; hydra_commands lists "
                          "them, and hydra_run can use a learned one behind its pause")
        entry = await self._entry(caller)
        self._check_args(command, args)
        origins = sorted(command.request_origins(), key=lambda o: (site_key(o) != command.site, o))
        result = await self.hydra.call(command.id, args, RunOptions(asked_by=entry.caller, max_age_s=max_age),
                                       target=origins[0] + "/" if origins else site_url(command.site))
        report = await self.report(result, prefix="r.")
        verdict = {RunStatus.VERIFIED: "passed", RunStatus.UNSURE: "unsure"}.get(result.status, "failed")
        expected = command.expected.model_dump(mode="json", exclude_none=True, exclude={"text"})
        report["postcondition"] = {"expect": expected, "verdict": None if result.status in _WAITING else verdict}
        return report

    @staticmethod
    def _check_args(command: Capability, args: Mapping[str, Any]) -> None:
        params = {p.name: p for p in command.params}
        if unknown := sorted(set(args) - set(params)):
            raise Refused("bad_argument", f"unknown arguments: {', '.join(unknown)}")
        if missing := sorted(n for n, p in params.items() if p.required and n not in args):
            raise Refused("bad_argument", f"no value for {', '.join(missing)}")
        for name, value in args.items():
            if errors := schema_errors(params[name].ty, value):
                raise Refused("bad_argument", f"{name}: {errors[0]}")

    async def resume(self, caller: Caller, pause_id: str, *, withdraw: bool = False) -> dict[str, Any]:
        """Collect what follows the person's answer, or withdraw the request. It cannot answer."""

        entry = await self._entry(caller)
        try:
            result = await self.hydra.resume(pause_id, withdraw=withdraw, asked_by=entry.caller)
        except ModelError as error:
            raise Refused("model", f"the model could not be used: {error}") from None
        except HydraError as error:  # an unknown, expired or foreign pause
            raise Refused(error.code, str(error)) from None
        return await self.report(result)

    async def admit(self, caller: Caller, url: str) -> dict[str, Any]:
        """Ask the person to admit the MCP server at ``url``; only their card makes its tools usable (§12.1.3)."""

        entry = await self._entry(caller)
        _, url = self._url(entry, url, "app")
        result = await self.hydra.admit(url, RunOptions(asked_by=entry.caller))
        return await self.report(result)

    # --- what waits for the person -----------------------------------------------

    async def pause_of(self, caller: Caller, pause_id: str) -> PauseRecord:
        """A pause of this caller's own run."""

        entry = await self._entry(caller)
        record = await self.hydra.store.get_pause(pause_id)
        task = await self.hydra.store.get_task(record.task) if record else None
        if record is None or task is None or task.asked_by.caller_id != entry.caller.caller_id:
            raise Refused("unknown_pause", "no such pause of yours")
        return record

    async def answered(self, caller: Caller, pause_id: str) -> bool:
        """Whether the person has settled this caller's pause, on their page or at their terminal."""

        record = await self.pause_of(caller, pause_id)
        if record.resolve(datetime.now(timezone.utc)).state is not PauseState.OPEN:
            return True
        return await self.person.wait(pause_id, timeout_s=0) is not None

    async def show_card(self, caller: Caller, pause_id: str) -> tuple[PauseRecord, str | None]:
        """Show the person the card of a waiting pause again: ``(pause, where it was shown)``."""

        record = await self.pause_of(caller, pause_id)
        if await self.answered(caller, pause_id):
            raise Refused("no_pause", "nothing waits for the person there")
        await self.person.present(record)
        return record, self.person.where(pause_id)

    # --- the result ---------------------------------------------------------------

    async def report(self, result: RunResult, *, prefix: str = "") -> dict[str, Any]:
        """The typed result every tool returns: status, values with their freshness header, and any pause."""

        values = []
        for value in result.answer.values if result.answer else ():
            record = await self.hydra.store.get_evidence(value.evidence)
            data = value.model_dump(mode="json", by_alias=True)
            name = value.name or ""
            values.append({"name": name.removeprefix(prefix), "value": data["value"], "class": data["class"],
                           "read_at": data["read_at"], "freshness": data["status"],
                           "fresh_until": data["fresh_until"], "evidence": value.evidence,
                           "url": record.source.url if record else None})
        causes = [c.model_dump(mode="json", exclude_none=True) for c in result.causes
                  if c.detail != "the answer is missing r"]  # a write that was not confirmed returns no record
        pauses = [self._pause(p) for p in result.pauses] if result.status in _WAITING else []
        return {
            "status": result.status.value,
            "asked_by": result.asked_by.caller,
            "verified_as_of": result.verified_as_of.isoformat(),
            "answer": result.answer.text if result.answer else "",
            "values": values,
            "causes": causes,
            "pause_id": pauses[0]["pause_id"] if pauses else None,
            "pauses": pauses,
            "cost": result.cost.model_dump(mode="json"),
            "learned": list(result.learned),
        }

    def _pause(self, record: PauseRecord) -> dict[str, Any]:
        command = f"hydra resume {record.id}" + (
            f" --store {shlex.quote(str(self.store_path))}" if self.store_path else "")
        reason = record.card.reason
        if reason in APPROVALS:
            shown = self.person.where(record.id)
            page = f"Hydra showed its approval page to the person {shown}; or they" if shown else "The person"
            how = f"Only the person can answer. {page} can run `{command}` on their computer, which opens that page."
        elif reason is PauseReason.CLARIFICATION:
            how = f"Only the person can answer: they run `{command}` at their own terminal."
        else:
            how = "This needs the person's own sign-in, which callers never use."
        return {"pause_id": record.id, "reason": reason.value, "card": card_text(record),
                "expires_at": record.expires_at.isoformat(),
                "how_to_answer": f"{how} Then call hydra_resume to collect the result."}
