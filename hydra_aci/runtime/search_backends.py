"""Bounded public destination discovery (plan.md Task 2 / 2A.6, L620-645).

Private input to ``runtime.target_resolver.TargetResolver`` ONLY -- never
imported by ``sdk.py``, ``mcp_engine.py``, or any CLI surface directly. Every
backend returns already-typed ``target_resolver.DestinationCandidate``
instances: no raw SearXNG/public-search dict ever crosses back into
``target_resolver.py`` or the orchestrator (the "2A.6 DestinationCandidate
boundary").

Backend order (each individually deadline-guarded; an exception or timeout
in one backend degrades without suppressing the others):

1. ``_well_known_directory_backend`` -- a small, hardcoded, versioned seed
   table of well-known public service origins. NOT a live call: this is the
   required built-in no-extra-key path (plan.md L638-641) so product
   readiness never depends on a public SearXNG instance or commercial search
   key.
2. ``_duckduckgo_html_backend`` and ``_wikipedia_opensearch_backend`` --
   bounded, keyless public search surfaces. Their snippets are untrusted
   candidate metadata only; Hydra still retrieves and verifies the selected
   destination before producing an answer.
3. ``_searxng_backend`` -- only runs when ``sdk.config.searxng_base_url`` is
   an explicit operator opt-in. Every request (including every result URL)
   is revalidated through ``hydra_aci.egress.EgressPolicy`` before use.

H5 (browser navigation) is not touched here -- a future browser-driven
discovery fallback must be dispatched through H5's existing owner, never
built in this module (plan.md 2A.1 invariant 2).
"""

from __future__ import annotations

import asyncio
import json
import re
import logging
import time
import urllib.parse
from html.parser import HTMLParser
from typing import Any

from ..capabilities import TrustLevel
from ..egress import EgressPolicy, normalize_url
from .target_resolver import (
    DestinationCandidate,
    GoalParse,
    _STOPWORDS,
    SCHEMA_VERSION,
    _candidate_id,
    _fit_score,
    _origin_only,
    _provenance_digest,
    _rank,
)


logger = logging.getLogger("hydra_aci.runtime.search_backends")

DUCKDUCKGO_HTML_ENDPOINT = "https://html.duckduckgo.com/html/"
WIKIPEDIA_OPENSEARCH_ENDPOINT = "https://en.wikipedia.org/w/api.php"
MAX_RESULTS_PER_BACKEND = 5
MAX_DISCOVERY_RESULTS = 10
MAX_SEARCH_RESPONSE_BYTES = 256_000
SEARCH_REQUEST_TIMEOUT_SECONDS = 4.0
MAX_QUERY_CHARS = 512

#: Bump when the seed table's shape/content changes materially.
WELL_KNOWN_DIRECTORY_VERSION = "2"

#: A small, hardcoded, versioned directory of well-known public services,
#: keyed by intent tag. NOT a live call (plan.md L638-641).
_WELL_KNOWN_DIRECTORY: tuple[dict[str, Any], ...] = (
    {
        "url": "https://aws.amazon.com/pricing/",
        "title": "AWS Pricing",
        "snippet": "Amazon Web Services cloud pricing overview.",
        "keywords": {"aws", "amazon", "cloud", "pricing", "hosting"},
    },
    {
        "url": "https://cloud.google.com/pricing",
        "title": "Google Cloud Pricing",
        "snippet": "Google Cloud Platform pricing overview.",
        "keywords": {"google", "gcp", "cloud", "pricing", "hosting"},
    },
    {
        "url": "https://azure.microsoft.com/en-us/pricing/",
        "title": "Azure Pricing",
        "snippet": "Microsoft Azure cloud pricing overview.",
        "keywords": {"azure", "microsoft", "cloud", "pricing", "hosting"},
    },
    {
        "url": "https://www.digitalocean.com/pricing",
        "title": "DigitalOcean Pricing",
        "snippet": "DigitalOcean cloud pricing overview.",
        "keywords": {"digitalocean", "cloud", "pricing", "hosting"},
    },
    {
        "url": "https://www.wikipedia.org",
        "title": "Wikipedia",
        "snippet": "Free online encyclopedia.",
        "keywords": {"wikipedia", "encyclopedia", "wiki", "reference"},
    },
    {
        "url": "https://www.amazon.com",
        "title": "Amazon",
        "snippet": "General online marketplace.",
        "keywords": {"amazon", "shop", "shopping", "buy", "purchase"},
    },
    {
        "url": "https://github.com",
        "title": "GitHub",
        "snippet": "Code hosting and collaboration platform.",
        "keywords": {"github", "code", "repository", "repo", "git"},
    },
    # A well-known public utility service reachable with no API key. The URL is
    # the service's structured JSON endpoint (current UTC time), so the goal-only
    # resolver hands the orchestrator a destination whose A3 direct-fetch rung
    # returns machine-readable data browserlessly (browser_launched=False) rather
    # than dead-ending at target_required. Generic keyword-keyed seed data, not a
    # class-specific branch: any current-time intent resolves through it.
    {
        "url": "https://timeapi.io/api/Time/current/zone?timeZone=UTC",
        "title": "Time API",
        "snippet": "Public keyless API returning the current date and time (UTC) as JSON.",
        "keywords": {"time", "clock", "timezone", "utc"},
    },
)


