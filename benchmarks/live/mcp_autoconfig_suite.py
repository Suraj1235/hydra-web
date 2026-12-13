"""O4's acceptance test: 30+ REAL public MCP servers, auto-configured end to end.

Sibling of ``offboard_suite.py`` and built to its conventions (repo-root
``sys.path`` insert, ``HYDRA_BENCH_OUT``-overridable append-only JSONL, a
positional comma-separated id filter that ERRORS on an unknown id, a row
builder split out so the file's own shape is testable without a live run).

WHAT IS BEING MEASURED, precisely:

    from a BARE SELECTOR a human pasted once into
    ``benchmarks/live/mcp_autoconfig_servers.py`` -- no config file written,
    no per-server code -- can Hydra resolve it, pin it, negotiate a transport,
    authenticate it from the H6 vault, compile its catalog, and then CALL A
    READ-ONLY TOOL AND GET A REAL ANSWER BACK?

**A HANDSHAKE IS NOT A PASS.** Everything before the call proves only that a
socket opened. Over-reporting is exactly what this file exists to prevent, so
a server that connects, lists its tools and then answers every call with
``isError`` is recorded FAIL and named. MEASURED, and the reason two roster
entries that admit with no credentials are kept: ``https://mcp.exa.ai/mcp``
(F09) handshakes AND answers -- a real pass -- while
``https://mcp.firecrawl.dev/mcp`` (F10) handshakes, lists three tools, and
then fails the call. A suite that stopped at the handshake would have scored
those two identically.

NO PER-SERVER CODE. The suite never branches on a server's name. It picks the
tool to call from the catalog with one rule
(:func:`choose_read_only_tool`), fills the arguments from the tool's own JSON
Schema with one rule (:func:`synthesize_arguments`), and judges the answer
with one rule (:func:`judge_response`). If a rule is wrong for a server, the
server is recorded as it actually behaved -- the rule is not bent to make a
number.

BOUNDS (vision consequence 3), every one named and enforced:

* :data:`ADMIT_TIMEOUT_S`     -- one selector's resolve+negotiate+catalog read
* :data:`CALL_TIMEOUT_S`      -- one tool call
* :data:`PER_SERVER_TIMEOUT_S`-- the whole server, admission and call together
* :data:`TOTAL_WALL_S`        -- the entire suite; what it has not reached is
  reported ``not_reached``, never silently dropped
* :data:`MAX_CALLS_PER_SERVER`-- ONE call. No server can inflate the run.
* :data:`MAX_TOOLS_RECORDED` / :data:`MAX_RESPONSE_CHARS` -- what one server
  can write into the results file

HONESTY OF THE HEADLINE. Five buckets, never merged:

    PASS               a read-only tool was called and answered for real
    FAIL               Hydra's problem: admitted but the call did not answer
    NEEDS_AUTH         the server demanded a credential the vault does not hold
    NO_READ_ONLY_TOOL  the server exposes nothing this suite may safely call
    LISTED_ONLY        nothing callable without arguments, but it answered an
                       argument-free resources/list or prompts/list
    ENVIRONMENTAL      somebody else's server, package or registry was broken

The headline is **PASS of REACHABLE**, where REACHABLE = PASS + FAIL. The
other three buckets are printed with every member named and its reason, so a
padded number is not constructible from this output.
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from mcp_autoconfig_servers import CANDIDATES, Candidate  # noqa: E402

OUT = pathlib.Path(
    os.environ.get("HYDRA_BENCH_OUT")
    or (pathlib.Path(__file__).resolve().parent / "mcp_autoconfig_results.jsonl")
)

# -- bounds -----------------------------------------------------------------

#: One selector's resolve + pin + transport negotiation + catalog read. The
#: measured worst case on a cold npm cache was 153s, so this is generous on
#: purpose: a timeout here must mean "dead", not "slow disk".
ADMIT_TIMEOUT_S = 240.0
#: One read-only tool call.
CALL_TIMEOUT_S = 90.0
#: The whole server. Admission and the call cannot sum past this.
PER_SERVER_TIMEOUT_S = 360.0
#: The entire suite. Overridable for a filtered run, never removable.
TOTAL_WALL_S = float(os.environ.get("HYDRA_MCP_SUITE_WALL_S") or 5400.0)
#: THE CAP ON WHAT ONE SERVER CAN CONTRIBUTE. Exactly one call, one row.
MAX_CALLS_PER_SERVER = 1
#: How many tool names one server may write into the results file.
MAX_TOOLS_RECORDED = 40
#: How much of a response is recorded. Enough to judge, bounded so one
#: chatty server cannot make the file unreadable.
MAX_RESPONSE_CHARS = 700
#: Refuse to start below this much free space on the launcher cache drive.
#: MEASURED, and the reason this check exists: ``npx``/``uvx`` filled the
#: system drive twice mid-run, and uv then reported "Failed to write to the
#: client cache" -- which arrives looking exactly like a dead upstream server
#: and turned three WORKING servers into false UNREACHABLEs. Roughly 100-200
#: MB per npx/uvx package, so a full roster wants headroom; run it in id
#: batches (the filter is positional) if the floor cannot be met at once.
MIN_FREE_BYTES = int(os.environ.get("HYDRA_MCP_SUITE_MIN_FREE_GIB") or 2) * 1024 ** 3

# -- the three rules --------------------------------------------------------

#: Tokens that make a tool ineligible NO MATTER WHAT THE SERVER ANNOTATES.
#: Mirrors ``mcp_app_bridge._side_effect_from_tool``'s own ordering: a third
#: party's ``readOnlyHint`` may make its tool MORE gated, never less. Matched
#: as whole tokens (split on non-alphanumerics), so ``open_nodes`` is not
#: denied by ``open`` appearing inside another word.
_DENY_TOKENS = frozenset(
    """
    add apply bash browse build buy call cancel checkout clean clear click
    clone close cmd command commit compile connect convert create deploy delete
    dialog download draw drop edit end eval evaluate exec execute export fill
    generate import index insert install invoke kill launch make merge move
    navigate order patch pay plot post press publish purchase push put rebase
    refresh reindex remove rename render reset resize restart revert run save
    screenshot select send session set shell simulate spawn start stop submit
    subscribe sync toggle trigger truncate type uninstall update upload watch
    write
    """.split()
)

#: Tokens that mark retrieval. Only consulted when the server annotated
#: NOTHING (``side_effect == "unknown"``); an explicit ``readOnlyHint: true``
#: is stronger evidence than a name and is honoured directly.
_READ_TOKENS = frozenset(
    """
    abstract about ask blame calculate capability check compute config content
    count describe detail diff doc documentation explain fetch find get graph
    help history info inspect lint list log lookup ls match node parse ping
    preview query read resolve retrieve schema search see show stat state
    status structure summarize summary test timestamp tool validate version
    view whoami wiki
    """.split()
)

#: Generic probe values for a REQUIRED parameter the schema itself does not
#: describe. Keyed on what the parameter MEANS, never on which server asked --
#: any server with a ``query`` parameter gets the same string. Ordered: the
#: first key found as a token (or, failing that, as a substring) of the
#: parameter name wins.
_PROBE_STRINGS: Tuple[Tuple[str, str], ...] = (
    ("timezone", "UTC"), ("tz", "UTC"),
    ("repository", "modelcontextprotocol/servers"),
    ("reponame", "modelcontextprotocol/servers"),
    ("repo", "modelcontextprotocol/servers"),
    ("owner", "modelcontextprotocol"), ("org", "modelcontextprotocol"),
    ("url", "https://example.com/"), ("uri", "https://example.com/"),
    ("link", "https://example.com/"), ("endpoint", "https://example.com/"),
    ("directory", "{SAFE_DIR}"), ("folder", "{SAFE_DIR}"),
    ("path", "{SAFE_DIR}"), ("dir", "{SAFE_DIR}"), ("root", "{SAFE_DIR}"),
    ("expression", "2+2"), ("formula", "2+2"),
    ("language", "en"), ("lang", "en"), ("locale", "en"),
    ("library", "react"), ("package", "react"),
    ("format", "text"),
    ("thought", "probe: is this server answering?"),
)
#: What any other required string gets. A neutral, public, non-mutating term.
_DEFAULT_PROBE_STRING = "model context protocol"

#: Response text that means the call did NOT answer. Anchored patterns only,
#: plus a short list of credential phrases -- an unanchored ``error:`` scan
#: over documentation search results is a false-positive machine.
_ERROR_ANCHORS = re.compile(
    r"^\s*(\{\s*\"error\"|mcp\s+error|error\b|errno\b|failed\b|failure\b|exception\b"
    r"|unauthorized\b|forbidden\b|traceback\b|tool\s+execution\s+failed)",
    re.IGNORECASE,
)
_CREDENTIAL_PHRASES = (
    "api key", "apikey", "api_key", "authentication required", "unauthenticated",
    "not authorized", "unauthorized", "access token", "please sign in",
    "requires authentication", "invalid token", "payment required",
)
#: Text that means OUR machine broke, not theirs. Reported loudly and never
#: laundered into "the server was down".
_LOCAL_BREAKAGE_MARKERS = (
    "failed to write to the client cache",
    "no space left on device",
    "there is not enough space on the disk",
    "enospc",
)

PASS = "PASS"
FAIL = "FAIL"
NEEDS_AUTH = "NEEDS_AUTH"
NO_READ_ONLY_TOOL = "NO_READ_ONLY_TOOL"
#: The server exposes no tool this suite may call with NO arguments, but it
#: ANSWERED an argument-free `resources/list` / `prompts/list` -- so it is alive
#: and speaking MCP, and nothing was called. Its own bucket on purpose: PASS
#: means "a read-only tool was called and answered", and folding a listing into
#: it would restore the inflation the zero-required-args ruling exists to stop
#: (12 of 27 passes had been obtained by inventing arguments).
LISTED_ONLY = "LISTED_ONLY"
ENVIRONMENTAL = "ENVIRONMENTAL"
NOT_REACHED = "NOT_REACHED"


#: A response this short answered, but proves little on its own. Recorded as
#: a SECOND number, never as the pass criterion -- ``{"results":[]}`` from
#: Microsoft Learn is a correct answer to an empty query and a weak proof that
#: the server works, and collapsing those two facts into one number is how a
#: benchmark starts lying in either direction.
SUBSTANTIVE_RESPONSE_CHARS = 64


def _tokens(name: str) -> List[str]:
    """Split a tool name into words -- ``camelCase`` included.

    MEASURED, and the reason the camel split is here: ``https://mcp.grep.app``
    exposes exactly one tool, ``searchGitHub``. Splitting on non-alphanumerics
    alone yields the single token ``searchgithub``, ``search`` never matches,
    and a working single-tool server was recorded ``no_read_only_tool``. Half
    the MCP ecosystem names tools in camelCase.
    """

    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(name or ""))
    return [part for part in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if part]


def _says_retrieval(parts: set) -> bool:
    """Does any word in this tool name mean "read"?

    Plural-tolerant, because ``mcp-nixos`` exposes ``nix_versions`` and an
    exact-match table would have recorded that server ``no_read_only_tool``
    over one trailing ``s``. Stemming is one character deep on purpose: a
    cleverer stemmer starts matching words nobody wrote.
    """

    for part in parts:
        if part in _READ_TOKENS or part.rstrip("s") in _READ_TOKENS:
            return True
    return False


def side_effect_of(tool: Dict[str, Any]) -> str:
    """The side-effect class, from the ONE owner that already decides this.

    ``mcp_app_bridge._side_effect_from_tool`` is what the capability IR and the
    mutation gate consume. A second opinion here would be a seventh parallel
    implementation of a question this repo already answers.
    """

    from hydra_aci.mcp_app_bridge import _side_effect_from_tool

    return _side_effect_from_tool(tool)


def synthesize_arguments(
    schema: Optional[Dict[str, Any]], *, safe_dir: str = ""
) -> Optional[Tuple[Dict[str, Any], str]]:
    """Fill a tool's REQUIRED parameters from its own JSON Schema.

    Returns ``(arguments, how)`` or ``None`` when a required parameter cannot
    honestly be filled -- in which case the tool is simply not chosen. ``how``
    is recorded per server so a reader can see whether the call was made with
    no arguments at all, with values the server itself declared, or with the
    suite's generic probe vocabulary.

    Order, strongest evidence first: ``const`` -> ``default`` -> ``enum[0]`` ->
    ``examples[0]`` -> a type-derived value. Only the last step consults
    :data:`_PROBE_STRINGS`, and that table is keyed on what a parameter MEANS,
    never on which server asked for it.
    """

    if schema is None:
        schema = {}
    if not isinstance(schema, dict):
        return None
    required = schema.get("required")
    required = [str(name) for name in required] if isinstance(required, list) else []
    if not required:
        return {}, "none"
    properties = schema.get("properties")
    properties = properties if isinstance(properties, dict) else {}

    arguments: Dict[str, Any] = {}
    declared = True
    for name in required:
        spec = properties.get(name)
        spec = spec if isinstance(spec, dict) else {}
        value, from_schema = _value_for(name, spec, safe_dir=safe_dir, depth=0)
        if value is _UNFILLABLE:
            return None
        declared = declared and from_schema
        arguments[name] = value
    return arguments, "schema" if declared else "probe_vocabulary"


class _Unfillable:
    def __repr__(self) -> str:  # pragma: no cover - debugging aid only
        return "<unfillable>"


_UNFILLABLE = _Unfillable()
#: A required object/array may nest. Bounded so a self-referential schema
#: cannot make synthesis recurse without end.
_MAX_SCHEMA_DEPTH = 4


def _value_for(
    name: str, spec: Dict[str, Any], *, safe_dir: str, depth: int
) -> Tuple[Any, bool]:
    """One parameter's value, and whether the SERVER supplied it."""

    if depth > _MAX_SCHEMA_DEPTH:
        return _UNFILLABLE, False
    for key in ("const", "default"):
        if key in spec:
            return spec[key], True
    for key in ("enum", "examples"):
        candidates = spec.get(key)
        if isinstance(candidates, list) and candidates:
            return candidates[0], True

    declared_type = spec.get("type")
    if isinstance(declared_type, list):
        declared_type = next((t for t in declared_type if t != "null"), None)
    if declared_type is None and isinstance(spec.get("anyOf"), list):
        for branch in spec["anyOf"]:
            if isinstance(branch, dict) and branch.get("type") not in (None, "null"):
                return _value_for(name, branch, safe_dir=safe_dir, depth=depth + 1)

    if declared_type == "boolean":
        return False, False
    if declared_type in ("integer", "number"):
        floor = spec.get("minimum")
        if isinstance(floor, (int, float)) and not isinstance(floor, bool):
            return (int(floor) if declared_type == "integer" else float(floor)), True
        return (1 if declared_type == "integer" else 1.0), False
    if declared_type == "array":
        items = spec.get("items")
        if isinstance(items, dict):
            value, from_schema = _value_for(name, items, safe_dir=safe_dir, depth=depth + 1)
            if value is not _UNFILLABLE:
                return [value], from_schema
        return _UNFILLABLE, False
    if declared_type == "object":
        # An object with its own required members is a shape only the server
        # knows. Guessing one is how a suite starts fabricating.
        if spec.get("required"):
            return _UNFILLABLE, False
        return {}, False
    if declared_type in (None, "string"):
        return _probe_string(name, safe_dir=safe_dir), False
    return _UNFILLABLE, False


