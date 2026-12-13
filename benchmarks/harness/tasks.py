"""
Task definitions and ground-truth constants for the Hydra benchmark suite.

The local-smoke suite keeps the original T1-T5 regression spine. The
local-13 suite extends it with cache, drift, docs, adapter-parity, scrape,
extract, and crawl tasks so the runner can expose live benchmark gaps without
pretending unsupported adapter paths are ready. All scorers in this module are
LLM-free; they operate purely on structured output returned by adapters.
"""
from __future__ import annotations

import dataclasses
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# Ground-truth constants — re-exported from the reference app for convenience
# ---------------------------------------------------------------------------

try:
    from benchmarks.refapp.server import (  # type: ignore[import]
        PRODUCTS as PRODUCTS,
        CRAWL_PAGE_COUNT as CRAWL_PAGE_COUNT,
        SUBMISSION_MARKER as SUBMISSION_MARKER,
        LOGIN_USER as LOGIN_USER,
        LOGIN_PASS as LOGIN_PASS,
    )
except ImportError:
    # Fallback definitions (should not happen in a correctly installed repo)
    PRODUCTS = [
        {"id": 1, "name": "Widget A",        "price": 9.99},
        {"id": 2, "name": "Gadget B",        "price": 24.99},
        {"id": 3, "name": "Doohickey C",     "price": 4.49},
        {"id": 4, "name": "Thingamajig D",   "price": 49.95},
        {"id": 5, "name": "Whatchamacallit E", "price": 14.00},
    ]
    CRAWL_PAGE_COUNT = 3
    SUBMISSION_MARKER = "SUBMISSION_OK"
    LOGIN_USER = "demo"
    LOGIN_PASS = "demo123"

PRODUCT_NAMES: List[str] = [p["name"] for p in PRODUCTS]
PRODUCT_PRICES: Dict[str, float] = {p["name"]: p["price"] for p in PRODUCTS}

# Widget A price is always the first product's price
_WIDGET_A_PRICE: float = PRODUCT_PRICES.get("Widget A", 9.99)

# ---------------------------------------------------------------------------
# Task descriptor
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class TaskSpec:
    """Lightweight descriptor for a single benchmark task.

    Track C Wave 0 generalizes this descriptor so an independent verifier can
    be attached to a task without touching every existing call site. All new
    fields are defaulted; T1-T13 construction below is unchanged and keeps
    working exactly as before.
    """

    task_id: str       # e.g. "T1"
    title: str
    description: str
    requires_llm: bool = False  # If True and no LLM configured, mark skipped_no_llm

    #: THE AGENT-FACING INSTRUCTION, and the single source of it.
    #:
    #: `title` and `description` are human-facing; neither was ever handed to a
    #: system under test, so each adapter invented its own wording -- browser-use
    #: in a hardcoded `_task_prompt` dict, Hydra inline at its `sdk.run(goal=...)`
    #: call. MEASURED on T4, the two texts were materially different, and Hydra's
    #: alone named a Hydra-specific tool ("then call extract_page_content once to
    #: confirm the submission result"). The harness's own fair-contract audit
    #: reported `distinct_prompt_hashes=2` and was right to.
    #:
    #: Formatted with `{base}` (the reference app's runtime URL) and recorded by
    #: BOTH adapters, so byte-identity holds by construction rather than by two
    #: authors happening to agree. Empty means "no shared instruction yet" and
    #: each adapter keeps its existing behaviour.
    instruction: str = ""

    # --- Anti-gaming spine (Track C) -----------------------------------
    # category: coarse task family used for category-gate reporting and for
    # picking a default verifier, e.g. "structured_api", "extraction",
    # "crawl", "interactive", "auth", "replay".
    category: str = "uncategorized"
    # applicability: adapter names (see benchmarks/harness/runner.py
    # KNOWN_SYSTEMS / _adapter_map) this task is meaningful for. Empty list
    # means "no restriction declared yet" — callers should not read that as
    # "applies to nothing".
    applicability: List[str] = dataclasses.field(default_factory=list)
    # verifier_ref: name of a benchmarks.harness.verifiers.TaskVerifier
    # subclass (see that module) that independently re-checks a passing
    # scorer result. None means no independent verifier is wired yet — a
    # scorer-only pass is not upgraded to two-part success.
    verifier_ref: Optional[str] = None
    # nonce_required: True if the runner must mint and pass a per-attempt
    # nonce to the adapter/reference-app so a verifier (e.g.
    # NonceEchoVerifier) can prove *this* attempt actually happened, not a
    # cached/memorized answer.
    nonce_required: bool = False
    # evaluator: optional override naming a non-default scoring function
    # (see benchmarks.harness.tasks.score_*) for this task.
    evaluator: Optional[str] = None

    def __repr__(self) -> str:
        return f"TaskSpec({self.task_id!r}, {self.title!r})"