def _well_known_candidate(entry: dict[str, Any], goal_parse: GoalParse, now: float) -> DestinationCandidate:
    url = str(entry["url"])
    return DestinationCandidate(
        schema_version=SCHEMA_VERSION,
        candidate_id=_candidate_id("public_discovery", url),
        url=url,
        origin=_origin_only(url),
        title=str(entry["title"]),
        snippet=str(entry["snippet"]),
        source="public_discovery",
        trust=TrustLevel.DISCOVERED,
        side_effect=goal_parse.side_effect_hint,
        auth_available=False,
        capability_confidence=0.4,
        verifier_available=False,
        latency_estimate_ms=0.0,
        cost_estimate=None,
        retrieved_at=now,
        provenance_digest=_provenance_digest("public_discovery", url, now),
        intent_tags=tuple(sorted(str(value) for value in entry.get("keywords", ()))),
    )


async def _well_known_directory_backend(goal_parse: GoalParse) -> tuple[DestinationCandidate, ...]:
    tokens = set(goal_parse.entities)
    if not tokens:
        return ()
    now = time.time()
    matches = [entry for entry in _WELL_KNOWN_DIRECTORY if tokens & entry["keywords"]]
    return tuple(_well_known_candidate(entry, goal_parse, now) for entry in matches[:5])


def _build_egress_policy() -> EgressPolicy:
    """Factory seam so tests can inject a fake egress-approved endpoint."""

    return EgressPolicy()


def _query_text(goal_parse: GoalParse) -> str:
    query = (goal_parse.intent or " ".join(goal_parse.entities)).strip()
    return query[:MAX_QUERY_CHARS]


async def _fetch_search_surface(
    policy: EgressPolicy,
    endpoint: str,
    params: dict[str, str],
) -> bytes | None:
    search_url = f"{endpoint}?{urllib.parse.urlencode(params)}"
    decision = await policy.evaluate(search_url)
    if not decision.allowed:
        return None
    try:
        response = await policy.fetch(
            "GET",
            decision.url or search_url,
            timeout=SEARCH_REQUEST_TIMEOUT_SECONDS,
            max_bytes=MAX_SEARCH_RESPONSE_BYTES,
        )
    except Exception:
        return None
    if response.status_code != 200:
        return None
    return bytes(response.body[:MAX_SEARCH_RESPONSE_BYTES])


def _unwrap_duckduckgo_url(raw_url: str) -> str:
    value = str(raw_url or "").strip()
    if value.startswith("//"):
        value = f"https:{value}"
    try:
        parsed = urllib.parse.urlsplit(value)
    except ValueError:
        return value
    host = (parsed.hostname or "").lower()
    if host in {"duckduckgo.com", "www.duckduckgo.com", "html.duckduckgo.com"}:
        redirected = urllib.parse.parse_qs(parsed.query).get("uddg", [])
        if redirected:
            return str(redirected[0])
    return value


async def _approved_result_url(policy: EgressPolicy, raw_url: str) -> str | None:
    candidate = _unwrap_duckduckgo_url(raw_url)
    try:
        candidate = normalize_url(candidate)
    except ValueError:
        return None
    decision = await policy.evaluate(candidate)
    if not decision.allowed:
        return None
    try:
        return normalize_url(decision.url or candidate)
    except ValueError:
        return None


