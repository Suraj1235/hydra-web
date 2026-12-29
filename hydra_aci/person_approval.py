"""Only a person approves a paused financial or destructive call.

Any MCP tool can be called by the model, so a tool call can never be the
approval. Each paused call gets a page on 127.0.0.1 whose address holds a
one-time code. Hydra shows that address only to the person -- their web browser,
the terminal running Hydra, or Hydra's log -- and never puts it in a tool
result, notification or resource. The person approves or denies there; the
caller's ``hydra_approve`` then merely continues or cancels.

The page is rendered from the stored call itself (method, URL, arguments), not
from model-written text, and an approval covers exactly that pause: a new pause,
or a change to the stored call, needs a new approval.

Hydra's own fetcher and browser navigation refuse the page's port (see
``egress.reserve_person_only_port``). Out of reach of this guard: software
running as the same user, such as an agent with a shell or control of the
desktop, can do what the person can do.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs

from .egress import release_person_only_port, reserve_person_only_port

logger = logging.getLogger("hydra_aci.person_approval")

#: How long after the person approves the caller may still use the approval.
APPROVAL_VALID_SECONDS = 300.0
#: Bounds on what a caller that pauses repeatedly can push at the person.
_MAX_WAITING = 20
_REDELIVER_AFTER_SECONDS = 60.0
_BROWSER_INTERVAL_SECONDS = 30.0
_MAX_FORM_BYTES = 1024
#: The page's footer, unless the pause carries its own ``note``.
_NOTE = "Approval covers exactly this call. Credentials Hydra stores for the site are added when it is sent."

_last_browser_open = float("-inf")


def call_digest(record: Dict[str, Any]) -> str:
    """Fingerprint of the stored call that an approval covers."""
    kind = getattr(record.get("pending"), "kind", None)
    meta = record.get("tool_meta") or {}
    body = {
        "kind": str(getattr(kind, "value", kind)),
        "meta": {
            str(key): value
            for key, value in meta.items()
            if not str(key).startswith("_") or key == "_resume_tool_name"
        },
        "arguments": record.get("arguments") or {},
    }
    encoded = json.dumps(body, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _shown(value: Any) -> str:
    """*value* as text, with control and direction characters made visible."""
    if not isinstance(value, str):
        value = json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True, default=str)
    return "".join(
        ch.encode("unicode_escape").decode("ascii")
        if ch not in "\n\t" and unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
        else ch
        for ch in value
    )


def describe_call(record: Dict[str, Any], page_url: str = "") -> List[Tuple[str, str]]:
    """The rows the approval page shows, taken from the stored call."""
    meta = record.get("tool_meta") or {}
    arguments = record.get("arguments") or {}
    pending = record.get("pending")
    rows: List[Tuple[str, Any]] = [
        ("Tool", meta.get("_resume_tool_name") or getattr(pending, "tool_name", "")),
        ("Action", meta.get("action")),
    ]
    url = str(meta.get("url") or "")
    if url:
        # Here, not at the top: the harness core shows this page and must not load the old heads.
        from .action_executor import ActionExecutor, UnsafePathArgument

        method = str(meta.get("method") or "GET").upper()
        with contextlib.suppress(UnsafePathArgument):  # the executor refuses it
            url = ActionExecutor._apply_path_arguments(
                url, arguments, ActionExecutor._name_list(meta.get("path_params"))
            )
        query, body, headers = ActionExecutor._split_api_arguments(meta, arguments, method)
        graphql = ActionExecutor._build_graphql_payload(meta.get("graphql_operation"), arguments)
        rows += [
            ("Request", f"{method} {url}"),
            ("Query", query),
            ("Body", graphql if graphql is not None else body),
            ("Headers", headers),
        ]
    rows += [
        ("Button or field", meta.get("target_name")),
        ("Role", meta.get("role")),
        ("Page", page_url),
        ("All arguments", arguments),
    ]
    return [(label, _shown(value)) for label, value in rows if value]


def _open_browser(url: str, *, interval: float = _BROWSER_INTERVAL_SECONDS) -> bool:
    """Open *url* in the person's desktop browser, at most once per *interval* seconds."""
    global _last_browser_open
    if os.environ.get("HYDRA_APPROVAL_BROWSER", "1").strip().lower() in {"0", "false", "no"}:
        return False
    now = time.monotonic()
    if now - _last_browser_open < interval:
        return False
    try:
        if sys.platform == "win32":
            os.startfile(url)  # type: ignore[attr-defined]
        else:
            if sys.platform == "darwin":
                opener = shutil.which("open")
            elif os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
                opener = shutil.which("xdg-open")
            else:
                return False
            if not opener:
                return False
            # No shared stdio: anything printed would corrupt the stdio protocol.
            process = subprocess.Popen(
                [opener, url],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            # A quick failure (no browser) must not count as shown to the person.
            with contextlib.suppress(subprocess.TimeoutExpired):
                if process.wait(timeout=2) != 0:
                    return False
    except OSError:
        return False
    _last_browser_open = now
    return True


class NoApprovalSurface(RuntimeError):
    """Nothing can show the person the page without also showing the caller."""


def deliver_to_browser(url: str, summary: str) -> str:
    """For a stdio server: whoever starts it reads what it prints and its terminal, so the
    link goes to the person's browser or nowhere."""
    if _open_browser(url):
        return "in your web browser"
    raise NoApprovalSurface("No browser could be opened, so this cannot be approved here.")


def deliver_to_person(url: str, summary: str) -> str:
    """Show the approval link to the person only; return where, for the caller."""
    if _open_browser(url):
        return "in your web browser"
    # One line, escaped: page text must not forge lines or terminal codes.
    summary = " ".join(_shown(summary).split())
    message = f"\nHydra needs your approval: {summary}\n  Approve or deny at {url}\n\n"
    if os.name == "posix":
        with contextlib.suppress(OSError):
            with open("/dev/tty", "w", encoding="utf-8") as terminal:
                terminal.write(message)
            return "in the terminal running Hydra"
    sys.stderr.write(message)
    sys.stderr.flush()
    return "in Hydra's log"


@dataclass(eq=False)
class _Waiting:
    code: str
    record: Dict[str, Any]
    digest: str
    kind: str
    summary: str
    rows: List[Tuple[str, str]]
    screenshot: Optional[bytes]
    expires_at: float
    delivered_at: float = float("-inf")
    where: str = ""
    decision: str = ""  # "approved" or "denied" once the person answers
    decided_at: float = 0.0
    note: str = _NOTE
    approved_note: str = ""  # said on the page after a yes, instead of the default


class PersonApprovalGate:
    """Holds paused calls until the person answers on the loopback page."""

    def __init__(
        self,
        *,
        deliver: Optional[Callable[[str, str], str]] = None,
        port: Optional[int] = None,
    ) -> None:
        """*deliver(url, summary)* must reach the person and nobody else.
        *port* defaults to ``HYDRA_APPROVAL_PORT`` or any free port."""
        self.deliver = deliver or deliver_to_person
        if port is None:
            raw = os.environ.get("HYDRA_APPROVAL_PORT", "").strip()
            port = int(raw) if raw.isdigit() else 0
        self._port = port
        self._lock = threading.Lock()
        self._waiting: List[_Waiting] = []
        self._server: Optional[_ApprovalServer] = None

    # -- engine side ----------------------------------------------------

    def has(self, record: Dict[str, Any]) -> bool:
        with self._lock:
            return self._find(record) is not None

    def ask(
        self,
        record: Dict[str, Any],
        *,
        page_url: str = "",
        screenshot: Optional[bytes] = None,
    ) -> str:
        """Show the person a link for this paused call; return where it went.

        Asking again while it is unanswered re-shows the same link at most once
        a minute.
        """
        digest = call_digest(record)
        now = time.monotonic()
        pending = record.get("pending")
        expires_at = float(getattr(pending, "expires_at", now + 3600.0))
        if now >= expires_at:
            raise RuntimeError("This pause has expired.")
        with self._lock:
            self._waiting = [item for item in self._waiting if now < item.expires_at]
            item = self._find(record)
            if item is not None and (item.digest != digest or self._stale(item, now)):
                self._waiting.remove(item)
                item = None
            if item is None:
                if len(self._waiting) >= _MAX_WAITING:
                    raise RuntimeError("Too many approvals are already waiting for the person.")
                kind = getattr(getattr(pending, "kind", None), "value", "")
                item = _Waiting(
                    code=secrets.token_urlsafe(24),
                    record=record,
                    digest=digest,
                    kind=str(kind).removesuffix("_confirmation"),
                    summary=str(getattr(pending, "summary", "")),
                    rows=describe_call(record, page_url),
                    screenshot=screenshot,
                    expires_at=expires_at,
                    note=str(getattr(pending, "note", "") or _NOTE),
                    approved_note=str(getattr(pending, "approved_note", "") or ""),
                )
                self._waiting.append(item)
            elif item.decision or now - item.delivered_at < _REDELIVER_AFTER_SECONDS:
                return item.where
            item.delivered_at = now
        try:
            url = f"http://127.0.0.1:{self._start().server_address[1]}/approve/{item.code}"
            item.where = self.deliver(url, item.summary)
        except Exception:
            with self._lock:
                if item in self._waiting:
                    self._waiting.remove(item)
            raise
        return item.where

    def decision(self, record: Dict[str, Any]) -> Optional[str]:
        """``"approved"``, ``"denied"``, or ``None`` while there is no usable answer."""
        with self._lock:
            item = self._find(record)
            if item is None or not item.decision:
                return None
            if item.digest != call_digest(record) or self._stale(item, time.monotonic()):
                self._waiting.remove(item)
                return None
            return item.decision

    def retain(self, records: Iterable[Dict[str, Any]]) -> None:
        """Drop requests whose pause no longer exists, so their links go dead."""
        current = list(records)
        with self._lock:
            self._waiting = [
                item for item in self._waiting if any(item.record is r for r in current)
            ]

    def close(self) -> None:
        with self._lock:
            server, self._server = self._server, None
            self._waiting = []
        if server is not None:
            server.shutdown()
            server.server_close()
            release_person_only_port(server.server_address[1])

    # -- page side ------------------------------------------------------

    def _view(self, code: str) -> Tuple[int, str]:
        with self._lock:
            item = self._by_code(code)
            if item is None:
                return 404, "<h1>Nothing to approve here.</h1>"
            if time.monotonic() >= item.expires_at:
                return 410, "<h1>This request has expired.</h1>"
            if item.decision:
                return 200, f"<h1>Already {item.decision}.</h1>"
            return 200, _render(item)

    def _answer(self, code: str, decision: str) -> Tuple[int, str]:
        with self._lock:
            item = self._by_code(code)
            if item is None:
                return 404, "<h1>Nothing to approve here.</h1>"
            if time.monotonic() >= item.expires_at:
                return 410, "<h1>This request has expired.</h1>"
            if item.decision:
                return 409, f"<h1>Already {item.decision}.</h1>"
            item.decision = "approved" if decision == "approve" else "denied"
            item.decided_at = time.monotonic()
            approved_note = item.approved_note
        if decision == "approve":
            if approved_note:
                return 200, f"<h1>Approved.</h1><p>{html.escape(approved_note)}</p>"
            minutes = int(APPROVAL_VALID_SECONDS // 60)
            return 200, (
                "<h1>Approved.</h1><p>Now tell your assistant to continue. "
                f"The approval can be used once, within {minutes} minutes.</p>"
            )
        return 200, "<h1>Denied.</h1><p>Nothing will be sent.</p>"

    # -- internals ------------------------------------------------------

    def _find(self, record: Dict[str, Any]) -> Optional[_Waiting]:
        return next((item for item in self._waiting if item.record is record), None)

    def _by_code(self, code: str) -> Optional[_Waiting]:
        given = code.encode("utf-8", "replace")
        return next(
            (i for i in self._waiting if hmac.compare_digest(i.code.encode("ascii"), given)), None
        )

    @staticmethod
    def _stale(item: _Waiting, now: float) -> bool:
        if now >= item.expires_at:
            return True
        return item.decision == "approved" and now - item.decided_at > APPROVAL_VALID_SECONDS

    def _start(self) -> "_ApprovalServer":
        with self._lock:
            if self._server is None:
                try:
                    server = _ApprovalServer(("127.0.0.1", self._port), _ApprovalHandler)
                except OSError:
                    logger.warning("Approval port %s is busy; using another.", self._port)
                    server = _ApprovalServer(("127.0.0.1", 0), _ApprovalHandler)
                server.gate = self
                reserve_person_only_port(server.server_address[1])
                threading.Thread(
                    target=server.serve_forever, name="hydra-approval", daemon=True
                ).start()
                self._server = server
            return self._server


_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Hydra approval</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{{font:16px system-ui,sans-serif;max-width:52rem;margin:2rem auto;padding:0 1rem}}
th{{text-align:left;vertical-align:top;padding:.3rem 1rem .3rem 0}}
pre{{margin:0;white-space:pre-wrap;word-break:break-all}}img{{max-width:100%;border:1px solid #999}}
button{{font-size:1.1rem;padding:.5rem 1.5rem;margin-right:1rem}}</style>
</head><body>{body}</body></html>"""

#: ``same-origin`` (not ``no-referrer``) so the form posts with a real Origin.
_HEADERS = (
    ("Content-Type", "text/html; charset=utf-8"),
    ("Cache-Control", "no-store"),
    ("Referrer-Policy", "same-origin"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    (
        "Content-Security-Policy",
        "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    ),
)


def _render(item: _Waiting) -> str:
    rows = "".join(
        f"<tr><th>{html.escape(label)}</th><td><pre>{html.escape(value)}</pre></td></tr>"
        for label, value in item.rows
    )
    image = ""
    if item.screenshot:
        data = base64.b64encode(item.screenshot).decode("ascii")
        image = f'<p>The page Hydra is on:</p><img alt="page" src="data:image/jpeg;base64,{data}">'
    return (
        f"<h1>Approve this {html.escape(item.kind)} action?</h1>"
        f'<p style="white-space:pre-wrap">{html.escape(_shown(item.summary))}</p>'
        f"<table>{rows}</table>{image}"
        '<form method="post"><p><button name="decision" value="approve">Approve once</button>'
        '<button name="decision" value="deny">Deny</button></p></form>'
        f"<p>{html.escape(item.note)}</p>"
    )


class _ApprovalServer(ThreadingHTTPServer):
    daemon_threads = True
    gate: PersonApprovalGate


class _ApprovalHandler(BaseHTTPRequestHandler):
    server: _ApprovalServer
    server_version = "HydraApproval"
    sys_version = ""
    timeout = 30

    def log_message(self, format: str, *args: Any) -> None:
        """Silent: request lines contain the one-time code."""

    def do_GET(self) -> None:
        if not self._trusted():
            self._reply(403, "<h1>Forbidden</h1>")
            return
        self._reply(*self.server.gate._view(self._code()))

    def do_POST(self) -> None:
        if not self._trusted():
            self._reply(403, "<h1>Forbidden</h1>")
            return
        length = self.headers.get("Content-Length", "")
        if not length.isdigit() or int(length) > _MAX_FORM_BYTES:
            self._reply(400, "<h1>Bad request</h1>")
            return
        form = parse_qs(self.rfile.read(int(length)).decode("ascii", "replace"))
        decision = form.get("decision", [""])[0]
        if decision not in {"approve", "deny"}:
            self._reply(400, "<h1>Bad request</h1>")
            return
        self._reply(*self.server.gate._answer(self._code(), decision))

    def _trusted(self) -> bool:
        """Exact loopback Host (no DNS rebinding) and, if sent, our own Origin."""
        port = self.server.server_address[1]
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or hosts[0] not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            return False
        return self.headers.get("Origin") in (None, f"http://{hosts[0]}")

    def _code(self) -> str:
        return self.path[len("/approve/"):] if self.path.startswith("/approve/") else ""

    def _reply(self, status: int, body: str) -> None:
        page = _PAGE.format(body=body).encode("utf-8")
        self.send_response(status)
        for name, value in _HEADERS:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)
