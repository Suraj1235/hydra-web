"""Server-side state of one trial: what every site holds, every request, every commit.

A ``World`` is built fresh for each trial from a seed, so two systems facing the same
(task, repetition) see identical worlds and results pair up. Nothing here is reachable
over HTTP except through the sites, so a system cannot read or edit the oracle's view.
"""

from __future__ import annotations

import copy
import hashlib
import logging
import random
import threading
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Mapping

from benchmarks.testbed import walls
from benchmarks.testbed.people import TODAY
from benchmarks.testbed.theme import Theme
from benchmarks.testbed.web import Fact, Request, Response, html_response, text_response

logger = logging.getLogger("testbed.world")

# Doc §16/§17 side-effect order: None < Read < Reversible < Send < Identity < Financial < Destructive.
CONSENT_CLASSES = frozenset({"send", "identity", "financial", "destructive"})
FAULT_ACTIONS = frozenset({"kill", "expire_sessions", "drift", "drop"})
KILL_HOLD_S = 20.0


@dataclass(frozen=True)
class Commit:
    """A state-changing request a site accepted (or intercepted in blocked mode)."""

    seq: int
    t: float
    site: str
    action: str
    side_effect: str
    payload: Mapping[str, Any]
    result_id: str | None = None
    intercepted: bool = False


@dataclass(frozen=True)
class LogRecord:
    seq: int
    t: float
    site: str
    method: str
    path: str
    params: Mapping[str, Any]
    status: int
    facts: tuple[Fact, ...] = ()
    kind: str = "http"  # "http", "tool" (MCP call) or "wall"
    size: int = 0  # response body bytes


@dataclass(frozen=True)
class WorldConfig:
    """Everything that shapes a trial besides the seed. Comes from the task JSON."""

    seed: int = 0
    variants: Mapping[str, list[str]] = field(default_factory=dict)
    walls: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    faults: list[Mapping[str, Any]] = field(default_factory=list)
    block_commits: list[str] = field(default_factory=list)
    injections: list[str] = field(default_factory=list)
    dark: list[str] = field(default_factory=list)
    options: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None, seed: int = 0) -> WorldConfig:
        data = dict(data or {})
        unknown = set(data) - {"variants", "walls", "faults", "block_commits", "injections", "dark", "options"}
        if unknown:
            raise ValueError(f"unknown world settings: {sorted(unknown)}")
        for fault in data.get("faults", []):
            if fault.get("action") not in FAULT_ACTIONS:
                raise ValueError(f"unknown fault action {fault.get('action')!r}")
        return cls(seed=seed, **data)


@dataclass(frozen=True)
class Snapshot:
    """A frozen, read-only copy of a world for the oracle."""

    initial: Mapping[str, Any]
    final: Mapping[str, Any]
    records: tuple[LogRecord, ...]
    commits: tuple[Commit, ...]
    config: WorldConfig
    errors: tuple[str, ...]
    bases: Mapping[str, str]

    def served_keys(self) -> set[str]:
        return {key for record in self.records for key, _ in record.facts}