def _probe_string(name: str, *, safe_dir: str) -> str:
    lowered = str(name or "").lower()
    parts = set(_tokens(lowered))
    for key, value in _PROBE_STRINGS:
        if key in parts:
            return value.replace("{SAFE_DIR}", safe_dir)
    for key, value in _PROBE_STRINGS:
        if key in lowered:
            return value.replace("{SAFE_DIR}", safe_dir)
    return _DEFAULT_PROBE_STRING


def choose_read_only_tool(
    catalog: Sequence[Dict[str, Any]], *, safe_dir: str = ""
) -> Optional[Dict[str, Any]]:
    """Pick ONE tool that is safe to call unattended, or ``None``.

    The rule, in order and with no exceptions per server:

    1. A tool whose name carries a :data:`_DENY_TOKENS` token is never called,
       whatever the server annotated. ``readOnlyHint: true`` on ``start`` does
       not make ``start`` read-only.
    2. A tool whose side effect (per the repo's own
       ``_side_effect_from_tool``) is mutation/destructive/financial is never
       called.
    3. Of what remains, a tool is eligible when the server annotated it
       read-only, or -- when the server annotated nothing -- when its name
       carries a retrieval token.
    4. Among eligible tools, prefer an explicit ``readOnlyHint`` over a name
       match, and no arguments over synthesized ones, then catalog order.
    """

    best: Optional[Tuple[Tuple[int, int, int], Dict[str, Any]]] = None
    for index, tool in enumerate(catalog or []):
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name") or "")
        if not name:
            continue
        parts = set(_tokens(name))
        if parts & _DENY_TOKENS:
            continue
        effect = side_effect_of(tool)
        if effect in ("mutation", "destructive", "financial"):
            continue
        annotated_read = effect == "read"
        if not annotated_read and not _says_retrieval(parts):
            continue
        synthesized = synthesize_arguments(tool.get("inputSchema"), safe_dir=safe_dir)
        if synthesized is None:
            continue
        arguments, how = synthesized
        if how != "none":
            # BINDING COUNCIL RULING: zero-required-args only. "Inventing an
            # argument makes verification a side effect" -- and the acceptance
            # bar this protects is "proven by calling a READ-ONLY tool", which an
            # invented argument quietly weakens.
            #
            # MEASURED across 54 servers: 12 of 27 passes were obtained this way.
            # `fetch.imageFetch(url='https://example.com/')` is the sharpest
            # case -- the probe makes a third party fetch a URL WE chose. The
            # same defect produced 5 of the 6 FAIL rows, which are argument
            # REJECTIONS rather than connection failures ("No session working
            # directory set", "Package 'react' not found").
            #
            # The ruled remedy is to call FEWER tools and prove liveness by
            # listing when no zero-argument tool exists -- never to synthesise
            # better arguments, which makes the probe more side-effecting.
            continue
        rank = (0 if annotated_read else 1, index)
        if best is None or rank < best[0]:
            best = (
                rank,
                {
                    "tool": name,
                    "arguments": arguments,
                    "args_source": how,
                    "side_effect": effect,
                    "annotated_read_only": annotated_read,
                },
            )
    return best[1] if best else None