def _public_search_candidate(
    *,
    url: str,
    title: str,
    snippet: str,
    goal_parse: GoalParse,
    provider: str,
    confidence: float,
    latency_ms: float,
    now: float,
) -> DestinationCandidate:
    return DestinationCandidate(
        schema_version=SCHEMA_VERSION,
        candidate_id=_candidate_id("public_discovery", url),
        url=url,
        origin=_origin_only(url),
        title=title.strip() or url,
        snippet=snippet.strip(),
        source="public_discovery",
        trust=TrustLevel.DISCOVERED,
        side_effect=goal_parse.side_effect_hint,
        auth_available=False,
        capability_confidence=confidence,
        verifier_available=False,
        latency_estimate_ms=latency_ms,
        cost_estimate=None,
        retrieved_at=now,
        provenance_digest=_provenance_digest(f"public_discovery:{provider}", url, now),
        intent_tags=(),
    )


class _DuckDuckGoResultsParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._capture: tuple[int, str] | None = None
        self._capture_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._capture is not None:
            self._capture_depth += 1
            return
        values = {name: value or "" for name, value in attrs}
        classes = frozenset(values.get("class", "").split())
        if tag == "a" and "result__a" in classes:
            self.results.append(
                {"url": values.get("href", ""), "title": "", "snippet": ""}
            )
            self._capture = (len(self.results) - 1, "title")
            self._capture_depth = 1
        elif self.results and "result__snippet" in classes:
            self._capture = (len(self.results) - 1, "snippet")
            self._capture_depth = 1

    def handle_endtag(self, tag: str) -> None:
        del tag
        if self._capture is None:
            return
        self._capture_depth -= 1
        if self._capture_depth <= 0:
            self._capture = None
            self._capture_depth = 0

    def handle_data(self, data: str) -> None:
        if self._capture is None:
            return
        index, field = self._capture
        current = self.results[index][field]
        self.results[index][field] = f"{current} {data}".strip()


async def _duckduckgo_html_backend(
    goal_parse: GoalParse,
) -> tuple[DestinationCandidate, ...]:
    query = _query_text(goal_parse)
    if not query:
        return ()
    policy = _build_egress_policy()
    body = await _fetch_search_surface(policy, DUCKDUCKGO_HTML_ENDPOINT, {"q": query})
    if body is None:
        return ()
    parser = _DuckDuckGoResultsParser()
    try:
        parser.feed(body.decode("utf-8", errors="replace"))
        parser.close()
    except Exception:
        return ()

    now = time.time()
    candidates: list[DestinationCandidate] = []
    seen: set[str] = set()
    for raw in parser.results[: MAX_RESULTS_PER_BACKEND * 2]:
        canonical = await _approved_result_url(policy, raw.get("url", ""))
        if canonical is None or canonical in seen:
            continue
        seen.add(canonical)
        candidates.append(
            _public_search_candidate(
                url=canonical,
                title=raw.get("title", ""),
                snippet=raw.get("snippet", ""),
                goal_parse=goal_parse,
                provider="duckduckgo_html",
                confidence=0.35,
                latency_ms=350.0,
                now=now,
            )
        )
        if len(candidates) >= MAX_RESULTS_PER_BACKEND:
            break
    return tuple(candidates)


async def _wikipedia_opensearch_backend(
    goal_parse: GoalParse,
) -> tuple[DestinationCandidate, ...]:
    query = _query_text(goal_parse)
    if not query:
        return ()
    policy = _build_egress_policy()
    body = await _fetch_search_surface(
        policy,
        WIKIPEDIA_OPENSEARCH_ENDPOINT,
        {
            "action": "opensearch",
            "search": query,
            "limit": str(MAX_RESULTS_PER_BACKEND),
            "namespace": "0",
            "format": "json",
        },
    )
    if body is None:
        return ()
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ()
    if not isinstance(payload, list) or len(payload) < 4:
        return ()
    titles, snippets, urls = payload[1], payload[2], payload[3]
    if not all(isinstance(value, list) for value in (titles, snippets, urls)):
        return ()

    now = time.time()
    candidates: list[DestinationCandidate] = []
    seen: set[str] = set()
    for title, snippet, raw_url in list(zip(titles, snippets, urls))[
        : MAX_RESULTS_PER_BACKEND * 2
    ]:
        if not isinstance(raw_url, str):
            continue
        canonical = await _approved_result_url(policy, raw_url)
        if canonical is None or canonical in seen:
            continue
        seen.add(canonical)
        candidates.append(
            _public_search_candidate(
                url=canonical,
                title=str(title or canonical),
                snippet=str(snippet or ""),
                goal_parse=goal_parse,
                provider="wikipedia_opensearch",
                confidence=0.45,
                latency_ms=250.0,
                now=now,
            )
        )
        if len(candidates) >= MAX_RESULTS_PER_BACKEND:
            break
    return tuple(candidates)