# ---------------------------------------------------------------------------
# Task registry (deterministic order)
# ---------------------------------------------------------------------------

T1 = TaskSpec(
    task_id="T1",
    title="list_products",
    description=(
        "Retrieve all products from the reference app.  "
        "Hydra API-first path: Head 1 Protocol Scout discovers /openapi.json "
        "then calls /api/products directly — no browser launched.  "
        "Pass if all 5 product names are present in the result.  "
        "Two-part success (Track C): the scorer pass above is necessary but "
        "not sufficient — RequestLogVerifier must also independently confirm "
        "the reference app observed a request carrying THIS attempt's nonce, "
        "so a hardcoded/imported ground-truth string cannot pass by itself."
    ),
    requires_llm=False,
    category="structured_api",
    applicability=[
        "hydra", "browser_use", "playwright", "playwright_stealth",
        "crawl4ai", "scrapling", "firecrawl", "lightpanda",
    ],
    verifier_ref="RequestLogVerifier",
    nonce_required=True,
)

T2 = TaskSpec(
    task_id="T2",
    title="extract_price",
    description=(
        "Extract the price of 'Widget A' from /products via sdk.scrape/extract.  "
        "Pass if the correct price (9.99) is present somewhere in the result."
    ),
    requires_llm=False,
)

T3 = TaskSpec(
    task_id="T3",
    title="crawl_site",
    description=(
        "BFS crawl from /page1 at depth 3.  "
        "Pass if the expected reachable page count is returned."
    ),
    requires_llm=False,
)

T4 = TaskSpec(
    task_id="T4",
    title="fill_contact",
    description=(
        "Fill and submit the contact form at /contact "
        "(name='Test', email='t@t.co', message='hi').  "
        "Pass if the response body contains SUBMISSION_OK.  "
        "Requires an LLM-backed policy; skipped_no_llm when no LLM is configured."
    ),
    requires_llm=True,
    # Names no system's tools, prescribes no system's strategy: the task only.
    instruction=(
        "Go to {base}/contact, fill the form with name 'Test', email 't@t.co', "
        "message 'hi', then click the send/submit button."
    ),
)

T5 = TaskSpec(
    task_id="T5",
    title="replay_repeat",
    description=(
        "Run a repeatable task twice with HYDRA_ENABLE_REPLAY=1.  "
        "Pass if the second run returns status 'replayed' or cache_hit=True, "
        "demonstrating the replay fast-path win."
    ),
    requires_llm=False,
)

T6 = TaskSpec(
    task_id="T6",
    title="trace_replay",
    description=(
        "Hydra-only trace replay task. Pass if the second/result run indicates "
        "a replayed or cache-backed execution with no unsafe redacted arguments."
    ),
    requires_llm=False,
)

T7 = TaskSpec(
    task_id="T7",
    title="cache_warmup",
    description=(
        "Cold/warm repeat-visit task. Pass if the warm run indicates a cache hit "
        "or replay fast path after a successful cold run."
    ),
    requires_llm=False,
)

T8 = TaskSpec(
    task_id="T8",
    title="layout_drift",
    description=(
        "Product extraction on a drifted layout. Pass if all known products are "
        "still recovered despite selector/text changes."
    ),
    requires_llm=False,
)

T9 = TaskSpec(
    task_id="T9",
    title="docs_extraction",
    description=(
        "Extract method signatures from a documentation page snapshot. Pass if "
        "expected method names and parameter/return structure are present."
    ),
    requires_llm=False,
)

