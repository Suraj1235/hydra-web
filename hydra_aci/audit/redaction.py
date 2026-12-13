"""Canary-secret redaction audit for Hydra artifacts.

Run with ``python -m hydra_aci.audit.redaction --canary VALUE --json PATH ...`` to
scan logs, trace files, capability catalogs, and SQLite archive databases for a
known canary secret. Reports include only a SHA-256 canary hash and locations;
the raw canary is never echoed by this module.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional
from urllib.parse import quote, quote_plus

_DEFAULT_SUFFIXES = {
    ".json",
    ".jsonl",
    ".log",
    ".md",
    ".txt",
    ".yaml",
    ".yml",
    ".toml",
    ".csv",
}

REDACTED = "[REDACTED]"
_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|[_-])(?:authorization|cookie|(?:access|refresh|id)?[_-]?token|secret|"
    r"passw(?:or)?d|api[_-]?key|apikey|credential|private[_-]?key|vault[_-]?key|"
    r"session[_-]?key)$",
    re.IGNORECASE,
)
_ASSIGNMENT_RE = re.compile(
    r"(?i)((?:[?&]|--)?(?:authorization|cookie|access[_-]?token|refresh[_-]?token|"
    r"token|secret|password|passwd|api[_-]?key|apikey|x-api-key|client[_-]?secret|"
    r"credential)\s*(?:=|:)\s*[\"']?(?:bearer\s+|basic\s+)?)([^\s,;&}\"']+)",
)
_BEARER_RE = re.compile(r"(?i)(\bbearer\s+)([^\s,;\"']+)")
# A bare `key` is a credential when -- and only when -- it is a URL query
# parameter. Google's Gemini endpoint passes the API key as exactly
# `?key=<value>`, which `_ASSIGNMENT_RE` above does not match (it requires
# `api_key`/`apikey`/`token`/...), so a live benchmark log carried a real key
# in full. The `[?&]` anchor is what keeps this targeted: `key=` is an ordinary
# word in prose and in settings, and redacting all of it would be a worse bug.
_QUERY_KEY_RE = re.compile(r"""(?i)([?&]key\s*=\s*)([^\s,;&}"']+)""")
_URL_USERINFO_RE = re.compile(r"(://[^/@:\s]+:)([^@/\s]+)(@)")


def _is_sensitive_key(value: Any) -> bool:
    return bool(_SENSITIVE_KEY_RE.search(str(value)))


def _is_repeatable_secret(value: str) -> bool:
    """Avoid replacing short ordinary words outside their sensitive field."""

    return len(value) >= 4


def _collect_secret_values(value: Any, collected: set[str]) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if _is_sensitive_key(key):
                if isinstance(item, (str, bytes)) and item:
                    candidate = item.decode(errors="replace") if isinstance(item, bytes) else item
                    if _is_repeatable_secret(candidate):
                        collected.add(candidate)
            _collect_secret_values(item, collected)
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        for index, item in enumerate(items):
            if (
                index > 0
                and isinstance(items[index - 1], str)
                and _is_sensitive_key(items[index - 1])
                and isinstance(item, str)
                and _is_repeatable_secret(item)
            ):
                collected.add(item)
            _collect_secret_values(item, collected)


def _redact_string(value: str, secret_values: Iterable[str]) -> str:
    result = value
    variants: set[str] = set()
    for secret in secret_values:
        if not secret or not _is_repeatable_secret(secret):
            continue
        variants.update({secret, quote(secret, safe=""), quote_plus(secret)})
    for secret in sorted(variants, key=len, reverse=True):
        result = result.replace(secret, REDACTED)
    result = _URL_USERINFO_RE.sub(r"\1[REDACTED]\3", result)
    result = _ASSIGNMENT_RE.sub(r"\1[REDACTED]", result)
    result = _QUERY_KEY_RE.sub(r"\1[REDACTED]", result)
    result = _BEARER_RE.sub(r"\1[REDACTED]", result)
    return result


def redact_sensitive(value: Any, *, secret_values: Iterable[str] = ()) -> Any:
    """Return a JSON-safe copy with keyed, embedded, and repeated secrets removed."""

    known = {
        str(item)
        for item in secret_values
        if item is not None and _is_repeatable_secret(str(item))
    }
    _collect_secret_values(value, known)

    def visit(item: Any, *, sensitive: bool = False) -> Any:
        if sensitive:
            return REDACTED
        if isinstance(item, Mapping):
            return {
                str(key): visit(child, sensitive=_is_sensitive_key(key))
                for key, child in item.items()
            }
        if isinstance(item, (list, tuple, set, frozenset)):
            return [visit(child) for child in item]
        if isinstance(item, BaseException):
            return _redact_string(str(item), known)
        if isinstance(item, bytes):
            return _redact_string(item.decode("utf-8", errors="replace"), known)
        if isinstance(item, str):
            return _redact_string(item, known)
        return item

    return visit(value)


def safe_json_dumps(value: Any, *, secret_values: Iterable[str] = (), **kwargs: Any) -> str:
    """Serialize diagnostics after applying value-aware redaction."""

    return json.dumps(redact_sensitive(value, secret_values=secret_values), default=str, **kwargs)