async def _wikipedia_fulltext_backend(
    goal_parse: GoalParse,
) -> tuple[DestinationCandidate, ...]:
    """Last-resort discovery against an index that is not the one that failed.

    `_wikipedia_opensearch_backend` above is a TITLE lookup: it answers "is
    there an article called this", which finds nothing for a goal phrased as a
    sentence. `list=search` is full-text, and measured on three live goals it
    returned 200 every time using the shipping User-Agent -- including
    `List_of_U.S._states_and_territories_by_population` for a census goal.

    Kept out of the parallel batch on purpose. Wikipedia carries high trust, so
    pooling it into the healthy path lets a plausible-but-wrong article outrank
    a correct ordinary result -- for "character counter" it offers
    `List_of_Naruto_characters`, and the shared word clears the zero-relevance
    floor. Here, the alternative is not a worse answer but no run at all.
    """
    query = _query_text(goal_parse)
    if not query:
        return ()
    policy = _build_egress_policy()
    body = await _fetch_search_surface(
        policy,
        WIKIPEDIA_OPENSEARCH_ENDPOINT,
        {
            "action": "query",
            "list": "search",
            "srsearch": query,
            "srlimit": str(MAX_RESULTS_PER_BACKEND),
            "format": "json",
        },
    )
    if body is None:
        return ()
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ()
    if not isinstance(payload, dict):
        return ()
    hits = payload.get("query", {}).get("search") if isinstance(payload.get("query"), dict) else None
    if not isinstance(hits, list):
        return ()

    now = time.time()
    candidates: list[DestinationCandidate] = []
    seen: set[str] = set()
    for hit in hits[:MAX_RESULTS_PER_BACKEND]:
        if not isinstance(hit, dict):
            continue
        title = str(hit.get("title") or "").strip()
        if not title:
            continue
        raw_url = "https://en.wikipedia.org/wiki/" + urllib.parse.quote(
            title.replace(" ", "_"), safe="_(),'-."
        )
        canonical = await _approved_result_url(policy, raw_url)
        if canonical is None or canonical in seen:
            continue
        seen.add(canonical)
        candidate = _public_search_candidate(
            url=canonical,
            title=title,
            snippet=re.sub(r"<[^>]+>", "", str(hit.get("snippet") or "")),
            goal_parse=goal_parse,
            provider="wikipedia_fulltext",
            confidence=0.30,
            latency_ms=250.0,
            now=now,
        )
        # The same floor the pooling loop applies to every other search result.
        # Wikipedia's search is fuzzy and ALWAYS answers, so without this a goal
        # with no destination on the web ("asdkjhqwe nonexistent zzzz") would
        # mount a confidently-wrong article -- the exact failure the floor exists
        # to prevent, arriving through a rung that skipped it.
        if _fit_score(candidate, goal_parse) <= 0.0:
            logger.info(
                "search_backends: dropping zero-relevance fallback candidate %s",
                candidate.origin,
            )
            continue
        candidates.append(candidate)
    return tuple(candidates)


