"""Run commands and human steps: settle, check, act, verify, record (design §14).

:class:`HydraExecutor` implements the Executor port over every binding kind
(published and learned requests, GraphQL, UCP, MCP, WebMCP, components, page
steps, workflows, static values), with rung descent, the closed set of failure
classes and their bounded recovery, per-site lessons, typed tables and the one
freshness re-read pass. :class:`HydraVerifier` implements the Verifier port:
passed, failed or unsure, never rounded up.

Writes that pause (and any unvalidated write) are refused here: they go through
the write protocol. A validated reversible write from the person runs once,
ledgered before it is sent, and is never re-sent.

Importing this package loads no browser; the page runtime and the ``mcp`` SDK
load on first use.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .executor import HydraExecutor
from .failures import classify
from .freshness import RereadReport
from .mcp import EgressMcpCaller
from .tables import Aggregate, ColumnType, TypedColumn, TypedTable, digest, from_records, typed_table
from .types import (PAGES_ARG, CallMeter, CredentialProvider, ExecutorOptions, McpCaller, McpResult, OriginProvider,
                    SessionFetcher)
from .verify import HydraVerifier, echo_contradictions, resolve_expectation

__all__ = [
    "Aggregate", "CallMeter", "ColumnType", "CredentialProvider", "EgressMcpCaller", "ExecutorOptions",
    "HydraExecutor", "HydraVerifier", "McpCaller", "McpResult", "OriginProvider", "PAGES_ARG", "RereadReport",
    "SessionFetcher", "TypedColumn", "TypedTable", "classify", "digest", "echo_contradictions", "from_records",
    "resolve_expectation", "typed_table",
]

if TYPE_CHECKING:  # mypy proves the port implementations
    from .. import ports

    def _conforms(executor: HydraExecutor, verifier: HydraVerifier,
                  caller: EgressMcpCaller) -> tuple[ports.Executor, ports.Verifier, McpCaller]:
        return executor, verifier, caller
