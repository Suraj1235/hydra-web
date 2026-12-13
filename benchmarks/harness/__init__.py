"""
Benchmark harness package for the Hydra benchmark suite.

Public API
----------
Tasks and ground-truth constants::

    from benchmarks.harness.tasks import SMOKE_TASK_SUITE, LOCAL_13_TASK_SUITE, PRODUCTS, SUBMISSION_MARKER

Metrics dataclasses::

    from benchmarks.harness.metrics import TaskMetrics, RunSummary, WallTimer

Adapters::

    from benchmarks.harness.adapters import HydraAdapter, BrowserUseAdapter

Runner (async)::

    from benchmarks.harness.runner import run

    # Example:
    import asyncio
    results_dir = asyncio.run(run(port=8099, dry_run=True))

CLI::

    python -m benchmarks.harness.runner [--dry-run] [--port PORT]

Legacy YAML-based interface (backwards-compatible)::

    from benchmarks.harness.runner import (
        Task, Result, HydraMetadata, SystemAdapter,
        load_tasks, run_benchmark,
    )
"""

from benchmarks.harness.tasks import (  # noqa: F401
    CRAWL_PAGE_COUNT,
    PRODUCT_NAMES,
    PRODUCT_PRICES,
    PRODUCTS,
    SUBMISSION_MARKER,
    LOCAL_13_TASK_SUITE,
    SMOKE_TASK_SUITE,
    TASK_BY_ID,
    TASK_SUITE,
    LOGIN_USER,
    LOGIN_PASS,
    TaskSpec,
    score_crawl_site,
    score_docs_extraction,
    score_extract_price,
    score_fill_contact,
    score_authenticated_dashboard,
    score_list_products,
    score_replay,
    score_scrape_result,
    score_structured_extract,
)

from benchmarks.harness.metrics import (  # noqa: F401
    RunSummary,
    TaskMetrics,
    WallTimer,
)

from benchmarks.harness.adapters import (  # noqa: F401
    BrowserUseAdapter,
    HydraAdapter,
)

def __getattr__(name):
    if name == "run":
        from benchmarks.harness.runner import run

        return run
    raise AttributeError(f"module 'benchmarks.harness' has no attribute {name!r}")

__all__ = [
    # Tasks
    "TASK_SUITE",
    "SMOKE_TASK_SUITE",
    "LOCAL_13_TASK_SUITE",
    "TASK_BY_ID",
    "TaskSpec",
    "PRODUCTS",
    "PRODUCT_NAMES",
    "PRODUCT_PRICES",
    "CRAWL_PAGE_COUNT",
    "SUBMISSION_MARKER",
    "LOGIN_USER",
    "LOGIN_PASS",
    # Scorers
    "score_list_products",
    "score_extract_price",
    "score_crawl_site",
    "score_fill_contact",
    "score_authenticated_dashboard",
    "score_docs_extraction",
    "score_replay",
    "score_scrape_result",
    "score_structured_extract",
    # Metrics
    "TaskMetrics",
    "RunSummary",
    "WallTimer",
    # Adapters
    "HydraAdapter",
    "BrowserUseAdapter",
    # Runner
    "run",
]