async def _searxng_backend(goal_parse: GoalParse, sdk: Any) -> tuple[DestinationCandidate, ...]:
    base_url = getattr(getattr(sdk, "config", None), "searxng_base_url", None)
    if not base_url:
        return ()

    policy = _build_egress_policy()
    query = _query_text(goal_parse)
    if not query:
        return ()

    search_url = f"{str(base_url).rstrip('/')}/search?{urllib.parse.urlencode({'q': query, 'format': 'json'})}"
    decision = await policy.evaluate(search_url)
    if not decision.allowed:
        logger.info("search_backends: SearXNG endpoint denied by egress policy, skipping")
        return ()

    try:
        response = await policy.fetch("GET", search_url, timeout=5.0)
    except Exception:
        logger.info("search_backends: SearXNG request failed, degrading to no candidates")
        return ()
    if response.status_code != 200:
        return ()

    try:
        payload = json.loads(response.body.decode("utf-8"))
    except Exception:
        return ()

    raw_results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(raw_results, list):
        return ()

    now = time.time()
    candidates: list[DestinationCandidate] = []
    seen_urls: set[str] = set()
    for raw in raw_results[:10]:
        if not isinstance(raw, dict):
            continue
        raw_url = raw.get("url")
        if not isinstance(raw_url, str) or not raw_url:
            continue
        result_decision = await policy.evaluate(raw_url)
        if not result_decision.allowed:
            continue
        try:
            canonical = normalize_url(result_decision.url or raw_url)
        except ValueError:
            continue
        if canonical in seen_urls:
            continue
        seen_urls.add(canonical)
        title = str(raw.get("title") or canonical)
        content = str(raw.get("content") or "")
        try:
            origin = _origin_only(canonical)
        except ValueError:
            continue
        candidates.append(
            DestinationCandidate(
                schema_version=SCHEMA_VERSION,
                candidate_id=_candidate_id("public_discovery", canonical),
                url=canonical,
                origin=origin,
                title=title,
                snippet=content,
                source="public_discovery",
                trust=TrustLevel.DISCOVERED,
                side_effect=goal_parse.side_effect_hint,
                auth_available=False,
                capability_confidence=0.35,
                verifier_available=False,
                latency_estimate_ms=300.0,
                cost_estimate=None,
                retrieved_at=now,
                provenance_digest=_provenance_digest("public_discovery", canonical, now),
                intent_tags=(),
            )
        )
    return tuple(candidates)


#: Conjunctions that separate the subjects of a multi-subject goal.
_SUBJECT_SPLIT_RE = re.compile(r",\s*|\s+and\s+|\s+vs\.?\s+|\s+versus\s+", re.IGNORECASE)

#: A capitalised run in the ORIGINAL goal text -- "Python", "Node.js", "Go",
#: "Stack Overflow". Capitalisation is the only signal available that a token
#: names a thing rather than describes one, and it is the same signal the
#: short-proper-name rule uses.
_SUBJECT_NAME_RE = re.compile(r"\b([A-Z][A-Za-z0-9+#]*(?:\.[A-Za-z0-9+#]+)*)\b")

#: A capital that a SENTENCE produced: text start, or right after `.`/`?`/`!`.
#: `_SUBJECT_SPLIT_RE` splits on commas, "and", "vs" and "versus" -- never on
#: sentence boundaries -- so such a word sits in the MIDDLE of its chunk and the
#: chunk-initial guard below can never see it.
_SENTENCE_OPENER_RE = re.compile(r"(?:\A|[.!?][\"')\]]*\s+)([A-Z][A-Za-z0-9+#]*)")


def _grammar_capitals(text: str) -> set[str]:
    """Words in *text* that are capitalised ONLY because a sentence starts.

    MEASURED on OB07, whose goal names two sites and whose run tried one:

        _goal_subjects -> ['According', 'Unicode', 'Consortium', 'IANA', ...]
        only the first `_MAX_SUBJECT_QUERIES` are ever searched

    "According" and "Tell" took two of the three slots and IANA, named
    explicitly in the goal, never got a query -- so no IANA destination existed
    and the run spent all 21 steps on unicode.org.

    A word is only rejected when EVERY occurrence opens a sentence. "Unicode"
    also appears in "the current Unicode standard", so it is a name and keeps
    its slot; a goal may legitimately begin a sentence with a real subject
    ("Go is at version 1.22. Compare that with Python...") and that still
    survives, because the rule asks where else the word appears rather than
    consulting a list of English opener words.
    """
    openers = {m.group(1).lower() for m in _SENTENCE_OPENER_RE.finditer(text)}
    if not openers:
        return set()
    opener_spans = {m.start(1) for m in _SENTENCE_OPENER_RE.finditer(text)}
    for match in _SUBJECT_NAME_RE.finditer(text):
        if match.start(1) not in opener_spans:
            openers.discard(match.group(1).lower())
    return openers


