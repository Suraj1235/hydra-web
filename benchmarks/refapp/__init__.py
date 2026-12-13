"""
benchmarks.refapp - hermetic local reference application.

Provides a deterministic HTTP server for benchmarking web-agent tasks and
the ground-truth constants used by the scorer.
"""

from benchmarks.refapp.server import (
    ReferenceApp,
    PRODUCTS,
    CRAWL_PAGE_COUNT,
    SUBMISSION_MARKER,
    LOGIN_USER,
    LOGIN_PASS,
)

__all__ = [
    "ReferenceApp",
    "PRODUCTS",
    "CRAWL_PAGE_COUNT",
    "SUBMISSION_MARKER",
    "LOGIN_USER",
    "LOGIN_PASS",
]