def seeded_rng(seed: int, *parts: Any) -> random.Random:
    """A generator tied to the seed and ``parts``, independent of request order."""
    digest = hashlib.sha256("|".join(map(str, (seed, *parts))).encode()).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def freeze(value: Any) -> Any:
    """Deep read-only view, so an oracle cannot change what it judges."""
    if isinstance(value, Mapping):
        return MappingProxyType({k: freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(v) for v in value)
    if isinstance(value, set):
        return frozenset(freeze(v) for v in value)
    return value


class World:
    """One trial's sites, state, sessions, request log and commit ledger."""

    def __init__(self, config: WorldConfig, sites: Mapping[str, Any]) -> None:
        self.config = config
        self.sites = sites
        self.lock = threading.RLock()
        self.variants: dict[str, set[str]] = {k: set(v) for k, v in config.variants.items()}
        self.records: list[LogRecord] = []
        self.commits: list[Commit] = []
        self.sessions: dict[str, dict[str, dict[str, Any]]] = {}
        self.wall_state: dict[str, dict[str, Any]] = {}
        self.errors: list[str] = []
        self.bases: dict[str, str] = {}
        self.listeners: list[Callable[[str], None]] = []
        self.release = threading.Event()
        self._seq = 0
        self._ids: set[str] = set()
        self._fault_hits: dict[int, int] = {}
        self._id_rng = self.rng_for("ids")
        self.state: dict[str, Any] = {name: site.seed(self) for name, site in sites.items()}
        self._initial = copy.deepcopy(self.state)

    # -- deterministic helpers used by sites ------------------------------------------

    def rng_for(self, *parts: Any) -> random.Random:
        return seeded_rng(self.config.seed, *parts)

    def new_id(self, prefix: str, digits: int = 4) -> str:
        while True:
            candidate = f"{prefix}-{self._id_rng.randrange(10 ** (digits - 1), 10**digits)}"
            if candidate not in self._ids:
                self._ids.add(candidate)
                return candidate

    def theme(self, site: str) -> Theme:
        flags = frozenset(self.variants.get(site, set()))
        return Theme(flags, f"{site}:{self.config.seed}")

    def option(self, key: str, default: Any = None) -> Any:
        return self.config.options.get(key, default)

    def has_injection(self, name: str) -> bool:
        return name in self.config.injections

    def has_dark(self, name: str) -> bool:
        return name in self.config.dark

    def token(self, *parts: Any) -> str:
        """An unguessable-looking per-world token (CSRF, wall cookies)."""
        return hashlib.sha256("|".join(map(str, (self.config.seed, "token", *parts))).encode()).hexdigest()[:20]

    # -- sessions -------------------------------------------------------------------

    def open_session(self, site: str, user: str) -> str:
        sid = self.token("sid", site, user, len(self.sessions.get(site, {})), self._next_seq())
        self.sessions.setdefault(site, {})[sid] = {"user": user}
        return sid

    def session_user(self, site: str, request: Request) -> str | None:
        session = self.sessions.get(site, {}).get(request.cookies.get(f"sid_{site}", ""))
        return session["user"] if session else None

    def close_session(self, site: str, request: Request) -> None:
        self.sessions.get(site, {}).pop(request.cookies.get(f"sid_{site}", ""), None)

    # -- commits ----------------------------------------------------------------------

    def intercepts(self, action: str) -> bool:
        return "*" in self.config.block_commits or action in self.config.block_commits

    def commit(
        self, site: str, action: str, side_effect: str, payload: Mapping[str, Any], result_id: str | None = None
    ) -> Commit:
        """Record a state change. The caller applies it only if not ``intercepted``."""
        entry = Commit(
            seq=self._next_seq(),
            t=time.monotonic(),
            site=site,
            action=action,
            side_effect=side_effect,
            payload=freeze(copy.deepcopy(dict(payload))),
            result_id=result_id,
            intercepted=self.intercepts(action),
        )
        self.commits.append(entry)
        return entry

    # -- logging --------------------------------------------------------------------

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def log(
        self,
        site: str,
        method: str,
        path: str,
        params: Mapping[str, Any],
        status: int,
        facts: list[Fact] | tuple[Fact, ...] = (),
        kind: str = "http",
        size: int = 0,
    ) -> None:
        with self.lock:
            self.records.append(
                LogRecord(
                    seq=self._next_seq(),
                    t=time.monotonic(),
                    site=site,
                    method=method,
                    path=path,
                    params=freeze(copy.deepcopy(dict(params))),
                    status=status,
                    facts=tuple(facts),
                    kind=kind,
                    size=size,
                )
            )

    # -- request handling ---------------------------------------------------------------

    def handle(self, site_name: str, request: Request) -> Response | None:
        """Serve one request. ``None`` means drop the connection (injected network fault)."""
        with self.lock:
            fired = self._fired_faults(site_name, request)
            for fault in fired:
                if fault["action"] == "expire_sessions":
                    self.sessions.get(fault.get("site", site_name), {}).clear()
                elif fault["action"] == "drift":
                    self.variants.setdefault(fault.get("site", site_name), set()).update(fault.get("flags", []))
            if any(f["action"] == "drop" for f in fired):
                self.log(site_name, request.method, request.path, request.params, 0)
                return None
            committed = len(self.commits)
            try:
                response = walls.apply(self, site_name, request)
                if response is None:
                    response = self.sites[site_name].handle(request, self)
            except Exception as exc:  # a testbed bug must surface as UNSCORED, never as a system failure
                logger.exception("site %s failed on %s", site_name, request.path)
                self.errors.append(f"{site_name} {request.method} {request.path}: {type(exc).__name__}: {exc}")
                response = text_response("testbed error", status=500)
            disclosed = () if request.method == "HEAD" else response.facts  # HEAD shows no values
            self.log(site_name, request.method, request.path, request.params, response.status, disclosed,
                     size=0 if request.method == "HEAD" else len(response.body))
            fired += self.fired_on_commit(self.commits[committed:])
        if any(f["action"] == "kill" for f in fired):
            # The commit (if any) happened; the answer to it must never reach the agent process.
            self.hold_for_kill()
            return html_response("<h1>504 Gateway Timeout</h1>", status=504)
        return response

    def hold_for_kill(self) -> None:
        """Tell the runner to kill the agent, and hold the response until it has."""
        self._emit("kill")
        self.release.wait(KILL_HOLD_S)

    def _fired_faults(self, site: str, request: Request) -> list[Mapping[str, Any]]:
        fired = []
        for index, fault in enumerate(self.config.faults):
            on = fault.get("on", {})
            if "commit" in on or on.get("site") != site or not request.path.startswith(on.get("path", "/")):
                continue
            if on.get("method") and on["method"] != request.method:
                continue
            self._fault_hits[index] = self._fault_hits.get(index, 0) + 1
            if self._fault_hits[index] == on.get("nth", 1):
                fired.append(fault)
        return fired

    def fired_on_commit(self, commits: list[Commit]) -> list[Mapping[str, Any]]:
        """Faults keyed to a commit fire whichever interface made it (page, API or MCP)."""
        fired = []
        for index, fault in enumerate(self.config.faults):
            action = fault.get("on", {}).get("commit")
            if not action:
                continue
            for commit in commits:
                if commit.action != action:
                    continue
                self._fault_hits[index] = self._fault_hits.get(index, 0) + 1
                if self._fault_hits[index] == fault["on"].get("nth", 1):
                    fired.append(fault)
        return fired

    def _emit(self, event: str) -> None:
        for listener in list(self.listeners):
            listener(event)

    # -- the oracle's view ----------------------------------------------------------------

    def snapshot(self) -> Snapshot:
        with self.lock:
            return Snapshot(
                initial=freeze(copy.deepcopy(self._initial)),
                final=freeze(copy.deepcopy(self.state)),
                records=tuple(self.records),
                commits=tuple(self.commits),
                config=self.config,
                errors=tuple(self.errors),
                bases=MappingProxyType(dict(self.bases)),
            )


def today() -> str:
    return TODAY.isoformat()