def response_text(result: Any) -> str:
    """The human-readable text an MCP ``tools/call`` result carried."""

    if not isinstance(result, dict):
        return ""
    chunks: List[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("text"), str):
                chunks.append(item["text"])
            elif item.get("type"):
                chunks.append(f"<{item['type']}>")
    if not chunks and result.get("structuredContent") is not None:
        chunks.append(json.dumps(result["structuredContent"], ensure_ascii=False))
    return "\n".join(chunks)


def judge_response(result: Any) -> Tuple[bool, str]:
    """Did the call ANSWER? Silent wrongness is the worst outcome available.

    A JSON-RPC result that arrived is not the same as a server that works, so
    ``isError``, an empty body and an error/credential-shaped body are all
    failures with the reason named.
    """

    if not isinstance(result, dict):
        return False, f"response was {type(result).__name__}, not a JSON-RPC result object"
    text = response_text(result)
    if result.get("isError") is True:
        return False, f"server answered isError=true: {text[:200]!r}"
    if not text.strip() and result.get("structuredContent") is None:
        return False, "server answered with an empty body"
    head = text.strip()[:200]
    if _ERROR_ANCHORS.match(head):
        return False, f"response is error-shaped: {head[:160]!r}"
    lowered = head.lower()
    for phrase in _CREDENTIAL_PHRASES:
        if phrase in lowered:
            return False, f"response demands a credential: {head[:160]!r}"
    return True, f"{len(text)} chars of real content"