T10 = TaskSpec(
    task_id="T10",
    title="adapter_parity",
    description=(
        "Hydra-only adapter parity task. Pass if compiled tools return the same "
        "product payload across adapter surfaces, AND -- when a real compiled "
        "capability is available -- the same canonical core (name/description/"
        "input_schema) is byte-identical when fanned out across the Anthropic, "
        "OpenAI, and CrewAI framework adapters' from_capabilities() paths."
    ),
    requires_llm=False,
)

T11 = TaskSpec(
    task_id="T11",
    title="scrape_markdown",
    description=(
        "Single-page scrape to markdown/links/metadata. Pass if the markdown "
        "field itself covers the product catalogue, links are present, and "
        "metadata includes a title. "
        "Two-part success (Track C): the scorer pass above is necessary but "
        "not sufficient -- RequestLogVerifier must also independently confirm "
        "the reference app observed a request carrying THIS attempt's nonce, "
        "so a hardcoded/cached scrape payload cannot pass by itself."
    ),
    requires_llm=False,
    category="extraction",
    applicability=[
        "hydra", "browser_use", "playwright", "playwright_stealth",
        "crawl4ai", "scrapling", "firecrawl", "lightpanda",
    ],
    verifier_ref="RequestLogVerifier",
    nonce_required=True,
    # Names no system's tools and prescribes no strategy -- only the task and
    # the shape of the answer. The shape has to be stated because the scorer
    # deliberately rejects prose; leaving it unsaid would fail the agent for
    # the harness's omission rather than its own capability.
    instruction=(
        "Go to {base}/products and read the whole page. Reply with ONLY a JSON "
        "object with exactly these three keys: \"markdown\" (the page content "
        "converted to markdown, which must name every product on the page), "
        "\"links\" (a non-empty array of the link targets on the page), and "
        "\"metadata\" (an object whose \"title\" is the page title)."
    ),
)

T12 = TaskSpec(
    task_id="T12",
    title="structured_extract",
    description=(
        "Structured extraction via caller-provided schema. Pass if the result "
        "carries a genuine 'products' array whose entries conform to the "
        "schema (name + numerically-correct price) for every known product. "
        "Two-part success (Track C): the scorer pass above is necessary but "
        "not sufficient -- RequestLogVerifier must also independently confirm "
        "the reference app observed a request carrying THIS attempt's nonce, "
        "so a hardcoded/cached extraction payload cannot pass by itself."
    ),
    requires_llm=False,
    category="extraction",
    applicability=[
        "hydra", "browser_use", "playwright", "playwright_stealth",
        "crawl4ai", "scrapling", "firecrawl", "lightpanda",
    ],
    verifier_ref="RequestLogVerifier",
    nonce_required=True,
    instruction=(
        "Go to {base}/products and extract every product listed there. Reply "
        "with ONLY a JSON object of the form "
        "{{\"products\": [{{\"name\": \"<product name>\", \"price\": <price>}}]}} "
        "covering every product on the page, where each price is a plain "
        "number with no currency symbol."
    ),
)

T13 = TaskSpec(
    task_id="T13",
    title="crawl_pages",
    description=(
        "Multi-page crawl task. Pass if the result contains the expected number "
        "of unique reachable pages. "
        "Two-part success (Track C): the scorer pass above is necessary but "
        "not sufficient -- RequestLogVerifier must also independently confirm "
        "the reference app observed a request carrying THIS attempt's nonce, "
        "so a hardcoded/cached page list cannot pass by itself."
    ),
    requires_llm=False,
    category="crawl",
    applicability=[
        "hydra", "browser_use", "playwright", "playwright_stealth",
        "crawl4ai", "scrapling", "firecrawl", "lightpanda",
    ],
    verifier_ref="RequestLogVerifier",
    nonce_required=True,
    instruction=(
        "Start at {base} and visit every distinct page reachable by following "
        "the links on it. Reply with ONLY a JSON object of the form "
        "{{\"pages\": [\"<url of each distinct page you visited>\"]}}."
    ),
)