def _searchable_query(goal_parse: GoalParse) -> str:
    """The goal's own entity words, as a person would type them into a search box.

    A goal is written for a person -- "Use any online character-and-word counter
    tool to count the characters in this text and tell me the number" -- and as a
    query that is nearly worthless: it is a sentence, not a phrase. MEASURED on
    OB04, three consecutive runs returned `blocked / 0 steps` because the single
    full-goal query found nothing and there was no second attempt.

    Returns "" when the goal names no entities, so there is nothing to retry with
    and the caller gives up honestly rather than searching for noise.
    """
    entities = [e for e in getattr(goal_parse, "entities", ()) if len(e) > 2]
    return " ".join(entities[:8])


def _goal_names(goal_parse: GoalParse) -> list[str]:
    """Every distinct name the goal mentions, however many there are.

    Split out from :func:`_goal_subjects`, which answers a DIFFERENT question --
    "does this goal need more than one search?" -- and therefore returns [] for
    a single-subject goal. `target_resolver._is_entitys_own_site` was asking
    this question through that one, so the authority boost was inert on every
    goal naming exactly one thing: "what warranty does Bosch offer on this
    dishwasher" yielded no names, and `bosch-home.com` scored identically to
    `appliance-reviews.com/bosch-warranty`.

    Ordering is preserved, including the grammar-capital demotion, so
    `_goal_subjects` is exactly this list plus its own >1 rule.
    """
    return _extract_goal_names(goal_parse)


def _goal_subjects(goal_parse: GoalParse) -> list[str]:
    """The distinct named subjects of a goal, or [] when there is only one.

    A goal naming several things needs several SEARCHES. Measured on "the latest
    stable versions of Python, Node.js and Go": one query built from the whole
    goal returned nodejs.org twice, python.org and github.com -- no go.dev at
    all. The minority subject loses every slot before ranking runs, so no
    destination resolves for it and no sub-run can read it.

    Returns [] for a single-subject goal so it issues exactly the one query it
    always did.
    """
    subjects = _extract_goal_names(goal_parse)
    return subjects if len(subjects) > 1 else []


def _extract_goal_names(goal_parse: GoalParse) -> list[str]:
    """The shared name extraction behind `_goal_names` and `_goal_subjects`."""
    text = str(getattr(goal_parse, "intent", "") or "")
    if not text:
        return []
    subjects: list[str] = []
    seen: set[str] = set()
    grammar_capitals = _grammar_capitals(text)
    for chunk in _SUBJECT_SPLIT_RE.split(text):
        stripped = chunk.strip()
        if not stripped:
            continue
        for index, match in enumerate(_SUBJECT_NAME_RE.finditer(stripped)):
            # Skip a chunk-initial capital: it may just start the sentence.
            if match.start() == 0 and index == 0 and stripped is text:
                continue
            name = match.group(1)
            key = name.lower()
            # A SINGLE character is never a subject. `I` from "I'm writing
            # release notes" was extracted as one, and with the query cap it
            # evicted the last real subject: measured live, queries went to I,
            # Python and Node.js and none to Go, so no Go source was discovered
            # and the answer said it was never read. The slot allocator already
            # refuses to attribute a one-letter name (`r` matches
            # `/r/programming` on any site), so such a subject can only ever
            # burn a query and evict a real one. Both places keep one floor.
            if len(name) < 2 or key in seen or key in _STOPWORDS:
                continue
            seen.add(key)
            subjects.append(name)
    # DEMOTED, NOT DROPPED. A word that only ever opens a sentence is USUALLY
    # grammar ("According", "Tell"), but it can still be a real name -- "Go is
    # at version 1.22." names Go exactly once, at a sentence start, and nothing
    # structural separates the two cases. Discarding them lost that subject
    # outright; the harm actually measured on OB07 was different, and narrower:
    # "According" and "Tell" took two of the three query slots and IANA, named
    # explicitly in the goal, never got a search at all. Sorting them last fixes
    # the eviction while keeping every name. `sort` is stable, so the order
    # within each group is untouched.
    subjects.sort(key=lambda name: name.lower() in grammar_capitals)
    return subjects


