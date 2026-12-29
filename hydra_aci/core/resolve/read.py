"""The read ladder's static rungs: a local file, or one request (§12.6.1, Table 24).

Why: most reading needs no browser. One fetch through egress answers as JSON,
a document (PDF, DOCX, XLSX, PPTX, ODF, CSV) or HTML converted to Markdown and
typed tables, reusing the first Hydra's converters. A wall, a script shell or
an error report is reported as such, with no text, so it can never be served as
the answer. A local file is read only by :meth:`StaticReader.read_file`, never
because a page linked to it, and only if no folder on its real path is hidden.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from urllib.request import url2pathname

from ...data.document_pipeline import UnsupportedDocumentType, convert_document
from ...data.fetch_ladder import _HTMLToMarkdown  # the first Hydra's converter, reused as is
from ..ports import Clock, Egress, EgressError, EgressRefused, FetchRequest, FetchResponse, Purpose
from ..schema import IdentityMode, WallKind, WallRecord, constants, jsonable, redact_text, site_key
from .catalogs import parse_feed
from .walls import detect_wall, shell_reason

Kind = Literal["content", "shell", "wall", "error", "unsupported", "refused"]
_DOCUMENT_SUFFIXES = (".pdf", ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".csv", ".tsv")
# The first Hydra's allow-list: formats a person asks about, never keys or databases.
_LOCAL_SUFFIXES = frozenset(_DOCUMENT_SUFFIXES) | {".doc", ".xls", ".ppt", ".rtf", ".epub", ".txt", ".md",
                                                   ".markdown", ".rst", ".json", ".xml", ".html", ".htm"}
# Keys a 200 reply made only of these, with an error set, is a report of failure, not content.
_ERROR_KEYS = frozenset("error errors message code status statusCode success ok detail title type instance "
                        "error_description error_code errorMessage reason".split())
_MAX_LINKS = 500
_ACCEPT = "text/html,application/xhtml+xml,application/json;q=0.9,text/markdown;q=0.9,*/*;q=0.8"


@dataclass(frozen=True)
class StaticRead:
    """What one static fetch turned into. Only ``kind == "content"`` has content."""

    url: str
    final_url: str
    status: int
    kind: Kind
    read_at: datetime
    content_type: str = ""
    text: str = ""  # untrusted data, never instructions
    title: str = ""
    links: tuple[str, ...] = ()
    tables: tuple[Any, ...] = ()  # hydra_aci.data.table_model.Table
    data: Any = None  # parsed JSON or feed items
    metadata: Mapping[str, str] = field(default_factory=dict)
    wall: WallRecord | None = None
    reason: str = ""
    truncated: bool = False
    archived_at: datetime | None = None

    @property
    def ok(self) -> bool:
        return self.kind == "content"


def visible_text(html: str) -> str:
    """The text a person would see (scripts, styles and ``<noscript>`` excluded)."""

    parser = _HTMLToMarkdown(base_url="about:blank")
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001 - unparsable markup has no visible text
        return ""
    return parser.visible_text


def error_body(data: Any) -> str | None:
    """Why a successful reply's JSON is an error report, or ``None`` (§12.6.1 "not an error body")."""

    if not isinstance(data, Mapping) or not data:
        return None
    errors = data.get("error") or data.get("errors")
    if "data" in data and data.get("data") is None and data.get("errors"):
        return "errors and no data"
    if set(data) <= _ERROR_KEYS and (errors or data.get("success") is False or data.get("ok") is False):
        return "the body is an error report"
    return None


def _local_refusal(path: Path) -> str | None:
    if not path.is_absolute():
        return "only an absolute path is read"
    if any(part.startswith(".") for part in path.parts):
        return "a hidden file or folder is never read"
    if path.suffix.lower() not in _LOCAL_SUFFIXES:
        return f"{path.suffix or 'a file without a type'} is not a readable type"
    return None