def audit_redaction(
    paths: Iterable[Path | str],
    *,
    canary: str,
    archive_dbs: Optional[Iterable[Path | str]] = None,
) -> Dict[str, Any]:
    """Scan Hydra artifacts for a canary secret without echoing the secret.

    Args:
        paths: Files or directories containing text artifacts to scan.
        canary: Exact canary value that must not appear in artifacts.
        archive_dbs: Optional SQLite archive database paths to scan.

    Returns:
        JSON-safe audit report with issue locations and scan counts.

    Raises:
        ValueError: If ``canary`` is empty.
    """

    if not canary:
        raise ValueError("canary cannot be empty")

    issues: List[Dict[str, Any]] = []
    scan_errors: List[Dict[str, Any]] = []
    scanned_files = 0
    scanned_databases = 0

    for path in _iter_text_files(paths):
        try:
            scanned_files += 1
            issues.extend(_scan_text_file(path, canary))
        except Exception as exc:
            scan_errors.append({
                "kind": "file_error",
                "path": str(path),
                "error": type(exc).__name__,
            })

    for db_path in [Path(p) for p in (archive_dbs or [])]:
        try:
            scanned_databases += 1
            issues.extend(_scan_sqlite_db(db_path, canary))
        except Exception as exc:
            scan_errors.append({
                "kind": "sqlite_error",
                "path": str(db_path),
                "error": type(exc).__name__,
            })

    return {
        "ok": not issues and not scan_errors,
        "canary_sha256": hashlib.sha256(canary.encode("utf-8")).hexdigest(),
        "scanned_files": scanned_files,
        "scanned_databases": scanned_databases,
        "issue_count": len(issues),
        "scan_error_count": len(scan_errors),
        "issues": issues,
        "scan_errors": scan_errors,
    }


def _iter_text_files(paths: Iterable[Path | str]) -> Iterable[Path]:
    for item in paths:
        path = Path(item)
        if path.is_dir():
            for child in path.rglob("*"):
                if child.is_file() and _looks_like_text_artifact(child):
                    yield child
        elif path.is_file():
            yield path


def _looks_like_text_artifact(path: Path) -> bool:
    suffix = path.suffix.lower()
    return suffix in _DEFAULT_SUFFIXES or not suffix


def _scan_text_file(path: Path, canary: str) -> List[Dict[str, Any]]:
    issues: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="ignore") as handle:
        for line_no, line in enumerate(handle, start=1):
            if canary in line:
                issues.append({
                    "kind": "file",
                    "path": str(path),
                    "line": line_no,
                })
    return issues


def _scan_sqlite_db(path: Path, canary: str) -> List[Dict[str, Any]]:
    issues: List[Dict[str, Any]] = []
    conn = sqlite3.connect(path)
    try:
        conn.row_factory = sqlite3.Row
        table_rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        for table_row in table_rows:
            table = str(table_row["name"])
            if table.startswith("sqlite_"):
                continue
            columns = conn.execute(f"PRAGMA table_info({_quote_identifier(table)})").fetchall()
            text_columns = [
                str(column["name"])
                for column in columns
                if _sqlite_column_may_contain_text(str(column["type"]))
            ]
            if not text_columns:
                continue
            select_columns = ", ".join(
                ["rowid AS __hydra_audit_rowid"]
                + [_quote_identifier(column) for column in text_columns]
            )
            for row in conn.execute(f"SELECT {select_columns} FROM {_quote_identifier(table)}"):
                rowid = row["__hydra_audit_rowid"]
                for column in text_columns:
                    value = row[column]
                    if isinstance(value, str) and canary in value:
                        issues.append({
                            "kind": "sqlite",
                            "path": str(path),
                            "table": table,
                            "column": column,
                            "rowid": rowid,
                        })
    finally:
        conn.close()
    return issues


def _sqlite_column_may_contain_text(column_type: str) -> bool:
    normalized = column_type.upper()
    if not normalized:
        return True
    return any(token in normalized for token in ("CHAR", "CLOB", "TEXT", "JSON", "VARCHAR"))


def _quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def main(argv: Optional[Iterable[str]] = None) -> int:
    """CLI entry point for the redaction audit command."""

    parser = argparse.ArgumentParser(
        prog="python -m hydra_aci.audit.redaction",
        description="Scan Hydra artifacts for canary-secret leaks.",
    )
    parser.add_argument("paths", nargs="*", help="Text files or directories to scan.")
    parser.add_argument(
        "--archive-db",
        action="append",
        default=[],
        help="SQLite Hydra archive database to scan. Repeatable.",
    )
    parser.add_argument("--canary", required=True, help="Canary value to search for.")
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        report = audit_redaction(args.paths, canary=args.canary, archive_dbs=args.archive_db)
    except ValueError as exc:
        print(f"redaction audit: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        _print_text_report(report)
    return 0 if report["ok"] else 1


def _print_text_report(report: Dict[str, Any]) -> None:
    state = "ok" if report["ok"] else "leaks found"
    print(f"Hydra redaction audit: {state}")
    print(f"Canary SHA-256: {report['canary_sha256']}")
    print(
        f"Scanned: {report['scanned_files']} files, "
        f"{report['scanned_databases']} archive DBs"
    )
    for issue in report["issues"]:
        if issue["kind"] == "file":
            print(f"- file leak: {issue['path']}:{issue['line']}")
        elif issue["kind"] == "sqlite":
            print(
                "- sqlite leak: "
                f"{issue['path']} {issue['table']}.{issue['column']} rowid={issue['rowid']}"
            )
    for error in report["scan_errors"]:
        print(f"- scan error: {error['path']} ({error['error']})")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