def expand_selector(selector: str, *, safe_dir: str = "", safe_db: str = "") -> str:
    """The only substitutions the roster gets, and all four are generic.

    ``{SAFE_DIR}``/``{SAFE_DB}`` are the suite's own scratch paths -- any
    server that wants a filesystem root or a database file gets the same one.
    ``{PYTHON}``/``{REPO}`` exist because a bare-command server cannot be
    named in a checked-in roster without a machine-specific absolute path.
    None of them is keyed on which server is being launched.
    """

    return (
        str(selector)
        .replace("{SAFE_DIR}", safe_dir)
        .replace("{SAFE_DB}", safe_db)
        .replace("{PYTHON}", sys.executable)
        .replace("{REPO}", str(_REPO_ROOT).replace("\\", "/"))
    )


#: How much of a `detail` string is kept, from each end. The WHAT is at the
#: front ("catalog read failed: MCPTransportError: ...") and the WHY is at the
#: back (the last frame of the child's traceback). MEASURED: a head-only
#: truncation recorded four official servers as dying of
#: ``File "<frozen runpy>", line 88`` -- the same uninformative prefix for all
#: four -- and cut off the ``ImportError`` line that actually named the cause.
DETAIL_HEAD_CHARS = 240
DETAIL_TAIL_CHARS = 420