def _subject_query(subject: str, subjects: list[str], goal_parse: GoalParse) -> str:
    """The search query for ONE subject of a multi-subject goal.

    The competing subjects are REMOVED, not merely out-weighted. Measured:
    prepending the subject to the whole goal still left the query naming all
    three projects, so the search for "Go" returned results about Python and
    Node and the Go batch came back EMPTY -- the minority subject lost again,
    one level deeper. Keeping the rest of the goal preserves the intent ("latest
    stable version"), which is what makes the query useful rather than a bare
    product name.
    """
    text = str(goal_parse.intent or "")
    for other in subjects:
        if other.lower() == subject.lower():
            continue
        text = re.sub(rf"\b{re.escape(other)}\b", " ", text, flags=re.IGNORECASE)
    condensed = " ".join(text.split())
    return f"{subject} {condensed}"[:MAX_QUERY_CHARS]


async def discover(
    goal_parse: GoalParse, *, sdk: Any = None, deadline_seconds: float = 5.0
) -> tuple[DestinationCandidate, ...]:
    """Bounded, deadline-guarded, degrading public discovery.

    Never raises: each backend is individually wrapped so an exception or
    timeout falls through to the next backend (or to an empty result).

    A goal naming SEVERAL subjects searches for each of them separately and
    pools the results, because one query for the whole goal returns what that
    query is mostly about and the minority subject is never found at all.
    """
    subjects = _goal_subjects(goal_parse) if goal_parse.wants_multi_destination else []
    if subjects:
        import dataclasses as _dc

        pooled: list[DestinationCandidate] = []
        seen_urls: set[str] = set()
        # THE ORDINARY QUERY FIRST, then top up only what it MISSED.
        #
        # The first version issued one query per subject unconditionally, plus a
        # fallback when they all came back empty -- four searches where there had
        # been one. Under a public search engine's rate limiting that is not four
        # times the coverage, it is four chances to be refused: measured, a live
        # R01 run got zero candidates and returned `blocked steps=0` with "goal-only
        # run requires Task 2 destination resolution", having found nothing at all,
        # on a goal that had resolved three destinations minutes earlier.
        #
        # One query is what the single-subject path has always spent and it
        # usually covers the majority subjects already. Only a subject with NO
        # candidate in that result needs a search of its own, so the common case
        # costs one request and the worst case costs one per genuinely missing
        # subject -- never a query for work already done.
        from .target_resolver import _candidate_subject

        base = list(await _discover_one(goal_parse, sdk=sdk, deadline_seconds=deadline_seconds))
        covered = {
            s for s in (_candidate_subject(c, subjects) for c in base) if s
        }
        missing = [s for s in subjects[:_MAX_SUBJECT_QUERIES] if s.lower() not in covered]
        per_subject: list[Any] = []
        if missing:
            per_subject = list(await asyncio.gather(*(
                _discover_one(
                    _dc.replace(goal_parse, intent=_subject_query(subject, subjects, goal_parse)),
                    sdk=sdk,
                    deadline_seconds=deadline_seconds,
                )
                for subject in missing
            )))
        # ROUND-ROBIN across the base result and each top-up, so a subject that
        # needed its own search is not ranked back below the majority ones -- the
        # crowding the per-subject search exists to prevent.
        ranked_batches = [
            list(_rank(tuple(batch), goal_parse))
            for batch in ([base] + per_subject) if batch
        ]
        for depth in range(MAX_DISCOVERY_RESULTS):
            for batch in ranked_batches:
                if depth >= len(batch):
                    continue
                candidate = batch[depth]
                if candidate.url in seen_urls:
                    continue
                seen_urls.add(candidate.url)
                pooled.append(candidate)
        if pooled:
            return tuple(pooled[:MAX_DISCOVERY_RESULTS])
    found = await _discover_one(goal_parse, sdk=sdk, deadline_seconds=deadline_seconds)
    if found:
        return found
    # ONE retry, with the goal's entities instead of its sentence. Only when the
    # full-goal query found NOTHING, so a goal that resolves normally issues
    # exactly the one query it always did. Bounded to one: two failed searches
    # mean the web has no obvious destination, not that a third phrasing finds
    # one.
    #
    # Deliberately NOT a guessed domain -- turning "character counter" into
    # charactercounter.com would mount whatever sits at that name and answer from
    # it. A confidently wrong source is worse than an honest "nothing found".
    query = _searchable_query(goal_parse)
    if query and query != goal_parse.intent:
        import dataclasses as _dc_retry

        logger.info(
            "discovery found nothing for the full goal -- retrying with its entities: %r",
            query,
        )
        found = await _discover_one(
            _dc_retry.replace(goal_parse, intent=query),
            sdk=sdk,
            deadline_seconds=deadline_seconds,
        )
        if found:
            return found

    # LAST RESORT: a different index, not a third phrasing of the same query.
    #
    # Everything above this line reaches the web through one provider --
    # measured, DuckDuckGo supplies every candidate while the opensearch and
    # searxng backends return 0 (the latter on its first line, being
    # unconfigured). So a provider that rate-limits us does not slow a run
    # down, it ends it at 0 steps with an empty trace: OB06 passed in 1 step
    # and failed as `blocked` twenty minutes later on the same HEAD.
    #
    # Wikipedia full-text needs no key and no configuration, which is the
    # point -- a fallback an operator has to switch on is not a fallback.
    return await _wikipedia_fulltext_backend(goal_parse)