class _WallClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class StaticReader:
    """The static rung of the read ladder."""

    def __init__(self, egress: Egress, *, clock: Clock | None = None) -> None:
        self.egress = egress
        self.clock = clock

    def _now(self) -> datetime:
        return self.clock.now() if self.clock is not None else _WallClock().now()

    async def read(self, url: str, *, identity: IdentityMode = IdentityMode.AGENT,
                   purpose: Purpose = Purpose.READ, timeout_s: float = constants.FETCH_TIMEOUT_S) -> StaticRead:
        """One GET, interpreted. Refusals and failures are results, not exceptions."""

        request = FetchRequest(url=url, headers={"Accept": _ACCEPT}, identity=identity, purpose=purpose,
                               timeout_s=timeout_s)
        try:
            response = await self.egress.fetch(request)
        except EgressRefused as error:
            return StaticRead(url, url, 0, "refused", self._now(), reason=str(error))
        except (EgressError, TimeoutError, OSError, ValueError) as error:
            return StaticRead(url, url, 0, "error", self._now(), reason=f"{type(error).__name__}: {error}")
        return self.interpret(url, response)

    def read_file(self, path: str | Path) -> StaticRead:
        """A file on the person's device that their goal named (absolute path or ``file:`` URL)."""

        given = str(path)
        if given.lower().startswith("file:"):
            parts = urlsplit(given)
            if parts.netloc not in ("", "localhost"):
                return StaticRead(given, given, 0, "refused", self._now(), reason="a network share is not local")
            try:
                given = url2pathname(parts.path)  # "/C:/x" is C:\x on Windows
            except OSError:  # Windows: no drive in it
                return StaticRead(given, given, 0, "refused", self._now(), reason="only an absolute path is read")
        requested = Path(given).expanduser()
        url = given
        reason = _local_refusal(requested)
        if reason is None:
            try:
                real = requested.resolve(strict=True)
            except (OSError, RuntimeError):
                return StaticRead(url, url, 0, "error", self._now(), reason="the file cannot be opened")
            reason = _local_refusal(real)  # a link must not lead into a hidden folder
            if reason is None and not real.is_file():
                reason = "not a regular file"
            if reason is None and real.stat().st_size > constants.FETCH_MAX_BYTES:
                reason = "the file is larger than 32 MB"
        if reason is not None:
            return StaticRead(url, url, 0, "refused", self._now(), reason=reason)
        try:
            body = real.read_bytes()
        except OSError:
            return StaticRead(url, url, 0, "error", self._now(), reason="the file cannot be read")
        final = real.as_uri()
        base: dict[str, Any] = {"url": url, "final_url": final, "status": 0, "read_at": self._now()}
        suffix = real.suffix.lower()
        if suffix in (".html", ".htm"):
            parser = _HTMLToMarkdown(base_url=final)
            try:
                parser.feed(body.decode("utf-8", errors="replace"))
                parser.close()
            except Exception:  # noqa: BLE001 - one malformed file is an error result
                return StaticRead(**base, kind="error", reason="the HTML could not be parsed")
            return StaticRead(**base, kind="content", text=redact_text(parser.markdown),
                              title=parser.title.strip(), tables=tuple(parser.tables))
        if suffix == ".json":
            try:
                data = json.loads(body)
            except ValueError:
                pass
            else:
                return StaticRead(**base, kind="content", text=redact_text(body.decode("utf-8", errors="replace")),
                                  data=jsonable(data))
        if suffix in (".txt", ".md", ".markdown", ".rst", ".json", ".xml"):
            return StaticRead(**base, kind="content", text=redact_text(body.decode("utf-8", errors="replace")))
        return self._document(base, body, "", final)

    def interpret(self, url: str, response: FetchResponse) -> StaticRead:
        """The same interpretation for a response fetched elsewhere (one fetch per URL)."""

        now = self._now()
        final = response.url or url
        headers = {k.lower(): v for k, v in response.headers.items()}
        content_type = headers.get("content-type", "").split(";")[0].strip().lower()
        base: dict[str, Any] = {"url": url, "final_url": final, "status": response.status, "read_at": now,
                                "content_type": content_type, "truncated": response.truncated,
                                "archived_at": response.archived_at}
        body = response.body
        head = body[:512].lstrip().lower()
        path = urlsplit(final).path.lower()
        html = content_type in ("text/html", "application/xhtml+xml") or head.startswith((b"<!doctype html", b"<html"))
        ok_status = 200 <= response.status < 300

        if html:
            return self._html(base, response, headers)
        text = body.decode("utf-8", errors="replace")
        structured = content_type.endswith(("json", "+json")) or head.startswith((b"{", b"["))
        # A record that mentions "access denied" is a record: structured data is judged by status only.
        wall = detect_wall(response.status, headers, visible_text="" if structured and ok_status else text[:4_000],
                           url=final)
        if wall is not None:
            return self._walled(base, wall.kind, wall.reason, wall.retry_after_s)
        if not ok_status:
            return StaticRead(**base, kind="error", reason=f"HTTP {response.status}")
        if content_type.endswith(("json", "+json")) or head.startswith((b"{", b"[")):
            try:
                data = json.loads(body)
            except ValueError:
                pass
            else:
                if content_type == "application/problem+json" or (reason := error_body(data)):
                    return StaticRead(**base, kind="error", reason=reason or "a problem report")
                feed = parse_feed(body, final) if "feed" in content_type or isinstance(data, dict) and \
                    "jsonfeed.org" in str(data.get("version", "")) else None
                return StaticRead(**base, kind="content", text=redact_text(text), data=feed or jsonable(data))
        if head.startswith((b"<?xml", b"<rss", b"<feed")):  # feeds before documents
            items = parse_feed(body, final)
            if items is not None:
                lines = "\n".join(f"- [{i['title']}]({i['url']}) {i['published']}" for i in items)
                return StaticRead(**base, kind="content", text=redact_text(lines), data=items)
        # Binary types are tested before "xml": OOXML content types contain it.
        if body.startswith((b"%PDF", b"PK\x03\x04")) or path.endswith(_DOCUMENT_SUFFIXES) or "csv" in content_type \
                or "officedocument" in content_type or content_type == "application/pdf":
            return self._document(base, body, content_type, final)
        if content_type.startswith("text/") or "xml" in content_type or not content_type:
            return StaticRead(**base, kind="content", text=redact_text(text))
        return StaticRead(**base, kind="unsupported", reason=f"no converter for {content_type}")

    def _html(self, base: dict[str, Any], response: FetchResponse, headers: Mapping[str, str]) -> StaticRead:
        html = response.body.decode("utf-8", errors="replace")
        parser = _HTMLToMarkdown(base_url=base["final_url"])
        try:
            parser.feed(html)
            parser.close()
        except Exception:  # noqa: BLE001 - one malformed page is an error result, not a crash
            return StaticRead(**base, kind="error", reason="the HTML could not be parsed")
        visible = parser.visible_text
        wall = detect_wall(response.status, headers, visible_text=visible, html=html, url=base["final_url"])
        if wall is not None:
            return self._walled(base, wall.kind, wall.reason, wall.retry_after_s)
        if not 200 <= response.status < 300:
            return StaticRead(**base, kind="error", reason=f"HTTP {response.status}")
        shell = shell_reason(html, visible)
        if shell is not None:
            return StaticRead(**base, kind="shell", title=parser.title.strip(), reason=shell)
        return StaticRead(**base, kind="content", text=parser.markdown, title=parser.title.strip(),
                          links=tuple(dict.fromkeys(parser.links))[:_MAX_LINKS], tables=tuple(parser.tables),
                          metadata=parser.page_metadata)

    def _document(self, base: dict[str, Any], body: bytes, content_type: str, url: str) -> StaticRead:
        """Text and tables of a binary or tabular document (``base`` carries the request's facts)."""

        try:
            result = convert_document(body, content_type, source_url=url)
        except UnsupportedDocumentType as error:
            return StaticRead(**base, kind="unsupported", reason=str(error)[:200])
        except Exception as error:  # noqa: BLE001 - a hostile document is an error result
            return StaticRead(**base, kind="error", reason=f"document conversion failed: {type(error).__name__}")
        if not result.markdown.strip():
            return StaticRead(**base, kind="unsupported", reason="no text could be extracted")
        return StaticRead(**base, kind="content", text=redact_text(result.markdown), tables=tuple(result.tables))

    def _walled(self, base: dict[str, Any], kind: WallKind, reason: str, wait: float | None) -> StaticRead:
        url = base["final_url"]
        try:
            record = WallRecord(site=site_key(url), kind=kind, url=url, at=base["read_at"],
                                retry_after=base["read_at"] + timedelta(seconds=wait) if wait else None)
        except ValueError:
            record = WallRecord(site=site_key(url), kind=kind, at=base["read_at"])
        return StaticRead(**base, kind="wall", wall=record, reason=reason)