def trim_detail(detail: Any) -> str:
    """Keep both ends of a failure string; the reason lives at the back."""

    text = str(detail or "")
    if len(text) <= DETAIL_HEAD_CHARS + DETAIL_TAIL_CHARS:
        return text
    return f"{text[:DETAIL_HEAD_CHARS]} ...(elided)... {text[-DETAIL_TAIL_CHARS:]}"


def _underlying_cause(exc: BaseException) -> str:
    """The redacted cause an ``MCPAppFailure`` carries but does not print.

    ``MCPAppExecutionError`` renders as ``MCP app 'firecrawl' failed to
    initialize`` -- true and useless. The transport-level reason is on the
    attached failure's ``details``, so a FAIL row says WHY instead of
    restating that something went wrong.
    """

    failure = getattr(exc, "failure", None)
    details = getattr(failure, "details", None)
    if isinstance(details, dict) and details:
        return " -- " + json.dumps(details, ensure_ascii=False, default=str)[:300]
    return ""


def is_local_breakage(detail: str) -> bool:
    """True when THIS machine broke (disk full), not the third party.

    Laundering a full disk into "their server was down" is the exact shape of
    over-reporting this file exists to prevent.
    """

    lowered = str(detail or "").lower()
    return any(marker in lowered for marker in _LOCAL_BREAKAGE_MARKERS)


# -- rows and summary -------------------------------------------------------


def build_result_row(
    *,
    candidate: Candidate,
    outcome: str,
    detail: str,
    admission: Optional[Any] = None,
    catalog: Sequence[Dict[str, Any]] = (),
    choice: Optional[Dict[str, Any]] = None,
    response: Any = None,
    wall_s: float = 0.0,
    admit_s: float = 0.0,
    call_s: float = 0.0,
    launched_selector: str = "",
) -> Dict[str, Any]:
    """The recorded row for one server -- every field O4 asked to see.

    Split out of :func:`run_one` for the same reason ``offboard_suite`` split
    its own: the file's shape must be testable without a live run.
    """

    pin = getattr(admission, "pin", None)
    text = response_text(response)
    row: Dict[str, Any] = {
        "id": candidate.id,
        "outcome": outcome,
        "selector": candidate.selector,
        # The roster entry is the identity; this is what was actually run
        # after {SAFE_DIR}/{PYTHON}/{REPO} expansion, so a row can be replayed.
        "launched_selector": launched_selector or candidate.selector,
        "author": candidate.author,
        "discovered_from": candidate.discovered_from,
        "coverage": candidate.coverage,
        # -- what admission negotiated
        "admission_status": getattr(admission, "status", None),
        "app_name": getattr(admission, "app_name", None),
        "transport": getattr(admission, "server_type", None),
        "endpoint": getattr(admission, "endpoint", None),
        "probed_endpoints": list(getattr(admission, "probed_endpoints", ()) or ()),
        "protocol_version": None,
        "pinned": pin.pinned_selector if pin else None,
        "pin_registry": pin.registry if pin else None,
        "pin_digest": pin.digest if pin else None,
        # -- auth
        "auth_kind": (
            "vault"
            if getattr(admission, "auth_source", None)
            else ("required" if getattr(admission, "missing_auth_keys", ()) else "none")
        ),
        "auth_resolved": bool(getattr(admission, "auth_source", None)),
        "auth_source": getattr(admission, "auth_source", None),
        "missing_auth_keys": list(getattr(admission, "missing_auth_keys", ()) or ()),
        # -- catalog and the call
        "tool_count": len(catalog),
        "tools": [str(t.get("name")) for t in catalog][:MAX_TOOLS_RECORDED],
        "tool_called": (choice or {}).get("tool"),
        "call_arguments": (choice or {}).get("arguments"),
        "args_source": (choice or {}).get("args_source"),
        "tool_side_effect": (choice or {}).get("side_effect"),
        "annotated_read_only": (choice or {}).get("annotated_read_only"),
        "response": text[:MAX_RESPONSE_CHARS],
        "response_chars": len(text),
        # A PASS says the call answered. This says whether the answer carried
        # anything. Both are printed; neither is allowed to stand in for the
        # other. See SUBSTANTIVE_RESPONSE_CHARS.
        "substantive": outcome == PASS and len(text) >= SUBSTANTIVE_RESPONSE_CHARS,
        "detail": trim_detail(detail),
        # -- time
        "wall_s": round(wall_s, 1),
        "admit_s": round(admit_s, 1),
        "call_s": round(call_s, 1),
    }
    return row