T14 = TaskSpec(
    task_id="T14",
    title="mcp_zero_config",
    description=(
        "Bypass manual MCP configuration. A traditional MCP integration needs a "
        "hand-authored, per-service MCP server (endpoints, auth, schemas) wired "
        "up by an operator before an agent can use the service. Hydra must expose "
        "a usable MCP tool surface for the target with ZERO manual configuration: "
        "mount() auto-discovers the site's advertised surface and compiles "
        "executable MCP tools on the fly, and a tool call returns the correct "
        "data -- no MCP server written, no per-service config/auth wiring. "
        "Two-part success (Track C): the scorer pass (tools auto-generated AND a "
        "call returned the expected data) is necessary but not sufficient -- "
        "RequestLogVerifier must also confirm the reference app observed a request "
        "carrying THIS attempt's nonce, so a memorized/hardcoded catalog cannot "
        "pass by itself."
    ),
    requires_llm=False,
    category="mcp",
    applicability=["hydra", "claude_connector"],
    # MCPAutoDiscoveryVerifier (not the plain RequestLogVerifier): a live
    # nonce-carrying call is necessary but NOT sufficient -- the target's own
    # discovery surface (/openapi.json etc.) must also have been fetched this
    # attempt, so a hand-authored/hardcoded per-service tool that merely makes
    # a real call cannot pass "zero-config" by provenance.
    verifier_ref="MCPAutoDiscoveryVerifier",
    nonce_required=True,
)

SMOKE_TASK_SUITE: List[TaskSpec] = [T1, T2, T3, T4, T5]
LOCAL_13_TASK_SUITE: List[TaskSpec] = [
    T1, T2, T3, T4, T5, T6, T7, T8, T9, T10, T11, T12, T13
]
# local-14 = the full local-13 suite plus T14 (MCP zero-config). local-13 is
# kept intact (pinned by tests / the category-gate target); local-14 is the
# superset the two Hydra routes are driven against.
LOCAL_14_TASK_SUITE: List[TaskSpec] = LOCAL_13_TASK_SUITE + [T14]

# Backwards-compatible alias: existing local-suite callers still get T1-T5.
TASK_SUITE: List[TaskSpec] = SMOKE_TASK_SUITE
TASK_BY_ID: Dict[str, TaskSpec] = {t.task_id: t for t in LOCAL_14_TASK_SUITE}


# ---------------------------------------------------------------------------
# Deterministic scorers  (NO I/O, NO LLM — pure Python)
# ---------------------------------------------------------------------------


def score_list_products(result: Any) -> bool:
    """T1: all 5 known product names must appear somewhere in the result."""
    if result is None:
        return False
    text = _flatten_to_text(result)
    return all(name in text for name in PRODUCT_NAMES)


def score_mcp_zero_config(result: Any) -> bool:
    """T14: Hydra exposed a usable MCP tool surface with NO manual config.

    Scorer requires:
    - ``auto_generated_tool_count`` >= 1 (mount() compiled executable MCP tools
      from the site's advertised surface on the fly), and
    - ``tool_output`` from calling one of those tools returns the real
      catalogue (all known product names) -- the tools are not just declared
      but executable end-to-end.

    Note the scorer deliberately does NOT trust a ``manual_config_used`` self-
    claim (a hardcoded ``False`` would be a tautology). The non-gameable proof
    that the tools were *auto-discovered* rather than hand-authored is the
    two-part-success gate: ``MCPAutoDiscoveryVerifier`` (see
    benchmarks/harness/verifiers.py) independently requires the target's own
    discovery surface (``/openapi.json`` etc.) to have been fetched under this
    attempt's nonce.
    """
    if not isinstance(result, dict):
        return False
    try:
        if int(result.get("auto_generated_tool_count") or 0) < 1:
            return False
    except (TypeError, ValueError):
        return False
    return score_list_products(result.get("tool_output"))


def score_extract_price(result: Any) -> bool:
    """T2: the price for Widget A must appear in the result."""
    if result is None:
        return False
    text = _flatten_to_text(result)
    price_str = str(_WIDGET_A_PRICE)
    # Also check rounded 2-decimal form, e.g. "9.99"
    price_short = f"{_WIDGET_A_PRICE:.2f}"
    return price_str in text or price_short in text