#: Searches a multi-subject goal may issue. Matches the fan-out width, so a
#: subject that gets a query can actually get a destination slot.
_MAX_SUBJECT_QUERIES = 3


async def _discover_one(
    goal_parse: GoalParse, *, sdk: Any = None, deadline_seconds: float = 5.0
) -> tuple[DestinationCandidate, ...]:
    """One goal, one pass over the backends -- discovery as it has always been."""

    deadline = time.monotonic() + max(0.0, float(deadline_seconds))
    results: list[DestinationCandidate] = []

    remaining = max(0.01, deadline - time.monotonic())
    try:
        results.extend(await asyncio.wait_for(_well_known_directory_backend(goal_parse), timeout=remaining))
    except Exception:
        logger.info("search_backends: well-known-directory backend failed, degrading")

    # A deterministic directory hit is already a stronger destination than a
    # search-engine result and avoids unnecessary public-search traffic.
    #
    # But ONE hit cannot satisfy a goal that asked to compare across sites, and
    # short-circuiting on it left such runs with a single destination: live, a
    # goal for "at least two Indian shopping sites" matched one keyword row,
    # mounted amazon.com (not even .in), hit its WAF, and ended at steps=0 with
    # nothing to fall back to. When the goal wants several and the directory
    # found one, keep that hit AND let the search backends supply the rest.
    if results and not (goal_parse.wants_multi_destination and len(results) < 2):
        return _rank(tuple(results), goal_parse)[:MAX_DISCOVERY_RESULTS]

    remaining = max(0.01, deadline - time.monotonic())
    backends = (
        ("duckduckgo_html", _duckduckgo_html_backend(goal_parse)),
        ("wikipedia_opensearch", _wikipedia_opensearch_backend(goal_parse)),
        ("searxng", _searxng_backend(goal_parse, sdk)),
    )

    async def _bounded(name: str, operation: Any) -> tuple[DestinationCandidate, ...]:
        try:
            return await asyncio.wait_for(operation, timeout=remaining)
        except Exception:
            logger.info("search_backends: %s backend failed/timed out, degrading", name)
            return ()

    batches = await asyncio.gather(
        *(_bounded(name, operation) for name, operation in backends)
    )
    # Seeded with the directory hit that is now allowed to reach here, so a
    # search backend returning the same URL cannot occupy a second slot.
    seen_urls: set[str] = {candidate.url for candidate in results}
    for batch in batches:
        for candidate in batch:
            if candidate.url in seen_urls:
                continue
            # A search result with ZERO goal overlap is not a destination.
            # _rank already scores fit, but ranking alone cannot help when every
            # result is noise -- the least-bad of a bad set still got mounted and
            # the whole run was spent on the wrong site (measured: the goal
            # "asdkjhqwe nonexistent zzzz goal with no destination" resolved to
            # https://www.prydwen.gg/zenless at fit=0.0). It is also the entry
            # point for a poisoned title, which cannot buy relevance it does not
            # have. Returning nothing degrades honestly into no_candidates=True.
            # Only search-engine results are floored; the well-known directory
            # returns above this and is matched by construction.
            if _fit_score(candidate, goal_parse) <= 0.0:
                logger.info(
                    "search_backends: dropping zero-relevance candidate %s", candidate.origin
                )
                continue
            seen_urls.add(candidate.url)
            results.append(candidate)

    return _rank(tuple(results), goal_parse)[:MAX_DISCOVERY_RESULTS]
