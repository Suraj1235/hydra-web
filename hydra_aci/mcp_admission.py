"""Zero-config admission of upstream MCP servers (O4 rulings D1 + D4).

Before this module the ONLY route to an upstream MCP server was a config file
somebody hand-wrote on disk (``MCPAppBridge.from_config_paths`` is the class's
only constructor), and the shape nearly every published server ships with --
``npx -y @scope/server`` -- was refused outright, because a mutable package
selector cannot be bound to a durable trust identity
(:func:`hydra_aci.trust._package_selector`).

**D1 -- resolve-and-pin, not refuse.** Refusing the shape of nearly every real
config is a policy wall, and a wall is a defect. So an unpinned selector is
RESOLVED against the publishing registry to an exact version (plus the
registry's own integrity digest, recorded as evidence) and pinned into the
launch args *before anything is launched*. This resolver stands **in front of**
the existing rule; the rule is untouched and still refuses a mutable selector
on its own. That ordering is the whole security property, and
``tests/test_mcp_auto_admission.py`` asserts the real
(resolve..., launch...) sequence rather than assuming it.

What is deliberately NOT resolved: a semver RANGE (``@^1.0.0``). Substituting
``latest`` for a range silently changes what was asked for, so a range is
reported ``UNRESOLVABLE`` and never launched.

**D4 -- negotiate, don't be told.** A selector carries no ``type`` field. A
remote origin is probed for the endpoint that actually answers ``initialize``
(``/mcp``, then the given path, then ``/sse``, then ``/api/mcp`` -- at most
:data:`MAX_ENDPOINT_PROBES`); measured live, ``mcp.deepwiki.com`` answers only
at ``/mcp`` and 405s its own root, so "assume the URL you were handed is the
endpoint" does not survive contact with real servers. A local command is
stdio. Whether the winning endpoint frames its reply as a JSON document or as
an SSE stream is also observed rather than declared (deepwiki frames as SSE,
huggingface.co/mcp as JSON; both are ``streamable-http`` and
:class:`~hydra_aci.mcp_client.transports.StreamableHttpTransport` reads
either). The legacy GET-``/sse`` transport is NOT implemented and is not
pretended to be -- deepwiki answers it ``410 SSE transport is deprecated``,
so there is no live target to verify one against; a host offering only that
is reported ``UNREACHABLE`` naming the paths tried.

**D4 -- auth comes from the H6 vault and never touches a file.** A 401/403 (or
a ``WWW-Authenticate`` header) during negotiation means auth is required. The
token is looked up in :class:`~hydra_aci.heads.head6_vault.SecurityVault`
under names derived from the server's own identity
(:func:`_vault_key_candidates`) and, if found, injected as a request header on
the live transport only. **A SECRET IS NEVER WRITTEN INTO A CONFIG FILE** --
nor into an ``MCPAppSpec``, which is the object that gets rendered into
reports and hashed into a trust identity. When the vault has nothing the
server is reported ``NEEDS_AUTH``, naming every key it looked for; it is not
silently skipped, and it is not counted as configured.

**Trust is granted for THIS PROCESS.** The default trust store is in-memory
(``path=None``), so auto-admission never writes a durable operator decision to
disk. Pass ``trust_store=`` to opt into persistence.

**D2 carried.** Nothing here changes the split that keeps a third party's
prose useful for selection and denied as instruction: descriptions ride into
the capability IR via the existing ``MCPAppBridge.compile_tools``, so
``_filter_mcp_capabilities_by_goal`` matches on them exactly as it does for a
configured server.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit, urlunsplit

from .mcp_app_bridge import MCPAppBridge, MCPAppSpec
from .trust import (
    MCPArtifactVerificationError,
    MCPTrustDecision,
    MCPTrustStore,
    # The resolver must agree with the rule it stands in front of. Calling the
    # SAME predicate trust.py uses is what stops "already pinned?" here and
    # "eligible for trust?" there from drifting into two different answers.
    _is_exact_package_selector,
)

# -- statuses ---------------------------------------------------------------

#: The server handshook, its catalog was read, and it is in the bridge.
ADMITTED = "admitted"
#: The server demands credentials the vault does not hold. Reported, never
#: silently skipped, and never counted as configured.
NEEDS_AUTH = "needs_auth"
#: The selector could not be pinned to an exact artifact, so nothing launched.
UNRESOLVABLE = "unresolvable"
#: Nothing on the other end answered ``initialize``.
UNREACHABLE = "unreachable"

# -- bounds (every one of them named) ---------------------------------------

#: How many endpoint paths one remote origin is probed at before it is called
#: unreachable. Bounded because probing is a live request to someone else's
#: host, not a free local guess.
MAX_ENDPOINT_PROBES = 4
#: Per-request budget for a registry lookup.
REGISTRY_TIMEOUT_SECONDS = 10.0
#: Per-request budget for one ``initialize`` probe.
PROBE_TIMEOUT_SECONDS = 15.0
#: How many bytes of a probe response are read before it is judged.
MAX_PROBE_BYTES = 262_144

_NPM_LAUNCHERS = frozenset({"npx", "bunx", "pnpm"})
_PYPI_LAUNCHERS = frozenset({"uvx", "pipx"})
_LAUNCHERS = _NPM_LAUNCHERS | _PYPI_LAUNCHERS

_NPM_REGISTRY = "https://registry.npmjs.org"
_PYPI_REGISTRY = "https://pypi.org/pypi"

#: Characters an MCP app name may carry. ``__`` is the separator
#: ``_split_hydra_mcp_tool_name`` uses, so a name can never contain one.
_NAME_SANITIZE_RE = re.compile(r"[^a-z0-9]+")
#: Affixes publishers add that carry no identity ("server-memory" -> "memory").
_NAME_NOISE = ("mcp-server-", "server-", "mcp-", "-mcp-server", "-mcp", "-server")
#: A version-ish suffix that is neither an exact version nor a dist-tag.
_RANGE_MARKERS = ("^", "~", ">", "<", "*", "||", " - ", "x")

_INITIALIZE_PARAMS = {
    "protocolVersion": "2025-11-25",
    "capabilities": {},
    "clientInfo": {"name": "hydra-aci", "version": "1"},
}


# ---------------------------------------------------------------------------
# selector parsing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LaunchIntent:
    """What a bare selector string turned out to mean.

    ``kind`` is one of ``remote`` (an http(s) endpoint to negotiate),
    ``package`` (a registry package to pin, then launch through a launcher),
    or ``command`` (an executable already on disk -- trust hashes it directly,
    so there is nothing to pin).
    """

    kind: str
    command: Optional[str] = None
    args: List[str] = field(default_factory=list)
    url: Optional[str] = None
    raw: str = ""


def _split_tokens(selector: str) -> List[str]:
    """Split a selector into argv without mangling Windows paths.

    ``shlex.split`` in POSIX mode eats the backslashes in
    ``C:\\Python\\python.exe``; non-POSIX mode keeps them but leaves quotes
    attached, so they are stripped back off here.
    """

    tokens = shlex.split(selector, posix=False)
    return [token.strip('"').strip("'") for token in tokens if token.strip()]


def parse_selector(selector: str) -> LaunchIntent:
    """Turn one bare selector string into a :class:`LaunchIntent`.

    Nobody says which kind it is -- that is the point of D4. A bare package
    name is taken to be an npm package when it is scoped or path-shaped
    (``@scope/name``); an unscoped bare name is resolved against npm first and
    PyPI second by :meth:`MCPAutoAdmitter.resolve_pin`, which is a lookup, not
    a guess.
    """

    text = str(selector or "").strip()
    if not text:
        raise ValueError("empty MCP selector")
    lowered = text.lower()
    if lowered.startswith(("http://", "https://")):
        return LaunchIntent(kind="remote", url=text.rstrip("/") or text, raw=text)

    tokens = _split_tokens(text)
    if not tokens:
        raise ValueError(f"unparseable MCP selector: {selector!r}")

    head = Path(tokens[0]).name.lower().removesuffix(".exe").removesuffix(".cmd")
    if head in _LAUNCHERS:
        return LaunchIntent(kind="package", command=tokens[0], args=tokens[1:], raw=text)
    if len(tokens) == 1 and not any(sep in tokens[0] for sep in ("\\", ":")) and "." not in Path(tokens[0]).name:
        # A bare package name: nobody types "npx" in a README's install line
        # for a server they are about to name, and `-y` is what every published
        # MCP config uses so the launcher never blocks on an install prompt.
        return LaunchIntent(kind="package", command="npx", args=["-y", tokens[0]], raw=text)
    return LaunchIntent(kind="command", command=tokens[0], args=tokens[1:], raw=text)


def _selector_index(args: Sequence[str], launcher: str) -> Optional[int]:
    """Index of the package selector inside a launcher's args, or ``None``.

    Mirrors :func:`hydra_aci.trust._package_selector`'s own scan (skip the
    subcommand, skip flags, take the first bare token) so both read the same
    token as "the package".
    """

    candidates = list(args)
    offset = 0
    if launcher == "pnpm" and candidates and candidates[0] == "dlx":
        offset = 1
    if launcher == "pipx" and candidates and candidates[0] == "run":
        offset = 1
    for index in range(offset, len(candidates)):
        item = candidates[index]
        if item and not item.startswith("-"):
            return index
    return None


def _launcher_name(command: Optional[str]) -> str:
    return Path(command or "").name.lower().removesuffix(".exe").removesuffix(".cmd")


def _split_npm_selector(selector: str) -> Tuple[str, str]:
    """Split ``@scope/name@version`` into ``(package, version)``."""

    if selector.startswith("@"):
        scope, _, rest = selector.partition("/")
        package, separator, version = rest.partition("@")
        return (f"{scope}/{package}", version if separator else "")
    package, separator, version = selector.partition("@")
    return (package, version if separator else "")


def _split_pypi_selector(selector: str) -> Tuple[str, str]:
    package, separator, version = selector.partition("==")
    return (package, version if separator else "")


def _looks_like_a_range(version: str) -> bool:
    return any(marker in version for marker in _RANGE_MARKERS)


# ---------------------------------------------------------------------------
# naming and vault keys
# ---------------------------------------------------------------------------


def _app_name_for(intent: LaunchIntent) -> str:
    """Derive a stable, tool-name-safe app name from a selector."""

    if intent.kind == "remote":
        host = (urlsplit(intent.url or "").hostname or "mcp").lower()
        labels = [label for label in host.split(".") if label]
        for noise in ("www", "mcp", "api", "server"):
            if len(labels) > 1 and labels[0] == noise:
                labels = labels[1:]
        raw = labels[0] if labels else "mcp"
    else:
        launcher = _launcher_name(intent.command)
        index = _selector_index(intent.args, launcher) if launcher in _LAUNCHERS else None
        if index is not None:
            selector = intent.args[index]
            package = (
                _split_npm_selector(selector)[0]
                if launcher in _NPM_LAUNCHERS
                else _split_pypi_selector(selector)[0]
            )
            raw = package.split("/")[-1]
        else:
            raw = Path(intent.command or "mcp").stem
    raw = raw.lower()
    for noise in _NAME_NOISE:
        if noise.startswith("-"):
            raw = raw[: -len(noise)] if raw.endswith(noise) else raw
        elif raw.startswith(noise):
            raw = raw[len(noise) :]
    name = _NAME_SANITIZE_RE.sub("_", raw).strip("_")
    return name or "mcp_app"


def _vault_key_candidates(app_name: str, *, host: Optional[str] = None) -> Tuple[str, ...]:
    """Vault key names to look for, derived from the server's own identity.

    Deliberately a short, ordered, DERIVED list rather than a scan of the
    vault: a lookup that tried every key in the vault would hand one server's
    credential to another.
    """

    def _upper(value: str) -> str:
        return re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_").upper()

    base = _upper(app_name)
    names = [
        f"MCP_{base}_TOKEN",
        f"MCP_{base}_API_KEY",
        f"{base}_MCP_TOKEN",
        f"{base}_TOKEN",
        f"{base}_API_KEY",
    ]
    if host:
        # ``mcp.linear.app`` would otherwise stutter into MCP_MCP_LINEAR_APP_TOKEN.
        host_base = _upper(host).removeprefix("MCP_")
        if host_base and host_base != base:
            names.extend([f"MCP_{host_base}_TOKEN", f"{host_base}_TOKEN"])
    seen: set[str] = set()
    ordered: List[str] = []
    for name in names:
        if name and name not in seen:
            seen.add(name)
            ordered.append(name)
    return tuple(ordered)


# ---------------------------------------------------------------------------
# results
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PinnedArtifact:
    """An exact, launchable artifact resolved from a mutable selector."""

    launcher: str
    registry: str
    package: str
    version: str
    digest: Optional[str]
    original_selector: str
    pinned_selector: str
    pinned_args: Tuple[str, ...]
    already_pinned: bool = False

    def to_safe_dict(self) -> Dict[str, Any]:
        return {
            "launcher": self.launcher,
            "registry": self.registry,
            "package": self.package,
            "version": self.version,
            "digest": self.digest,
            "original_selector": self.original_selector,
            "pinned_selector": self.pinned_selector,
            "already_pinned": self.already_pinned,
        }


@dataclass(frozen=True)
class AdmissionOutcome:
    """What happened to one selector. Never a bare bool: a wall, an unpinnable
    selector and a dead host are three different answers and an operator has
    to be able to tell them apart."""

    selector: str
    status: str
    app_name: str
    detail: str
    server_type: Optional[str] = None
    endpoint: Optional[str] = None
    pin: Optional[PinnedArtifact] = None
    tool_count: int = 0
    server_info: Dict[str, Any] = field(default_factory=dict)
    probed_endpoints: Tuple[str, ...] = ()
    #: ``vault:<KEY>`` when a credential was resolved -- the KEY NAME only.
    #: The secret itself never leaves the live transport.
    auth_source: Optional[str] = None
    missing_auth_keys: Tuple[str, ...] = ()

    @property
    def admitted(self) -> bool:
        return self.status == ADMITTED

    def to_safe_dict(self) -> Dict[str, Any]:
        return {
            "selector": self.selector,
            "status": self.status,
            "app_name": self.app_name,
            "detail": self.detail,
            "server_type": self.server_type,
            "endpoint": self.endpoint,
            "pin": self.pin.to_safe_dict() if self.pin else None,
            "tool_count": self.tool_count,
            "server_info": dict(self.server_info),
            "probed_endpoints": list(self.probed_endpoints),
            "auth_source": self.auth_source,
            "missing_auth_keys": list(self.missing_auth_keys),
        }


@dataclass(frozen=True)
class AdmissionReport:
    outcomes: Tuple[AdmissionOutcome, ...] = ()

    @property
    def admitted_count(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status == ADMITTED)

    @property
    def needs_auth_count(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status == NEEDS_AUTH)

    def to_safe_dict(self) -> Dict[str, Any]:
        return {
            "admitted": self.admitted_count,
            "needs_auth": self.needs_auth_count,
            "outcomes": [outcome.to_safe_dict() for outcome in self.outcomes],
        }


class _ProbeResult:
    __slots__ = ("status_code", "headers", "body", "error")

    def __init__(self, *, status_code: int = 0, headers: Optional[Dict[str, str]] = None,
                 body: bytes = b"", error: str = "") -> None:
        self.status_code = status_code
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self.body = body
        self.error = error

    @property
    def wants_auth(self) -> bool:
        return self.status_code in (401, 403) or "www-authenticate" in self.headers

    def initialize_result(self) -> Optional[Dict[str, Any]]:
        """The JSON-RPC ``result`` this probe carried, whichever framing it used."""

        if not (200 <= self.status_code < 300):
            return None
        text = self.body.decode("utf-8", errors="replace")
        payloads: List[str] = []
        if "text/event-stream" in self.headers.get("content-type", ""):
            for line in text.splitlines():
                if line.startswith("data:"):
                    payloads.append(line[len("data:") :].strip())
        else:
            payloads.append(text)
        for payload in payloads:
            try:
                message = json.loads(payload)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(message, dict) and isinstance(message.get("result"), dict):
                return message["result"]
        return None


# ---------------------------------------------------------------------------
# the admitter
# ---------------------------------------------------------------------------


class MCPAutoAdmitter:
    """Admit upstream MCP servers from bare selectors, with no config file.

    Owns an :class:`~hydra_aci.mcp_app_bridge.MCPAppBridge` whose connection
    pool is built with a transport factory that injects per-identity auth
    headers held only in this object's memory -- which is how a vault-resolved
    credential reaches a live session without ever entering a spec, a report
    or a file.
    """

    def __init__(
        self,
        *,
        trust_store: Optional[MCPTrustStore] = None,
        vault: Optional[Any] = None,
        egress_policy: Optional[Any] = None,
        fetch: Optional[Callable[..., Any]] = None,
        timeout: float = 8.0,
    ) -> None:
        self.timeout = float(timeout)
        self.vault = vault
        # In-memory by default: auto-admission grants trust for THIS process,
        # never a durable operator decision written to disk.
        self.trust_store = trust_store if trust_store is not None else MCPTrustStore(path=None)
        self._egress_policy = egress_policy
        self._fetch = fetch
        #: identity_id -> request headers. The only place a resolved secret
        #: lives, and it dies with this object.
        self._auth_headers: Dict[str, Dict[str, str]] = {}

        from .mcp_client.pool import ConnectionPool
        from .mcp_client.transports import transport_for_spec

        def _factory(spec: MCPAppSpec, decision: MCPTrustDecision, *, timeout: float):
            return transport_for_spec(
                spec,
                decision,
                timeout=timeout,
                extra_headers=self._auth_headers.get(decision.subject.identity_id),
            )

        self._pool = ConnectionPool(timeout=self.timeout, transport_factory=_factory)
        self.bridge = MCPAppBridge(
            [], timeout=self.timeout, trust_store=self.trust_store, pool=self._pool
        )

    # -- lifecycle ----------------------------------------------------------

    @property
    def configured_count(self) -> int:
        """Servers actually admitted. A ``NEEDS_AUTH`` server is NOT one."""

        return len(self.bridge.specs)

    async def aclose(self) -> None:
        await self.bridge.aclose()
        self._auth_headers.clear()

    # -- egress -------------------------------------------------------------

    def _egress(self) -> Any:
        if self._egress_policy is None:
            from .egress import EgressPolicy

            self._egress_policy = EgressPolicy()
        return self._egress_policy

    async def _http(self, method: str, url: str, **kwargs: Any) -> Any:
        """One bounded request through the egress choke point.

        Never a bare ``httpx`` call: SSRF preflight, DNS pinning and the
        redirect discipline all live in ``EgressPolicy`` and a probe that goes
        around them is a hole in exactly the surface this module widens.
        """

        if self._fetch is not None:
            return await self._fetch(method, url, **kwargs)
        return await self._egress().fetch(method, url, **kwargs)

    # -- D1: resolve and pin ------------------------------------------------

    async def resolve_pin(
        self, command: Optional[str], args: Sequence[str]
    ) -> Optional[PinnedArtifact]:
        """Resolve a launcher's package selector to an exact version.

        Returns ``None`` when there is nothing to pin (not a launcher, or no
        bare package token). Raises :class:`MCPArtifactVerificationError` when
        the selector CANNOT honestly be pinned -- an unpublished package, or a
        semver range this resolver refuses to reinterpret.
        """

        launcher = _launcher_name(command)
        if launcher not in _LAUNCHERS:
            return None
        index = _selector_index(args, launcher)
        if index is None:
            return None
        selector = args[index]

        if _is_exact_package_selector(selector, launcher=launcher):
            package, version = (
                _split_pypi_selector(selector)
                if launcher in _PYPI_LAUNCHERS
                else _split_npm_selector(selector)
            )
            return PinnedArtifact(
                launcher=launcher,
                registry="(already pinned)",
                package=package,
                version=version,
                digest=None,
                original_selector=selector,
                pinned_selector=selector,
                pinned_args=tuple(args),
                already_pinned=True,
            )

        if launcher in _PYPI_LAUNCHERS:
            package, requested = _split_pypi_selector(selector)
            resolvers = [("pypi", package, requested)]
        else:
            package, requested = _split_npm_selector(selector)
            # An unscoped bare name could belong to either index. Ask npm
            # first, then PyPI -- a lookup, never a guess.
            resolvers = [("npm", package, requested)]
            if not package.startswith("@") and "/" not in package:
                resolvers.append(("pypi", package, requested))

        if requested and _looks_like_a_range(requested):
            raise MCPArtifactVerificationError(
                f"selector {selector!r} names a semver range, not a version; this "
                "resolver will not substitute 'latest' for a range -- pin it "
                "explicitly (e.g. name@1.2.3)"
            )

        errors: List[str] = []
        for registry, name, tag in resolvers:
            try:
                version, digest = await (
                    self._resolve_pypi(name, tag)
                    if registry == "pypi"
                    else self._resolve_npm(name, tag)
                )
            except MCPArtifactVerificationError as exc:
                errors.append(str(exc))
                continue
            pinned_selector = (
                f"{name}=={version}" if registry == "pypi" else f"{name}@{version}"
            )
            pinned_args = list(args)
            pinned_args[index] = pinned_selector
            return PinnedArtifact(
                launcher=launcher,
                registry=registry,
                package=name,
                version=version,
                digest=digest,
                original_selector=selector,
                pinned_selector=pinned_selector,
                pinned_args=tuple(pinned_args),
            )
        raise MCPArtifactVerificationError("; ".join(errors) or f"cannot pin {selector!r}")

    async def _resolve_npm(self, package: str, tag: str) -> Tuple[str, Optional[str]]:
        url = f"{_NPM_REGISTRY}/{package}"
        document = await self._registry_json(url, package)
        dist_tags = document.get("dist-tags") if isinstance(document, dict) else None
        versions = document.get("versions") if isinstance(document, dict) else None
        if not isinstance(dist_tags, dict) or not isinstance(versions, dict):
            raise MCPArtifactVerificationError(
                f"npm answered for {package!r} without dist-tags/versions"
            )
        version = dist_tags.get(tag or "latest")
        if not isinstance(version, str):
            raise MCPArtifactVerificationError(
                f"npm knows no dist-tag {tag or 'latest'!r} for {package!r} "
                f"(has: {', '.join(sorted(dist_tags)) or 'none'})"
            )
        dist = (versions.get(version) or {}).get("dist") if isinstance(versions.get(version), dict) else {}
        digest = None
        if isinstance(dist, dict):
            digest = dist.get("integrity") or (
                f"sha1:{dist['shasum']}" if dist.get("shasum") else None
            )
        return version, digest

    async def _resolve_pypi(self, package: str, tag: str) -> Tuple[str, Optional[str]]:
        if tag:
            raise MCPArtifactVerificationError(
                f"PyPI selector {package!r} carries a non-exact version specifier"
            )
        url = f"{_PYPI_REGISTRY}/{package}/json"
        document = await self._registry_json(url, package)
        info = document.get("info") if isinstance(document, dict) else None
        version = info.get("version") if isinstance(info, dict) else None
        if not isinstance(version, str) or not version:
            raise MCPArtifactVerificationError(f"PyPI answered for {package!r} with no version")
        digest = None
        urls = document.get("urls")
        if isinstance(urls, list):
            for entry in urls:
                sha256 = (entry or {}).get("digests", {}).get("sha256") if isinstance(entry, dict) else None
                if sha256:
                    digest = f"sha256:{sha256}"
                    break
        return version, digest

    async def _registry_json(self, url: str, package: str) -> Dict[str, Any]:
        try:
            response = await self._http(
                "GET",
                url,
                headers={"Accept": "application/json"},
                timeout=REGISTRY_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - reported, never swallowed
            raise MCPArtifactVerificationError(
                f"registry lookup for {package!r} failed: {type(exc).__name__}: {exc}"
            ) from None
        status = int(getattr(response, "status_code", 0))
        if status != 200:
            raise MCPArtifactVerificationError(
                f"registry answered HTTP {status} for {package!r} at {url}"
            )
        body = getattr(response, "body", b"") or b""
        try:
            document = json.loads(body.decode("utf-8", errors="replace"))
        except (json.JSONDecodeError, ValueError) as exc:
            raise MCPArtifactVerificationError(
                f"registry returned non-JSON for {package!r}: {exc}"
            ) from None
        if not isinstance(document, dict):
            raise MCPArtifactVerificationError(f"registry returned no object for {package!r}")
        return document

    # -- D4: negotiate the endpoint ----------------------------------------

    def _endpoint_candidates(self, url: str) -> List[str]:
        parsed = urlsplit(url)
        origin = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
        given = parsed.path.rstrip("/")
        ordered = []
        for path in ((given,) if given else ()) + ("/mcp", "/sse", "/api/mcp", "/"):
            candidate = f"{origin}{path}" if path and path != "/" else f"{origin}/"
            if candidate not in ordered:
                ordered.append(candidate)
        return ordered[:MAX_ENDPOINT_PROBES]

    async def _probe(self, url: str, headers: Optional[Dict[str, str]] = None) -> _ProbeResult:
        request_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        request_headers.update(headers or {})
        try:
            response = await self._http(
                "POST",
                url,
                headers=request_headers,
                content=json.dumps(
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": _INITIALIZE_PARAMS}
                ).encode("utf-8"),
                max_bytes=MAX_PROBE_BYTES,
                timeout=PROBE_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - a dead host is a result
            return _ProbeResult(error=f"{type(exc).__name__}: {exc}")
        return _ProbeResult(
            status_code=int(getattr(response, "status_code", 0)),
            headers=dict(getattr(response, "headers", {}) or {}),
            body=getattr(response, "body", b"") or b"",
        )

    # -- D4: auth from the vault -------------------------------------------

    def _vault_lookup(self, keys: Sequence[str], *, url: Optional[str], tool: str) -> Optional[Tuple[str, str]]:
        """Return ``(key_name, secret)`` for the first key the vault will
        release FOR THIS SCOPE, or ``None``."""

        if self.vault is None:
            return None
        for key in keys:
            try:
                allowed = self.vault.is_secret_allowed(key, url=url, tool=tool)
            except Exception:  # noqa: BLE001 - a vault that errors holds nothing
                continue
            if not allowed:
                continue
            try:
                secret = self.vault.get_secret(key, url=url, tool=tool)
            except Exception:  # noqa: BLE001
                continue
            if secret:
                return key, str(secret)
        return None

    # -- admission ----------------------------------------------------------

    async def admit(
        self,
        selector: str,
        *,
        name: Optional[str] = None,
        env_keys: Sequence[str] = (),
        launch_override: Optional[Sequence[str]] = None,
    ) -> AdmissionOutcome:
        """Admit one server from a bare selector. Never raises for a server's
        own failure -- every outcome is a reported status.

        ``launch_override`` replaces the resolved launcher command line while
        keeping the resolved pin on the spec's identity. It exists so a test
        can prove the resolve-before-launch ORDER without installing a package
        from the live registry on every run.
        """

        try:
            intent = parse_selector(selector)
        except ValueError as exc:
            return AdmissionOutcome(
                selector=str(selector), status=UNRESOLVABLE, app_name="", detail=str(exc)
            )
        app_name = str(name or _app_name_for(intent))

        if intent.kind == "remote":
            return await self._admit_remote(selector, intent, app_name)
        return await self._admit_local(selector, intent, app_name, env_keys, launch_override)

    async def admit_all(self, selectors: Sequence[str], **kwargs: Any) -> AdmissionReport:
        """Admit several selectors. One server's wall never stops another's
        admission -- that is the difference between a report and an exception."""

        outcomes = []
        for selector in selectors:
            outcomes.append(await self.admit(selector, **kwargs))
        return AdmissionReport(outcomes=tuple(outcomes))

    async def _admit_local(
        self,
        selector: str,
        intent: LaunchIntent,
        app_name: str,
        env_keys: Sequence[str],
        launch_override: Optional[Sequence[str]],
    ) -> AdmissionOutcome:
        # 1. PIN FIRST. Nothing below this line may run before it succeeds.
        pin: Optional[PinnedArtifact] = None
        try:
            pin = await self.resolve_pin(intent.command, intent.args)
        except MCPArtifactVerificationError as exc:
            return AdmissionOutcome(
                selector=selector,
                status=UNRESOLVABLE,
                app_name=app_name,
                detail=str(exc),
                server_type="stdio",
            )
        command = intent.command or ""
        args = list(pin.pinned_args) if pin else list(intent.args)
        if launch_override:
            command, args = str(launch_override[0]), [str(item) for item in launch_override[1:]]

        # 2. Auth (stdio's credentials are env bindings, resolved from the
        #    vault -- never read from, and never written to, a config file).
        resolved_env: Dict[str, str] = {}
        missing: List[str] = []
        auth_source: Optional[str] = None
        for key in env_keys:
            found = self._vault_lookup([key], url=None, tool=f"mcp_app.{app_name}")
            if found is None:
                missing.append(str(key))
            else:
                resolved_env[found[0]] = found[1]
                auth_source = auth_source or f"vault:{found[0]}"
        if missing:
            return AdmissionOutcome(
                selector=selector,
                status=NEEDS_AUTH,
                app_name=app_name,
                server_type="stdio",
                pin=pin,
                detail=(
                    f"{app_name!r} requires environment bindings the H6 vault does not "
                    f"hold: {', '.join(missing)}"
                ),
                missing_auth_keys=tuple(missing),
            )

        spec = MCPAppSpec(
            name=app_name,
            command=command,
            args=args,
            env=resolved_env,
            server_type="stdio",
            source=None,
            version=pin.version if pin else None,
            requested_env_keys=sorted(resolved_env),
        )
        return await self._finish(selector, spec, pin=pin, auth_source=auth_source)

    async def _admit_remote(
        self, selector: str, intent: LaunchIntent, app_name: str
    ) -> AdmissionOutcome:
        base = intent.url or ""
        host = urlsplit(base).hostname
        candidates = self._endpoint_candidates(base)
        probed: List[str] = []
        failures: List[str] = []
        walled: List[str] = []

        for endpoint in candidates:
            probed.append(endpoint)
            probe = await self._probe(endpoint)
            if probe.error:
                failures.append(f"{endpoint}: {probe.error}")
                continue
            if probe.wants_auth:
                walled.append(endpoint)
                continue
            result = probe.initialize_result()
            if result is None:
                failures.append(f"{endpoint}: HTTP {probe.status_code}")
                continue
            return await self._finish_remote(
                selector, app_name, endpoint, result, probed, auth=None
            )

        if walled:
            endpoint = walled[0]
            keys = _vault_key_candidates(app_name, host=host)
            found = self._vault_lookup(keys, url=endpoint, tool=f"mcp_app.{app_name}")
            if found is None:
                return AdmissionOutcome(
                    selector=selector,
                    status=NEEDS_AUTH,
                    app_name=app_name,
                    server_type="streamable-http",
                    endpoint=endpoint,
                    probed_endpoints=tuple(probed),
                    detail=(
                        f"{endpoint} demands credentials; the H6 vault holds none of "
                        f"{', '.join(keys)}. Store one there -- it must never be "
                        "written into a config file."
                    ),
                    missing_auth_keys=keys,
                )
            key, secret = found
            headers = {"Authorization": f"Bearer {secret}"}
            probe = await self._probe(endpoint, headers)
            result = probe.initialize_result()
            if result is None:
                return AdmissionOutcome(
                    selector=selector,
                    status=NEEDS_AUTH,
                    app_name=app_name,
                    server_type="streamable-http",
                    endpoint=endpoint,
                    probed_endpoints=tuple(probed),
                    detail=(
                        f"{endpoint} rejected the credential in vault key {key!r} "
                        f"(HTTP {probe.status_code})"
                    ),
                    missing_auth_keys=keys,
                )
            return await self._finish_remote(
                selector, app_name, endpoint, result, probed, auth=(key, headers)
            )

        return AdmissionOutcome(
            selector=selector,
            status=UNREACHABLE,
            app_name=app_name,
            probed_endpoints=tuple(probed),
            detail=(
                "no endpoint answered MCP initialize: " + "; ".join(failures)
                if failures
                else "no endpoint answered MCP initialize"
            ),
        )

    async def _finish_remote(
        self,
        selector: str,
        app_name: str,
        endpoint: str,
        server_result: Dict[str, Any],
        probed: Sequence[str],
        auth: Optional[Tuple[str, Dict[str, str]]],
    ) -> AdmissionOutcome:
        spec = MCPAppSpec(
            name=app_name,
            command="",
            args=[],
            server_type="streamable-http",
            source=None,
            url=endpoint,
        )
        server_info = server_result.get("serverInfo")
        return await self._finish(
            selector,
            spec,
            pin=None,
            auth_source=f"vault:{auth[0]}" if auth else None,
            auth_headers=auth[1] if auth else None,
            probed=tuple(probed),
            server_info=server_info if isinstance(server_info, dict) else {},
        )

    async def _finish(
        self,
        selector: str,
        spec: MCPAppSpec,
        *,
        pin: Optional[PinnedArtifact],
        auth_source: Optional[str],
        auth_headers: Optional[Dict[str, str]] = None,
        probed: Tuple[str, ...] = (),
        server_info: Optional[Dict[str, Any]] = None,
    ) -> AdmissionOutcome:
        """Approve the resolved identity and read the catalog through the
        ordinary bridge -- no second, weaker path to a live server."""

        try:
            subject = spec.trust_subject()
        except MCPArtifactVerificationError as exc:
            return AdmissionOutcome(
                selector=selector,
                status=UNRESOLVABLE,
                app_name=spec.name,
                server_type=spec.server_type,
                endpoint=spec.url,
                pin=pin,
                probed_endpoints=probed,
                detail=str(exc),
            )
        reason = (
            f"auto-admitted from selector {selector!r}"
            + (f" pinned to {pin.pinned_selector}" if pin and not pin.already_pinned else "")
        )
        decision = self.trust_store.approve(
            subject,
            approved_env_keys=tuple(spec.env),
            reason=reason,
            origin="auto_admit",
        )
        if auth_headers:
            self._auth_headers[subject.identity_id] = dict(auth_headers)

        self.bridge.specs[spec.name] = spec
        try:
            tools = await self.bridge._pool.get(spec, decision)
            catalog = await tools.transport.list_tools()
        except Exception as exc:  # noqa: BLE001 - a server that will not serve
            self.bridge.specs.pop(spec.name, None)
            self._auth_headers.pop(subject.identity_id, None)
            self.trust_store.revoke(subject)
            return AdmissionOutcome(
                selector=selector,
                status=UNREACHABLE,
                app_name=spec.name,
                server_type=spec.server_type,
                endpoint=spec.url,
                pin=pin,
                probed_endpoints=probed,
                detail=f"catalog read failed: {type(exc).__name__}: {exc}",
            )
        return AdmissionOutcome(
            selector=selector,
            status=ADMITTED,
            app_name=spec.name,
            server_type=spec.server_type,
            endpoint=spec.url,
            pin=pin,
            tool_count=len(catalog),
            server_info=dict(server_info or {}),
            probed_endpoints=probed,
            detail=f"{len(catalog)} tools admitted from {spec.name!r}",
            auth_source=auth_source,
        )


__all__ = [
    "ADMITTED",
    "NEEDS_AUTH",
    "UNREACHABLE",
    "UNRESOLVABLE",
    "AdmissionOutcome",
    "AdmissionReport",
    "LaunchIntent",
    "MCPAutoAdmitter",
    "PinnedArtifact",
    "parse_selector",
]