def score_crawl_site(result: Any) -> bool:
    """T3/T13: result must contain the expected count of unique page URLs."""
    if result is None:
        return False
    if isinstance(result, list):
        urls = {_extract_url(item) for item in result if item}
        return len(urls) >= CRAWL_PAGE_COUNT
    # If result is a dict check for a pages/items key
    if isinstance(result, dict):
        for key in ("pages", "results", "items", "urls"):
            if key in result and isinstance(result[key], list):
                urls = {_extract_url(item) for item in result[key] if item}
                if len(urls) >= CRAWL_PAGE_COUNT:
                    return True
    return False


def score_fill_contact(result: Any) -> bool:
    """T4: SUBMISSION_MARKER must appear in the result text."""
    if result is None:
        return False
    return SUBMISSION_MARKER in _flatten_to_text(result)


def score_replay(run1_result: Any, run2_result: Any) -> bool:
    """T5: second run must indicate replay/cache-hit."""
    if run2_result is None:
        return False
    if isinstance(run2_result, dict):
        status = str(run2_result.get("status", "")).lower()
        if "replay" in status:
            return True
        if run2_result.get("cache_hit"):
            return True
    text = _flatten_to_text(run2_result)
    return "replayed" in text.lower() or "cache hit" in text.lower() or "cache_hit" in text.lower()


def score_authenticated_dashboard(result: Any) -> bool:
    """T4/T6-style auth check: protected marker must appear in output."""
    return "PROTECTED_OK" in _flatten_to_text(result)


def score_docs_extraction(result: Any) -> bool:
    """T9: method-signature extraction must include minimal structured clues."""
    text = _flatten_to_text(result)
    return (
        "listProducts" in text
        and "getProduct" in text
        and "Product" in text
    )


def score_scrape_result(result: Any) -> bool:
    """T11: the ``markdown`` field ITSELF must cover every known product name
    (not merely a hit somewhere in the whole flattened result, which an
    adapter could fake by stashing the ground-truth string in an unrelated
    field), links must be a non-empty list, and metadata must carry a title.
    """
    if not isinstance(result, dict):
        return False
    markdown = result.get("markdown")
    if not isinstance(markdown, str) or not markdown:
        return False
    if not all(name in markdown for name in PRODUCT_NAMES):
        return False
    links = result.get("links")
    metadata = result.get("metadata")
    return isinstance(links, list) and bool(links) and isinstance(metadata, dict) and bool(metadata.get("title"))


def score_structured_extract(result: Any) -> bool:
    """T12: the result must carry a genuine ``products`` array (schema
    conformance), not merely known names/prices dumped anywhere in a
    flattened blob of text. Every known product must have a matching entry
    with the numerically-correct price -- a string that merely CONTAINS the
    right substrings (e.g. a raw markdown dump) no longer passes."""
    if not isinstance(result, dict):
        return False
    products = result.get("products")
    if not isinstance(products, list) or not products:
        return False
    by_name: Dict[str, Any] = {}
    for entry in products:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            by_name[entry["name"]] = entry.get("price")
    for name, expected_price in PRODUCT_PRICES.items():
        if name not in by_name:
            return False
        try:
            actual_price = float(by_name[name])
        except (TypeError, ValueError):
            return False
        if abs(actual_price - expected_price) > 0.01:
            return False
    return True


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _flatten_to_text(obj: Any) -> str:
    """Recursively flatten an arbitrary result object to a single string."""
    if obj is None:
        return ""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, (int, float)):
        return str(obj)
    if isinstance(obj, dict):
        return " ".join(_flatten_to_text(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return " ".join(_flatten_to_text(item) for item in obj)
    return str(obj)


def _extract_url(item: Any) -> str:
    """Extract a URL string from a page-result item."""
    if isinstance(item, str):
        return item.rstrip("/")
    if isinstance(item, dict):
        for key in ("url", "URL", "href", "link", "path"):
            if key in item:
                return str(item[key]).rstrip("/")
    return str(item).rstrip("/")