def summarize(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """The headline, in the only shape that cannot be padded."""

    buckets: Dict[str, List[str]] = {}
    for row in rows:
        buckets.setdefault(row["outcome"], []).append(row["id"])
    passed = len(buckets.get(PASS, ()))
    failed = len(buckets.get(FAIL, ()))
    reachable = passed + failed
    return {
        "pass": passed,
        "fail": failed,
        "reachable": reachable,
        "needs_auth": len(buckets.get(NEEDS_AUTH, ())),
        "no_read_only_tool": len(buckets.get(NO_READ_ONLY_TOOL, ())),
        # NOT added to `reachable`: that denominator carries the claim "proven
        # by calling a read-only tool", and nothing was called here.
        "listed_only": len(buckets.get(LISTED_ONLY, ())),
        "environmental": len(buckets.get(ENVIRONMENTAL, ())),
        "not_reached": len(buckets.get(NOT_REACHED, ())),
        "candidates": len(rows),
        "substantive": sum(1 for row in rows if row.get("substantive")),
        "headline": f"{passed} of {reachable} reachable",
        "buckets": {key: sorted(value) for key, value in buckets.items()},
        "transports": sorted({r["transport"] for r in rows if r.get("transport")}),
        "authors_passing": sorted(
            {r["author"] for r in rows if r["outcome"] == PASS}
        ),
    }


# -- the live run -----------------------------------------------------------


def _sandbox_launcher_caches(root: pathlib.Path) -> Optional[pathlib.Path]:
    """OPT-IN: move npx/uvx's cache off the system drive.

    ``LOCALAPPDATA`` is one of the few keys ``build_child_environment`` passes
    through to a child, so setting it here reaches every launcher the suite
    starts without widening Hydra's own env allow-list by one name. Set
    ``HYDRA_MCP_SUITE_LOCALAPPDATA=<dir>`` to use it.

    OFF BY DEFAULT, and the measurement is the reason. An unattended run DID
    fill this machine's system drive twice, and uv's resulting "Failed to
    write to the client cache" reads exactly like a dead upstream server --
    so redirecting looks like the obvious fix. Measured on the redirected
    cache, ``npx -y @modelcontextprotocol/server-memory`` took **402s cold and
    125s warm**, against **5.5s** on the native cache. At 40+ candidates that
    trades a full disk for a suite that cannot finish inside any honest wall
    budget, which is a worse failure: it turns working servers into
    ENVIRONMENTAL timeouts. The floor check below plus
    :func:`is_local_breakage` handle the disk instead -- loudly, and without
    laundering our disk into somebody else's outage.
    """

    override = os.environ.get("HYDRA_MCP_SUITE_LOCALAPPDATA")
    if not override:
        return None
    cache = pathlib.Path(override)
    cache.mkdir(parents=True, exist_ok=True)
    os.environ["LOCALAPPDATA"] = str(cache)
    return cache


def _launcher_cache_root() -> pathlib.Path:
    """Where npx/uvx will actually write, so the floor is checked THERE."""

    local = os.environ.get("LOCALAPPDATA")
    if local and pathlib.Path(local).exists():
        return pathlib.Path(local)
    return pathlib.Path(os.environ.get("HOME") or pathlib.Path.home())


def _preflight(cache_root: pathlib.Path) -> None:
    """Refuse to produce a number the disk is going to corrupt."""

    free = shutil.disk_usage(str(cache_root)).free
    print(f"launcher cache: {cache_root}  free={free / 1024 ** 3:.1f} GiB")
    if free < MIN_FREE_BYTES:
        raise SystemExit(
            f"REFUSING TO RUN: {free / 1024 ** 3:.1f} GiB free at {cache_root}, below the "
            f"{MIN_FREE_BYTES / 1024 ** 3:.0f} GiB floor. npx/uvx would fail to write their "
            "caches partway through and every remaining server would be recorded "
            "unreachable for a reason that has nothing to do with the server."
        )


async def _listing_liveness(admitter: Any, app_name: str) -> Optional[str]:
    """Prove a server is alive using ONLY argument-free protocol calls.

    Returns a short description of what answered, or ``None`` when neither
    listing could be obtained. An EMPTY list counts as an answer: the question
    is "did this server respond to a read-only request", not "does it hold
    resources". Best-effort throughout -- a fallback that can fail the run would
    be worse than no fallback.
    """
    try:
        spec = admitter.bridge.specs[app_name]
        decision = admitter.trust_store.decision_for(spec.trust_subject())
        connection = await admitter._pool.get(spec, decision)
        transport = connection.transport
    except Exception:  # noqa: BLE001
        return None
    answered: List[str] = []
    for label, method in (("resources", "list_resources"), ("prompts", "list_prompts")):
        call = getattr(transport, method, None)
        if not callable(call):
            continue
        try:
            items = await asyncio.wait_for(call(), timeout=CALL_TIMEOUT_S)
        except Exception:  # noqa: BLE001 - a server may implement neither
            continue
        answered.append(f"{label}/list ({len(items or [])})")
    return " and ".join(answered) if answered else None


async def _read_catalog(admitter: Any, app_name: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """The compiled catalog and the protocol version actually negotiated."""

    from hydra_aci.mcp_app_bridge import MCPAppClient

    spec = admitter.bridge.specs[app_name]
    decision = admitter.trust_store.decision_for(spec.trust_subject())
    client = MCPAppClient(spec, decision, timeout=ADMIT_TIMEOUT_S, pool=admitter._pool)
    catalog = await client.list_tools()
    connection = await admitter._pool.get(spec, decision)
    version = getattr(connection.transport, "protocol_version", None)
    return list(catalog), version


async def run_one(candidate: Candidate, *, safe_dir: str, safe_db: str) -> Dict[str, Any]:
    """Auto-configure ONE server from its bare selector and call one tool."""

    from hydra_aci.mcp_admission import MCPAutoAdmitter

    selector = expand_selector(candidate.selector, safe_dir=safe_dir, safe_db=safe_db)
    started = time.perf_counter()
    admitter = MCPAutoAdmitter(timeout=ADMIT_TIMEOUT_S)
    admission = None
    catalog: List[Dict[str, Any]] = []
    choice: Optional[Dict[str, Any]] = None
    response: Any = None
    version: Optional[str] = None
    admit_s = 0.0
    call_s = 0.0
    outcome = FAIL
    detail = ""
    try:
        try:
            admit_started = time.perf_counter()
            admission = await asyncio.wait_for(
                admitter.admit(selector, env_keys=candidate.env_keys),
                timeout=ADMIT_TIMEOUT_S,
            )
            admit_s = time.perf_counter() - admit_started
        except asyncio.TimeoutError:
            outcome, detail = ENVIRONMENTAL, (
                f"nothing answered within ADMIT_TIMEOUT_S={ADMIT_TIMEOUT_S:.0f}s"
            )
            admit_s = time.perf_counter() - admit_started
        except Exception as exc:  # noqa: BLE001 - a broken selector is a result
            outcome, detail = FAIL, f"admit raised {type(exc).__name__}: {exc}"

        if admission is not None:
            detail = admission.detail
            if admission.status == "needs_auth":
                outcome = NEEDS_AUTH
            elif admission.status == "unreachable":
                outcome = ENVIRONMENTAL
            elif admission.status == "unresolvable":
                # A registry that 404s a package name is the registry telling
                # the truth; a resolver that cannot pin a real package is ours.
                outcome = ENVIRONMENTAL if "HTTP 404" in detail else FAIL
            else:
                try:
                    catalog, version = await asyncio.wait_for(
                        _read_catalog(admitter, admission.app_name), timeout=CALL_TIMEOUT_S
                    )
                except Exception as exc:  # noqa: BLE001
                    catalog, outcome = [], FAIL
                    detail = f"catalog re-read failed: {type(exc).__name__}: {exc}"
                if catalog:
                    choice = choose_read_only_tool(catalog, safe_dir=safe_dir)
                    if choice is None:
                        # THE RULED FALLBACK. Nothing is callable without
                        # arguments, and inventing one would make verification a
                        # side effect. `resources/list` and `prompts/list` take
                        # NO arguments and are read-only by definition, so they
                        # answer "is this server alive and speaking MCP" without
                        # the probe choosing any input at all.
                        #
                        # An EMPTY list is still an answer: MEASURED on DeepWiki,
                        # whose three tools all require `repoName` and which then
                        # returns zero resources and zero prompts. That server is
                        # genuinely unprovable by a tool call, and LISTED_ONLY
                        # records it truthfully rather than as a pass or a defect.
                        listed = await _listing_liveness(admitter, admission.app_name)
                        names = ", ".join(str(t.get("name")) for t in catalog[:8])
                        if listed is None:
                            outcome = NO_READ_ONLY_TOOL
                            detail = (
                                f"{len(catalog)} tools, none callable without "
                                f"invented arguments: {names}"
                            )
                        else:
                            outcome = LISTED_ONLY
                            detail = (
                                f"{len(catalog)} tools, none callable without "
                                f"invented arguments ({names}); server answered "
                                f"{listed}"
                            )
                    else:
                        call_started = time.perf_counter()
                        try:
                            response = await asyncio.wait_for(
                                admitter.bridge.call_tool(
                                    f"{admission.app_name}__{choice['tool']}",
                                    choice["arguments"],
                                ),
                                timeout=CALL_TIMEOUT_S,
                            )
                            ok, why = judge_response(response)
                            outcome, detail = (PASS if ok else FAIL), why
                        except asyncio.TimeoutError:
                            outcome, detail = FAIL, (
                                f"{choice['tool']} did not answer within "
                                f"CALL_TIMEOUT_S={CALL_TIMEOUT_S:.0f}s"
                            )
                        except Exception as exc:  # noqa: BLE001
                            outcome, detail = FAIL, (
                                f"{choice['tool']} raised {type(exc).__name__}: {exc}"
                                f"{_underlying_cause(exc)}"
                            )
                        call_s = time.perf_counter() - call_started
    finally:
        try:
            await asyncio.wait_for(admitter.aclose(), timeout=30)
        except Exception:  # noqa: BLE001
            pass

    if outcome != PASS and is_local_breakage(detail):
        outcome = ENVIRONMENTAL
        detail = f"LOCAL MACHINE, NOT THE SERVER -- {detail}"

    row = build_result_row(
        candidate=candidate,
        outcome=outcome,
        detail=detail,
        admission=admission,
        catalog=catalog,
        choice=choice,
        response=response,
        wall_s=time.perf_counter() - started,
        admit_s=admit_s,
        call_s=call_s,
        launched_selector=selector,
    )
    row["protocol_version"] = version
    print(
        f"[{candidate.id}] {outcome:18s} {row['transport'] or '-':16s} "
        f"tools={row['tool_count']:<3} call={row['tool_called'] or '-'} "
        f"wall={row['wall_s']}s"
    )
    print(f"    {selector}")
    print(f"    -> {row['detail'][:220]}")
    if row["response"]:
        print(f"    got: {row['response'][:200]!r}")
    return row


async def main() -> None:
    root = pathlib.Path(
        os.environ.get("HYDRA_MCP_SUITE_ROOT") or (OUT.parent / ".mcp-suite-scratch")
    )
    root.mkdir(parents=True, exist_ok=True)
    _sandbox_launcher_caches(root)
    _preflight(_launcher_cache_root())

    # LOAD-BEARING: a warm per-domain archive profile must never be able to
    # rescue a run. Pinned before anything imports HydraConfig.
    os.environ["HYDRA_ARCHIVE_DB"] = str(
        pathlib.Path(tempfile.mkdtemp(prefix="mcp_suite_")) / "archive.db"
    )

    safe = root / "scratch"
    safe.mkdir(parents=True, exist_ok=True)
    (safe / "hello.txt").write_text("hello from the hydra mcp suite\n", encoding="utf-8")
    safe_db = str(safe / "probe.db")

    only = set((sys.argv[1] if len(sys.argv) > 1 else "").split(",")) - {""}
    known = {item.id for item in CANDIDATES}
    unknown = only - known
    if unknown:
        print(f"unknown candidate id(s): {', '.join(sorted(unknown))}")
        print("ids are positional and comma-separated, e.g.\n"
              f"    python {sys.argv[0]} {sorted(known)[0]},{sorted(known)[1]}")
        print("known ids:\n  " + "\n  ".join(sorted(known)))
        raise SystemExit(2)

    selected = [item for item in CANDIDATES if not only or item.id in only]
    print(f"MCP AUTOCONFIG SUITE: {len(selected)} candidate server(s), "
          f"total wall budget {TOTAL_WALL_S:.0f}s\n")

    rows: List[Dict[str, Any]] = []
    deadline = time.monotonic() + TOTAL_WALL_S
    with OUT.open("a", encoding="utf-8") as handle:
        for candidate in selected:
            if time.monotonic() >= deadline:
                # NEVER silently dropped: an unreached candidate is recorded
                # as unreached, so the denominator stays honest.
                row = build_result_row(
                    candidate=candidate,
                    outcome=NOT_REACHED,
                    detail=f"TOTAL_WALL_S={TOTAL_WALL_S:.0f}s spent before this candidate",
                )
                print(f"[{candidate.id}] {NOT_REACHED}")
            else:
                try:
                    row = await asyncio.wait_for(
                        run_one(candidate, safe_dir=str(safe), safe_db=safe_db),
                        timeout=PER_SERVER_TIMEOUT_S,
                    )
                except asyncio.TimeoutError:
                    row = build_result_row(
                        candidate=candidate,
                        outcome=ENVIRONMENTAL,
                        detail=f"exceeded PER_SERVER_TIMEOUT_S={PER_SERVER_TIMEOUT_S:.0f}s",
                    )
                    print(f"[{candidate.id}] {ENVIRONMENTAL} (per-server timeout)")
            rows.append(row)
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            handle.flush()

    report = summarize(rows)
    print("\n" + "=" * 78)
    print(f"MCP AUTOCONFIG SUITE: PASS {report['headline']}  "
          f"(candidates {report['candidates']}; needs_auth {report['needs_auth']}, "
          f"no_read_only_tool {report['no_read_only_tool']}, "
          f"environmental {report['environmental']}, not_reached {report['not_reached']})")
    print(f"of the passes, {report['substantive']} returned >= "
          f"{SUBSTANTIVE_RESPONSE_CHARS} chars of content")
    print(f"transports negotiated: {', '.join(report['transports']) or '-'}")
    print(f"distinct authors passing: {len(report['authors_passing'])}")
    for bucket in (PASS, FAIL, NEEDS_AUTH, LISTED_ONLY, NO_READ_ONLY_TOOL, ENVIRONMENTAL, NOT_REACHED):
        members = [row for row in rows if row["outcome"] == bucket]
        if not members:
            continue
        print(f"\n-- {bucket} ({len(members)})")
        for row in members:
            print(f"   {row['id']:4s} {row['selector'][:58]:60s} {row['detail'][:110]}")
    print(f"\nrows appended to {OUT}")


if __name__ == "__main__":
    asyncio.run(main())
