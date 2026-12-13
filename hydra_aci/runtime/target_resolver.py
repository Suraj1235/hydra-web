"""Goal-only destination resolution (plan.md Task 2, L1183-1230).

``TargetResolver`` implements the resolution algorithm at plan.md L1197-1214:
parse the goal, prefer an explicit target, search active mounted sessions,
then fresh H8 memory, then trusted upstream MCP apps, then (only if still
empty) bounded public discovery -- normalizing every result through the
``DestinationCandidate`` boundary (plan.md 2A.6) -- rank candidates, and
either select one/a few, ask one clarification, or report no candidates.

This module is intentionally dependency-light: it never imports
``hydra_aci.sdk`` (which would risk an import cycle, since ``sdk.py`` imports
``runtime.orchestrator`` at module load time, and ``orchestrator.py`` only
imports this module lazily inside ``HydraOrchestrator.run``). Every helper
here takes already-constructed sdk-owned objects (``archive``,
``mcp_app_bridge``, ``kernel.sessions``) as parameters -- this module owns no
session/memory/vault state itself; Kernel/H8/the MCP pool remain the sole
owners per the boundary invariants (plan.md 2A.1).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Literal, Optional, Sequence, Union
from urllib.parse import urlparse

from ..capabilities import CostEstimate, TrustLevel, normalize_origin
from ..memory.freshness import FreshnessPolicy
from ..side_effects import SideEffect
from ..text_scoring import goal_value_types


logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1"

#: The only sources a DestinationCandidate may ever claim provenance from.
CandidateSource = Literal[
    "explicit_target",
    "mounted_session",
    "h8_memory",
    "mcp_app",
    "public_discovery",
]
_VALID_SOURCES = frozenset(
    {"explicit_target", "mounted_session", "h8_memory", "mcp_app", "public_discovery"}
)


# ---------------------------------------------------------------------------
# Secret / instruction-injection scrubbing
# ---------------------------------------------------------------------------

#: Free-text credential shapes that must never survive into a candidate's
#: title/snippet/url (untrusted web/API content is DATA, never policy --
#: plan.md 2A.1). Redacted, not merely flagged, so a candidate can never
#: carry creds even if a caller forgets to call ``to_public_dict()``.
_CREDENTIAL_TEXT_RE = re.compile(
    r"(?i)("
    r"api[_-]?key\s*[:=]\s*[^\s,;]+"
    r"|authorization\s*:\s*bearer\s+[^\s,;]+"
    r"|password\s*[:=]\s*[^\s,;]+"
    r"|secret\s*[:=]\s*[^\s,;]+"
    r"|cookie\s*:\s*[^\s,;]+"
    r"|access[_-]?token\s*[:=]\s*[^\s,;]+"
    r")"
)


def _redact_free_text(value: str) -> str:
    """Redact credential-shaped substrings out of untrusted title/snippet text."""

    return _CREDENTIAL_TEXT_RE.sub("[REDACTED]", str(value or ""))


def _assert_no_url_credentials(url: str) -> None:
    parsed = urlparse(str(url or ""))
    if parsed.username or parsed.password:
        raise ValueError("candidate url must not carry embedded credentials")


def _parse_updated_at(value: Any) -> Optional[float]:
    """Best-effort conversion of an H8 ``site_profiles.updated_at`` SQLite
    ``TIMESTAMP`` string (``YYYY-MM-DD HH:MM:SS``, UTC) into a Unix epoch
    float, for building a ``FreshnessPolicy(observed_at=...)``. Mirrors
    ``hydra_aci.sdk.HydraSDK._parse_archive_timestamp`` without importing
    ``hydra_aci.sdk`` (see module docstring). Returns ``None`` on any parse
    failure -- the safe direction: ``FreshnessPolicy.is_expired()`` then
    always reports stale rather than silently trusting an unparsed value.
    """

    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value:
        try:
            return (
                datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
                .replace(tzinfo=timezone.utc)
                .timestamp()
            )
        except ValueError:
            return None
    return None


def _candidate_id(source: str, url: str) -> str:
    digest = hashlib.sha256(f"{source}:{url}".encode("utf-8")).hexdigest()[:24]
    return f"cand_{digest}"


def _provenance_digest(source: str, url: str, retrieved_at: float) -> str:
    payload = f"{source}|{url}|{retrieved_at:.3f}"
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _origin_only(url: str) -> str:
    """Return just the ``scheme://host[:port]`` portion of *url*.

    ``capabilities.normalize_origin`` rejects a value carrying a path/query
    (as most destination URLs do), so the path/query must be stripped before
    normalization -- the candidate's ``url`` field keeps the full URL, its
    ``origin`` field is always path-free.
    """

    parsed = urlparse(str(url or ""))
    if not parsed.scheme or not parsed.hostname:
        raise ValueError(f"cannot derive an origin from url: {url!r}")
    netloc = parsed.hostname
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return normalize_origin(f"{parsed.scheme}://{netloc}")


# ---------------------------------------------------------------------------
# DestinationCandidate -- the 2A.6 boundary every backend must cross through
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DestinationCandidate:
    """A single ranked candidate destination for a goal-only run.

    Every field is bounded, redaction-safe DATA -- never a raw untrusted
    page/API instruction. ``title``/``snippet`` are free text but are
    scrubbed of credential-shaped substrings at construction time; there is
    deliberately no "instruction"/"directive" field a planner could ever be
    tempted to treat as privileged content.
    """

    schema_version: str
    candidate_id: str
    url: str
    origin: str
    title: str
    snippet: str
    source: str
    trust: TrustLevel
    side_effect: SideEffect
    auth_available: bool
    capability_confidence: float
    verifier_available: bool
    latency_estimate_ms: Optional[float]
    cost_estimate: Optional[CostEstimate]
    retrieved_at: float
    provenance_digest: str
    intent_tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.source not in _VALID_SOURCES:
            raise ValueError(f"invalid DestinationCandidate.source: {self.source!r}")
        if not (0.0 <= float(self.capability_confidence) <= 1.0):
            raise ValueError("capability_confidence must be within [0.0, 1.0]")
        _assert_no_url_credentials(self.url)
        object.__setattr__(self, "origin", normalize_origin(self.origin))
        object.__setattr__(self, "title", _redact_free_text(self.title)[:512])
        object.__setattr__(self, "snippet", _redact_free_text(self.snippet)[:1024])
        object.__setattr__(self, "trust", TrustLevel(self.trust))
        object.__setattr__(self, "side_effect", SideEffect(self.side_effect))
        object.__setattr__(self, "intent_tags", tuple(str(tag) for tag in self.intent_tags))

    def to_public_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "schema_version": self.schema_version,
            "candidate_id": self.candidate_id,
            "url": self.url,
            "origin": self.origin,
            "title": self.title,
            "snippet": self.snippet,
            "source": self.source,
            "trust": self.trust.value,
            "side_effect": self.side_effect.value,
            "auth_available": self.auth_available,
            "capability_confidence": self.capability_confidence,
            "verifier_available": self.verifier_available,
            "latency_estimate_ms": self.latency_estimate_ms,
            "cost_estimate": (
                {
                    "requests": self.cost_estimate.requests,
                    "bytes": self.cost_estimate.bytes,
                    "latency_ms": self.cost_estimate.latency_ms,
                }
                if self.cost_estimate is not None
                else None
            ),
            "retrieved_at": self.retrieved_at,
            "provenance_digest": self.provenance_digest,
            "intent_tags": list(self.intent_tags),
        }
        # Defense in depth: even though __post_init__ already scrubbed
        # title/snippet, re-assert nothing credential-shaped is being handed
        # to a caller (e.g. a future field added without going through
        # __post_init__'s redaction).
        for key in ("title", "snippet", "url"):
            if _CREDENTIAL_TEXT_RE.search(str(payload.get(key) or "")):
                raise ValueError(f"candidate {key!r} still carries credential-shaped text")
        return payload


# ---------------------------------------------------------------------------
# Goal parsing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GoalParse:
    intent: str
    entities: tuple[str, ...]
    constraints: tuple[str, ...]
    side_effect_hint: SideEffect
    explicit_target: Optional[str]
    wants_multi_destination: bool


_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "this", "that", "from", "into", "onto",
        "please", "can", "you", "me", "my", "our", "your", "find", "get",
        "want", "need", "search", "look", "check", "some", "any", "all",
        "about", "then", "when", "what", "which", "how", "does", "just",
    }
)

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._-]{2,}")

#: Short names the goal itself marks as proper nouns. `_TOKEN_RE`'s three-char
#: floor exists to keep "of"/"in"/"is" out of the entity set -- `_fit_score`
#: divides by the entity count, so admitting them dilutes every real match --
#: but it also silently deletes REAL subjects: measured, "Go" in "the latest
#: stable versions of Python, Node.js and Go" is not an entity at all, so
#: discovery never searches for it, no destination resolves, and the answer can
#: only report that the source was never read.
#:
#: A short token is admitted only when the ORIGINAL text capitalises it in a
#: position where capitalisation carries information -- i.e. not sentence-
#: initial, where every word is capitalised anyway. "Go" in "...and Go right
#: now" qualifies; "Go" in "Go to the checkout" does not.
_SHORT_PROPER_NAME_RE = re.compile(r"(?<![.!?]\s)(?<!^)\b([A-Z][A-Za-z+#]?)\b")


def _short_proper_names(text: str) -> set[str]:
    """Two-character subjects the goal capitalised: Go, R, C, C#, Vue's peers."""
    names: set[str] = set()
    for sentence in re.split(r"(?<=[.!?])\s+", str(text or "")):
        stripped = sentence.strip()
        if not stripped:
            continue
        # Skip the first word: sentence-initial capitalisation says nothing.
        for match in _SHORT_PROPER_NAME_RE.finditer(stripped):
            if match.start() == 0:
                continue
            names.add(match.group(1).lower())
    return names
_URL_RE = re.compile(r"https?://[^\s)>\]]+", re.IGNORECASE)
_DOMAIN_RE = re.compile(r"\b([a-z0-9][a-z0-9-]*\.(?:com|org|net|io|dev|co|gov|edu))\b", re.IGNORECASE)

#: A small, versioned, hardcoded map of well-known public services a goal
#: might name without a URL ("post this on github"). NOT a live directory
#: call -- this is the built-in no-extra-key path (plan.md 2A.6).
_SERVICE_ALIASES: Dict[str, str] = {
    "github": "https://github.com",
    "gitlab": "https://gitlab.com",
    "wikipedia": "https://www.wikipedia.org",
    "youtube": "https://www.youtube.com",
    "amazon": "https://www.amazon.com",
    "reddit": "https://www.reddit.com",
    "twitter": "https://twitter.com",
    "linkedin": "https://www.linkedin.com",
    "stackoverflow": "https://stackoverflow.com",
    "google": "https://www.google.com",
    "gmail": "https://mail.google.com",
    "hackernews": "https://news.ycombinator.com",
}

_FINANCIAL_VERBS = frozenset(
    {"buy", "purchase", "pay", "checkout", "order", "subscribe", "donate", "transfer", "book"}
)
_DESTRUCTIVE_VERBS = frozenset(
    {"delete", "remove", "destroy", "cancel", "deactivate", "unsubscribe", "revoke"}
)
_MUTATING_VERBS = frozenset(
    {
        "send", "post", "create", "update", "submit", "upload", "publish",
        "register", "comment", "reply", "edit", "message", "sign", "file",
        # "open" is deliberately NOT here. On the web it is the most ordinary
        # READ verb there is -- open a page, open a PDF, open the link -- and
        # classifying it as mutating sent a plain "open its PDF on arXiv and
        # tell me what is printed inside" through the consequential path, where
        # the run ended at steps=0 having done nothing. Its genuinely mutating
        # senses ("open an issue", "open a pull request") are already carried by
        # `create`/`submit`/`file` in this same set.
    }
)
_READ_VERBS = frozenset(
    {
        "find", "search", "read", "compare", "look", "check", "review",
        "research", "browse", "fetch", "list", "show", "summarize", "get",
    }
)
_MULTI_DEST_TERMS = (
    "compare", "across sites", "find sources", "research", "alternatives",
    "options", "several", "multiple sites", "which site", "best site",
    # Live goals say it plainly and still missed: "at least three different
    # booking or fare-comparison platforms" matched NOTHING, because "compare"
    # is not a substring of "comparison". Every term below is unambiguously
    # plural on its own, so a genuine one-target goal ("buy the cheapest
    # ticket") is still not dragged in.
    "comparison", "platforms", "at least two", "at least three",
    "different sites", "each platform",
)


#: Words that turn the token after them into a NOUN. "an order", "its order",
#: "the book", "author order", "ascending order" all NAME a thing; none of them
#: ask for one. Matching a consequential verb anywhere in the goal classified a
#: large class of ordinary reads as consequential -- live, "how the author order
#: was chosen" made a PDF read FINANCIAL and the run ended at steps=0 having
#: done nothing. The same misfire is already recorded in this file for "do NOT
#: book anything", where it was patched in the CONSUMER of the classification
#: rather than here, so the next goal saying "order" hit it through a different
#: consumer.
_NOUN_MARKERS = frozenset(
    {
        # determiners / possessives
        "a", "an", "the", "this", "that", "these", "those", "its", "their",
        "his", "her", "our", "your", "my", "each", "any", "some", "no",
        # prepositions that front a noun phrase ("in order to", "of order")
        "in", "of", "by", "for", "with", "about", "on", "at",
        # interrogatives -- "what book", "which order" name a thing
        "what", "which", "whose", "whichever",
        # negations -- "do NOT book anything" is the opposite of an instruction
        # to book, and read it as one is how a compare-fares goal became
        # FINANCIAL and asked the user which single site they meant
        "not", "never", "without", "avoid", "dont",
        # common noun-modifiers seen live
        "word", "author", "sort", "ascending", "descending", "alphabetical",
        "chronological", "reverse", "display", "column", "tab", "page",
        "phone", "address", "purchase", "work", "note", "text", "first",
        "second", "third", "last", "next", "same", "wrong", "right",
    }
)


def _action_tokens(lowered: str) -> set[str]:
    """The goal's tokens, minus those being used to NAME something.

    A consequential term is only consequential when it is the ACTION. Approximated
    without a parser: a term immediately preceded by a determiner, possessive,
    fronting preposition or noun-modifier is a noun ("an order", "author order",
    "the book"), so it is dropped before the verb sets are consulted.

    This narrows CLASSIFICATION only. The autonomy layer's money/MFA pause is a
    separate mechanism and is unaffected.
    """
    words = _TOKEN_RE.findall(lowered)
    acting: set[str] = set()
    for index, word in enumerate(words):
        if index and words[index - 1] in _NOUN_MARKERS:
            continue
        acting.add(word)
    return acting


#: Framing that makes a goal a QUESTION about an action rather than a request to
#: perform it. Measured: "how do I delete my account" classified DESTRUCTIVE and
#: "what happens if I buy the annual plan" classified FINANCIAL, so a run that
#: needed to read a help page stopped for a human approval with nothing to
#: approve. Live, a packaging goal containing the word "install" came back
#: `pending_human` at 9 steps with an empty answer on one run and passed on the
#: next.
_ASKING_ABOUT_RE = re.compile(
    r"\bhow (?:do|can|would|should) (?:i|you|we)\b"
    r"|\bwhat happens if\b"
    r"|\bwhat (?:do|does|would) (?:i|you|we) need to\b"
    r"|\bis it possible to\b"
    r"|\bwhat is the process for\b"
    r"|\bexplain how to\b"
    r"|\bcan i\b",
    re.IGNORECASE,
)

#: ...but an imperative aimed at the agent overrides the question framing. A goal
#: that ASKS and also INSTRUCTS keeps its consequential effect: an unnecessary
#: pause is recoverable, an unwanted purchase is not.
_ALSO_COMMANDS_RE = re.compile(
    r"\b(?:for me|do it|go ahead|then (?:do|buy|delete|cancel|purchase)"
    r"|and (?:do|buy|delete|cancel|purchase|remove) it)\b",
    re.IGNORECASE,
)


def _asks_about_rather_than_requests(text: str) -> bool:
    """True when the goal is INTERROGATIVE about an action, not a request for it.

    Deliberately narrow and one-directional. Downgrading a real destructive goal
    to a read would be far worse than the bug this fixes, so anything that also
    issues an instruction keeps its effect, and anything ambiguous keeps it too.
    """
    if not text or not _ASKING_ABOUT_RE.search(text):
        return False
    return not _ALSO_COMMANDS_RE.search(text)


def parse_goal(goal: str) -> GoalParse:
    """Deterministic (regex/keyword) goal parser -- no LLM required.

    Detects an explicit URL/domain/well-known-service name, classifies the
    dominant side-effect hint from verb cues, and flags research-style goals
    implying multiple credible destinations.
    """

    text = str(goal or "")
    lowered = text.lower()

    explicit_target: Optional[str] = None
    url_match = _URL_RE.search(text)
    if url_match:
        explicit_target = url_match.group(0).rstrip(").,;:'\"")
    else:
        for name, origin in _SERVICE_ALIASES.items():
            if re.search(rf"\b{re.escape(name)}\b", lowered):
                explicit_target = origin
                break
        if explicit_target is None:
            domain_match = _DOMAIN_RE.search(lowered)
            if domain_match:
                explicit_target = f"https://{domain_match.group(1)}"

    tokens = set(_TOKEN_RE.findall(lowered))
    tokens |= _short_proper_names(text)
    entities = tuple(sorted(tokens - _STOPWORDS))
    acting = _action_tokens(lowered)

    # A QUESTION about an action is not a request to perform it. The verb is
    # present either way, so without this the goal inherits the action's effect
    # and a read gets gated behind a human approval that has nothing to approve.
    asking = _asks_about_rather_than_requests(lowered)

    if acting & _FINANCIAL_VERBS and not asking:
        side_effect_hint = SideEffect.FINANCIAL
    elif acting & _DESTRUCTIVE_VERBS and not asking:
        side_effect_hint = SideEffect.DESTRUCTIVE
    elif acting & _MUTATING_VERBS and not asking:
        side_effect_hint = SideEffect.MUTATING
    elif tokens & _READ_VERBS:
        side_effect_hint = SideEffect.READ_ONLY
    else:
        side_effect_hint = SideEffect.UNKNOWN

    wants_multi_destination = any(term in lowered for term in _MULTI_DEST_TERMS)

    return GoalParse(
        intent=text.strip(),
        entities=entities,
        constraints=(),
        side_effect_hint=side_effect_hint,
        explicit_target=explicit_target,
        wants_multi_destination=wants_multi_destination,
    )


# ---------------------------------------------------------------------------
# Ranking (plan.md L1209-1211): fit, trust, auth, side-effect risk,
# confidence, verifier, latency, cost -- a deterministic weighted sum, no ML.
# Each factor's weight is large enough to dominate every lower-priority
# factor combined, producing a de-facto lexicographic ordering while
# remaining one simple, testable, table-drivable sum.
# ---------------------------------------------------------------------------

_TRUST_SCORE: Dict[TrustLevel, float] = {
    TrustLevel.UNTRUSTED: 0.0,
    TrustLevel.DISCOVERED: 0.25,
    TrustLevel.OBSERVED: 0.5,
    TrustLevel.TRUSTED: 0.75,
    TrustLevel.VERIFIED: 1.0,
}

#: Higher is safer (lower side-effect risk).
_SIDE_EFFECT_SAFETY: Dict[SideEffect, float] = {
    SideEffect.READ_ONLY: 1.0,
    SideEffect.IDEMPOTENT_WRITE: 0.8,
    SideEffect.AUTHENTICATION: 0.6,
    SideEffect.UNKNOWN: 0.5,
    SideEffect.MUTATING: 0.4,
    SideEffect.DESTRUCTIVE: 0.2,
    SideEffect.FINANCIAL: 0.1,
}

_CONSEQUENTIAL_EFFECTS = frozenset({SideEffect.MUTATING, SideEffect.DESTRUCTIVE, SideEffect.FINANCIAL})


#: Separators INSIDE a `_TOKEN_RE` token. The pattern deliberately keeps dots
#: and hyphens so a hostname or filename survives as one unit -- but that made a
#: slug's own words unreachable, which is how the web names almost everything.
_SUBTOKEN_SPLIT_RE = re.compile(r"[._-]+")


def _candidate_haystack(candidate: DestinationCandidate) -> set[str]:
    """Every word a candidate can be matched on.

    `_TOKEN_RE` treats ``.`` and ``-`` as part of a token, so
    ``https://data.iana.org/TLD/tlds-alpha-by-domain.txt`` tokenizes to
    ``['https', 'data.iana.org', 'tld', 'tlds-alpha-by-domain.txt']`` -- the
    word "tlds" is never produced, and a goal asking how many TLDs there are
    scored 0.000 against the one file that answers it. The same silence applies
    to ``/debt-to-the-penny`` and to every other hyphenated path, which is to
    say most of the web.

    The compound token is KEPT alongside its parts, so splitting only ever ADDS
    matches and can never lose one that used to be found. The three-character
    floor is `_TOKEN_RE`'s own, so splitting cannot smuggle back the two-letter
    noise that floor exists to exclude.

    Search snippets are untrusted discovery metadata, never answer evidence and
    never a ranking signal, so they are not in here.
    """
    text = f"{candidate.title} {candidate.url} {' '.join(candidate.intent_tags)}".lower()
    tokens = set(_TOKEN_RE.findall(text))
    for token in list(tokens):
        tokens.update(
            part for part in _SUBTOKEN_SPLIT_RE.split(token) if len(part) >= 3
        )
    return tokens


def _fit_score(candidate: DestinationCandidate, goal_parse: GoalParse) -> float:
    if not goal_parse.entities:
        return 0.5
    overlap = set(goal_parse.entities) & _candidate_haystack(candidate)
    return len(overlap) / max(1, len(goal_parse.entities))


#: Destination-side evidence that a candidate CARRIES a kind of value, keyed by
#: the SAME names as text_scoring.VALUE_PATTERNS / goal_value_types -- the goal
#: side and the destination side are one vocabulary, so they cannot drift. Kept
#: deliberately short and distinctive: the term is bonus-only, so a miss costs a
#: candidate nothing, while a loose marker (e.g. "date", a substring of "update"
#: and "candidate") would hand out a bonus no destination earned.
_DATA_KIND_MARKERS: Dict[str, tuple[str, ...]] = {
    "version": ("version", "release", "changelog", "download"),
    "price": (
        "price", "pricing", "fare", "cost", "deals", "buy", "shop", "store",
        "booking", "ticket", "checkout",
    ),
    "date": ("schedule", "calendar", "timetable", "timings", "hours", "history", "archive"),
    "count": (
        "statistics", "stats", "census", "population", "ranking", "rating",
        "review", "leaderboard",
    ),
    # THE VOCABULARY HAD DRIFTED, WHICH THE COMMENT ABOVE SAYS IT CANNOT.
    # `goal_value_types` emits eight kinds; this table carried four. The other
    # four hit `.get(kind, ())` -> empty markers -> `carried = 0` -> a flat 0.0
    # for EVERY candidate, and `_DATA_KIND_WEIGHT` (250_000) is by its own
    # docstring bigger than every lower tier combined. So on any goal seeking a
    # time, a percentage or a quantity the largest source-selection signal was
    # switched off, silently. "What time does it open" and "what percentage of"
    # are not edge cases; they are ordinary web questions.
    "time": ("opening-hours", "hours", "timetable", "timings", "schedule", "showtimes"),
    "percent": ("percent", "percentage", "statistics", "stats"),
    "quantity": (
        "specifications", "specs", "measurements", "dimensions",
        "statistics", "stats", "forecast", "weather",
    ),
}

#: Kinds `goal_value_types` can emit that deliberately have NO destination-side
#: marker, each with the reason. An exclusion is a decision; an omission is the
#: bug above. `test_the_two_vocabularies_cannot_drift` accepts a kind only if it
#: is marked or listed here, so the ninth kind cannot drift in silently.
_UNMARKABLE_VALUE_KINDS: Dict[str, str] = {
    "hexid": (
        "A hex identifier (commit sha, colour code) is carried by pages whose "
        "words are the SUBJECT's, not the kind's -- a repo's commit page says "
        "the repo's name. The only candidate markers ('sha', 'hex', 'hash') are "
        "substrings of ordinary words ('shape', 'shanghai', 'hashtag'), which "
        "is exactly the loose-marker failure this table's comment warns about: "
        "a bonus no destination earned. Better unscored than wrongly scored."
    ),
}

#: A tier of its own, strictly between fit and trust:
#:   * > 111_110 -- the sum of EVERY lower tier at maximum (trust 100_000 +
#:     auth 10_000 + safety 1_000 + confidence 100 + verifier 10), so carrying
#:     the sought kind outranks a verified, authenticated, verifier-backed
#:     destination that does not, and always breaks _rank's candidate_id
#:     tie-break (which only decides an exact tie);
#:   * = one QUARTER of the fit tier, so lexical fit still dominates: this term
#:     can only reorder candidates whose fit ratios differ by less than 0.25 --
#:     precisely the "shares the goal's words, holds none of its data" band.
_DATA_KIND_WEIGHT = 250_000.0


def _data_kind_fit(candidate: DestinationCandidate, goal_parse: GoalParse) -> float:
    """Fraction of the value kinds the goal seeks that this destination shows
    evidence of carrying. Zero -- never negative -- when the goal implies no
    kind, so a goal with no data-kind cue leaves ranking exactly as it was."""

    kinds = goal_value_types(goal_parse.intent)
    if not kinds:
        return 0.0
    # title + url ONLY. `snippet` is attacker-authored discovery metadata and is
    # already barred from _fit_score for that reason; `intent_tags` is, for
    # session/H8/MCP candidates, goal_parse.entities echoed straight back (see
    # the four construction sites below), so scoring it would hand every
    # remembered destination a free match on the very goal it is ranked for.
    haystack = f"{candidate.title} {candidate.url}".lower()
    carried = sum(
        1
        for kind in kinds
        if any(marker in haystack for marker in _DATA_KIND_MARKERS.get(kind, ()))
    )
    return carried / len(kinds)


#: A page that IS the data, versus a page ABOUT the data. Kind-INDEPENDENT, so
#: it cannot live in `_DATA_KIND_MARKERS` -- "dataset" is no more evidence of a
#: price than of a count. Matched against title + url only, for the same reason
#: `_data_kind_fit` is: `snippet` is attacker-authored and `intent_tags` echoes
#: the goal back for remembered destinations.
_DATA_BEARING_MARKERS: tuple[str, ...] = (
    "dataset", "/data/", "/api/", "api.", ".csv", ".json", "download",
    "/records", "/table", "/export",
    # A raw data file IS the data. `.csv`/`.json` were listed and their equally
    # common siblings were not, so a `.txt` list or a `.tsv`/`.xml` export --
    # the exact shape of a countable published dataset -- carried no evidence
    # of carrying data at all.
    ".txt", ".tsv", ".xml",
)
_COMMENTARY_MARKERS: tuple[str, ...] = (
    "guide", "understanding", "explainer", "explained", "tutorial", "overview",
    "/faq", "introduction", "/learn", "/about", "what-is", "how-to",
)

#: Weight of "this destination carries the data rather than describing it".
#: Sized against the MEASURED gap it exists to close: OB10's dataset lost to the
#: explainer by 0.077 of fit, i.e. 77_000 at the 1_000_000 fit tier. At 100_000
#: this reorders only candidates whose fit differs by less than a TENTH -- an
#: even narrower band than `_DATA_KIND_WEIGHT`'s quarter -- so a clearly
#: better-fitting destination still wins on fit alone.
_PRIMARY_SOURCE_WEIGHT = 100_000.0


def _host_label(url: str) -> str:
    """The leftmost hostname label, e.g. ``data`` for ``data.iana.org``."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001 - an unparsable URL simply has no label
        return ""
    return host.split(".", 1)[0] if host else ""


def _primary_source_fit(candidate: DestinationCandidate, goal_parse: GoalParse) -> float:
    """+1 when the destination carries data, -1 when it explains data, else 0.

    MEASURED at c79a230 on OB10's real candidate set:

        353227  fit=0.308  kind=0.00  /americas-finance-guide/national-debt/
                'Understanding the National Debt | U.S. Treasury Fiscal Data'
        276304  fit=0.231  kind=0.00  /datasets/debt-to-the-penny
                'Debt to the Penny - U.S. Treasury Fiscal Data'   <- HOLDS it

    The explainer won BECAUSE its title describes the question better, while the
    dataset that carries the number has a terse domain title. `_data_kind_fit`
    exists for exactly this and scored **0.00 on every candidate** -- its
    `count` markers are statistics/census/population/... and a dataset called
    "Debt to the Penny" matches none. `_OWN_SITE_WEIGHT` (20_000) cannot bridge
    a 77_000 gap, and raising it was tried, reverted, and is pinned by tests.

    GATED ON VALUE-SEEKING GOALS, which is what makes it safe. A goal implying no
    value kind is asking for an EXPLANATION, and then the guide IS the right
    destination -- C7 reads MDN, whose pages live under `/Guide/` paths and must
    never be demoted for it.

    Data wins over commentary when a page somehow carries both markers: an API
    reference under `/guide/` still serves the data.
    """
    if not goal_value_types(goal_parse.intent):
        return 0.0
    haystack = f"{candidate.title} {candidate.url}".lower()
    # A `data.`/`api.` HOST is the machine-readable copy a publisher points at,
    # and only the PATH forms (`/data/`, `/api/`) were listed -- so
    # `data.iana.org/TLD/tlds-alpha-by-domain.txt` carried no evidence of
    # carrying data. Matched as a host LABEL, never as a substring: `data.` as
    # plain text also matches `fiscaldata.treasury.gov`, which would make every
    # guide on that host "data-bearing" and invert the one case this term was
    # built for.
    if _host_label(candidate.url) in {"data", "api"}:
        return 1.0
    if any(marker in haystack for marker in _DATA_BEARING_MARKERS):
        return 1.0
    if any(marker in haystack for marker in _COMMENTARY_MARKERS):
        return -1.0
    return 0.0


#: Weight of "this host is named for something the goal names". Chosen against
#: its neighbours rather than picked round: one trust step is 0.25 * 100_000 =
#: 25_000, so this can never promote a page over a better-trusted one, and it
#: sits above auth (10_000) so it still decides between two equally-trusted
#: candidates -- which is the tie it exists to break.
# A TIE-BREAK, deliberately smaller than one trust level -- three tests assert
# that directly, and raising it was tried and reverted. Being an entity's own
# site must not outrank fitting the goal better (`versionlog.com/python` beats
# `python.org/jobs` for a versions goal) nor outrank a more trusted source.
#
# This LOOKS like the lever for OB01, where `edgarscout.com` outranks `sec.gov`
# for a goal naming the SEC in prose, and it is not: `fit` is weighted
# 1_000_000 and is the fraction of the goal's entities appearing in the
# candidate's TITLE and URL (`_fit_score` deliberately excludes the snippet).
# A page ABOUT a subject repeats the goal's words in its title; the authority
# simply IS the subject and does not. So fit RATES the parasite higher, and no
# constant here can correct a wrong measurement without breaking the three
# contracts above.
_OWN_SITE_WEIGHT = 20_000.0


def _is_entitys_own_site(candidate: DestinationCandidate, goal_parse: GoalParse) -> bool:
    """True when the HOST is named for something the goal names.

    `python.org` for a goal about Python, `go.dev` for Go, `bosch-home.com` for
    Bosch -- as against `versionlog.com` or `appliance-reviews.com`, which are
    named for what they do rather than for what was asked about. Measured: five
    candidates including `www.python.org`, `devguide.python.org` and
    `versionlog.com/python` scored 387146.0761 apiece, so "that project's own
    website" was decided by a hash tie-break and the tracker won.

    Only the registrable labels count, never the path -- `versionlog.com/python`
    is a page ABOUT Python, not Python's site, and that distinction is the whole
    point. Labels are compared whole, so `django` does not qualify as `go`'s
    site and `pythonista-blog` does not qualify as Python's.
    """
    try:
        host = (urlparse(candidate.url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return False
    if not host:
        return False
    labels = {label for part in host.split(".") for label in part.split("-")}
    # FILLER WORDS CANNOT CONFER AUTHORITY. `_STOPWORDS` runs at parse time and
    # is thinner than it looks: for OB01 it lets through `are`, `say`, `net`,
    # `plus`, `total` and the bare letter `k` (from "10-K"). Each of those is a
    # real registrable label somewhere, so with the raised weight above,
    # `net.com` or `total.com` would have claimed to be the goal's own site and
    # beaten the actual authority -- turning one ranking bug into a worse one.
    #
    # `GROUNDING_STOPWORDS` is the richer list this repo already keeps for the
    # same job, reused rather than adding a third one, together with the >=3
    # length floor its own callers use.
    from ..text_scoring import GROUNDING_STOPWORDS

    # `_goal_names`, NOT `_goal_subjects`: the latter answers "does this goal
    # need more than one search?" and so returns [] when a goal names exactly
    # one thing -- which made this boost inert on the common case. "what
    # warranty does Bosch offer on this dishwasher" yielded no names at all, so
    # `bosch-home.com` and `appliance-reviews.com/bosch-warranty` scored
    # identically and the tie went to a hash.
    from .search_backends import _goal_names

    # AND ONLY A NAME CAN. `GROUNDING_STOPWORDS` catches `are` and the >=3 floor
    # catches `k`, but `net`, `total`, `plus` and `say` are ordinary words no
    # stopword list will ever hold -- they are only filler HERE, in a goal that
    # happens to use them. Capitalisation is the signal that separates them:
    # "SEC", "EDGAR" and "Apple" name things, "total net sales" describes one.
    # `_goal_subjects` already draws exactly that line for per-subject search,
    # so it draws it here too rather than a second rule being invented.
    #
    # A fully lowercase goal yields no subjects and therefore no authority
    # boost. That is deliberate: it reverts to the ranking this function existed
    # to nudge, which is narrower but never wrong -- and at 400_000 the boost is
    # far too strong to hand out on a guess.
    names = {s.lower() for s in _goal_names(goal_parse)}
    if not names:
        return False
    return any(
        entity in labels or entity.replace(".", "") in labels
        for entity in goal_parse.entities
        # >=2, not >=3: `go` is a real two-letter name and go.dev is really
        # Go's site. Single characters are excluded by the name filter below,
        # which refuses them outright.
        if len(entity) >= 2
        and entity not in GROUNDING_STOPWORDS
        and entity in names
    )


def _candidate_score(candidate: DestinationCandidate, goal_parse: GoalParse) -> float:
    fit = _fit_score(candidate, goal_parse)
    kind_fit = _data_kind_fit(candidate, goal_parse)
    trust_score = _TRUST_SCORE.get(candidate.trust, 0.0)
    auth_score = 1.0 if candidate.auth_available else 0.0
    safety = _SIDE_EFFECT_SAFETY.get(candidate.side_effect, 0.5)
    confidence = max(0.0, min(1.0, float(candidate.capability_confidence)))
    verifier_score = 1.0 if candidate.verifier_available else 0.0
    latency_penalty = min(1.0, (candidate.latency_estimate_ms or 0.0) / 10_000.0)
    cost_units = 0.0
    if candidate.cost_estimate is not None:
        cost_units = (
            candidate.cost_estimate.requests * 0.1
            + candidate.cost_estimate.bytes / 1_000_000.0
            + candidate.cost_estimate.latency_ms / 1_000.0
        )
    cost_penalty = min(1.0, cost_units)

    return (
        1_000_000.0 * fit
        + _DATA_KIND_WEIGHT * kind_fit
        + _PRIMARY_SOURCE_WEIGHT * _primary_source_fit(candidate, goal_parse)
        + 100_000.0 * trust_score
        + _OWN_SITE_WEIGHT * (1.0 if _is_entitys_own_site(candidate, goal_parse) else 0.0)
        + 10_000.0 * auth_score
        + 1_000.0 * safety
        + 100.0 * confidence
        + 10.0 * verifier_score
        - 1.0 * latency_penalty
        - 1.0 * cost_penalty
    )


def _rank(
    candidates: tuple[DestinationCandidate, ...], goal_parse: GoalParse
) -> tuple[DestinationCandidate, ...]:
    scored = [(-_candidate_score(candidate, goal_parse), candidate.candidate_id, candidate) for candidate in candidates]
    scored.sort(key=lambda item: (item[0], item[1]))
    return tuple(candidate for _, _, candidate in scored)


# ---------------------------------------------------------------------------
# Content grounding (council Ruling 8, C-DETERMINISM)
#
# Ranking above reads a candidate's TITLE and URL and nothing else. That is
# metadata an index writes, and the index rewrites it: MEASURED, five
# consecutive live resolutions of one fixed goal returned TWO different
# destinations minutes apart with no change to this repo, because DuckDuckGo's
# result set moved under us. A commercial blog beat python.org by 46_667 on
# title words alone.
#
# So after ranking, ask the pages themselves. Fetch the top few through the
# ladder's cache/static rungs ONLY -- never a browser -- and re-score what comes
# back against the goal's own entities and value kind. What a page SAYS is
# stable minute to minute; what an index says about it is not.
#
# Two rules keep this honest, and both are load-bearing:
#   * a fetch that FAILS contributes ZERO, never negative. A 403 on the true
#     authority must not demote it -- in this system a wall is a defect, and it
#     must never quietly become a demotion; and
#   * when nothing grounds, `source_agreement` says so, so a caller is never
#     handed a confident answer sourced from a parasite.
# ---------------------------------------------------------------------------

#: Pages grounded per resolution. The ruling's bound: at most three static GETs,
#: frequently cache-served, issued concurrently.
_GROUNDING_TOP_K = 3

#: Per-candidate wall bound for grounding; the K fetches run concurrently, so
#: it is also the whole-resolution bound. Measured: one `fetch_document` against
#: python.org/endoflife.date costs 1.8-3.7s, so this is ~3x headroom. On expiry
#: THAT fetch contributes ZERO and ranking is unchanged -- a slow third party
#: can cost the resolution time, never its answer, and never another site's.
_GROUNDING_DEADLINE_SECONDS = 12.0

#: How much of a fetched body is read. A destination that has not mentioned the
#: goal's subject in 40k characters is not about it.
_GROUNDING_BODY_CHARS = 40_000

#: Weight of "this page actually says the thing", sized against the MEASURED
#: gap it exists to close, in the same style as its two neighbours:
#:
#:     776_035  liquidweb.com blog        fit .500  (title words)
#:     562_707  python.org/downloads/     fit .167  <- HOLDS the answer
#:
#: 213_334 apart. At 300_000 -- three tenths of the fit tier, between
#: `_DATA_KIND_WEIGHT`'s quarter and nothing above it -- grounding can only
#: reorder candidates whose fit ratios differ by less than 0.3, which is
#: precisely the "shares the goal's words, holds none of its content" band. A
#: candidate that genuinely fits the goal far better still wins on fit alone,
#: and a test pins that.
_GROUNDED_WEIGHT = 300_000.0

#: Values of the sought kind reported per source. A page carries dozens; this is
#: a REPORTED field for a human reading a route plan, not an extraction.
_GROUNDING_MAX_VALUES = 5


@dataclass(frozen=True)
class CandidateGrounding:
    """What one candidate's own body says about the goal.

    ``score`` is 0.0 for every candidate that was not fetched, whatever the
    reason -- unreachable, out of the top-K, or deliberately skipped. Nothing in
    here is ever negative.
    """

    candidate_id: str
    url: str
    fetched: bool
    entity_coverage: float
    carries_value_kind: bool
    values: tuple[str, ...]
    score: float
    reason: str  # "grounded" | "unreachable" | "not_attempted"

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "url": self.url,
            "fetched": self.fetched,
            "entity_coverage": round(self.entity_coverage, 4),
            "carries_value_kind": self.carries_value_kind,
            "values": list(self.values),
            "grounded_score": round(self.score, 4),
            "reason": self.reason,
        }


def _grounding_terms(goal_parse: GoalParse) -> tuple[str, ...]:
    """The goal words a body is checked for -- its SUBJECT, not its phrasing.

    MEASURED, and this is the whole reason it is not just `goal_parse.entities`:
    for "What is the latest stable version of Python? Get it from Python's own
    website" the entities are `latest, own, python, stable, version, website`,
    of which four describe the REQUEST rather than the subject. Scored on all
    six, `python.org/downloads/` covered 0.50 and an English Wikipedia article
    about COFFEE covered 0.17 -- a third of the authority's score, for a page
    with nothing whatever to do with the goal. Grounding that cannot tell those
    apart is not grounding.

    The goal's NAMES are what it is about. `_goal_names` is the repo's single
    answer to "what does this goal name" (`_is_entitys_own_site` already trusts
    it for exactly this judgement), and intersecting it with the parsed entities
    drops the grammar capitals it deliberately keeps -- "Get" opens a sentence
    here and is not a subject. Python survives; latest/own/stable/version/
    website/get do not.

    A fully lowercase goal names nothing, so it falls back to the entities with
    `GROUNDING_STOPWORDS` and the >=3 floor -- this repo's existing answer to
    "which goal words carry meaning", reused rather than a fourth list being
    invented. Trailing punctuation is stripped because `parse_goal` keeps it
    (`website.`), and a word-boundary search for `website.` finds nothing.
    """

    from ..text_scoring import GROUNDING_STOPWORDS
    from .search_backends import _goal_names

    entities = {
        cleaned
        for entity in goal_parse.entities
        for cleaned in (str(entity).strip(".,;:!?'\"").lower(),)
        if len(cleaned) >= 3 and cleaned not in GROUNDING_STOPWORDS
    }
    names = {str(name).lower() for name in _goal_names(goal_parse)}
    subjects = {entity for entity in entities if entity in names}
    return tuple(sorted(subjects or entities))


def _body_evidence(
    body: str, goal_parse: GoalParse
) -> tuple[float, bool, tuple[str, ...], float]:
    """(entity coverage, carries the sought value kind, the values it states, score).

    Word-boundary matching, never substring: the three keyword-table defects
    this repo has already paid for (`compare` inside `comparison`, `order`
    inside `author order`, `version` inside `conversion`) were all substring
    matches, and a page body is a far larger surface to be wrong on.
    """

    from ..text_scoring import VALUE_PATTERNS, goal_value_types, split_lines

    text = str(body or "")[:_GROUNDING_BODY_CHARS]
    lowered = text.lower()

    terms = _grounding_terms(goal_parse)
    term_res = [re.compile(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])") for term in terms]
    if term_res:
        coverage = sum(1 for pattern in term_res if pattern.search(lowered)) / len(term_res)
    else:
        # A goal that names nothing cannot be grounded on entities; the value
        # kind alone then decides, and a goal with neither grounds at 0.0 --
        # which leaves ranking exactly as it was.
        coverage = 0.0

    kinds = goal_value_types(goal_parse.intent)
    values: list[str] = []
    if kinds:
        # ON A LINE THAT MENTIONS THE SUBJECT -- not "somewhere in the document".
        # MEASURED: a Wikipedia article about coffee contains "495.50", which
        # `VALUE_PATTERNS["version"]` matches, so a page with nothing to do with
        # Python reported `carries_value_kind=True` and collected HALF the
        # grounding score. That is the kind-presence-is-not-relevance defect this
        # repo has already paid for once, in `_run_came_back_empty`; a whole page
        # body is a far larger surface to be wrong on than one answer string.
        #
        # When the goal names no subject there is nothing to co-locate against
        # and the document is scanned as a whole -- the pre-existing behaviour,
        # which is why the narrowing can only ever remove a false positive.
        for line in split_lines(text):
            if term_res and not any(pattern.search(line.lower()) for pattern in term_res):
                continue
            for kind in kinds:
                match = VALUE_PATTERNS[kind].search(line)
                if match is None:
                    continue
                found = match.group(0).strip()
                if found and found not in values:
                    values.append(found)
            if len(values) >= _GROUNDING_MAX_VALUES:
                break

    carries = bool(values)
    # A goal that names a value KIND is only grounded by a page that carries one:
    # half the score is "this page is about the subject", half is "and it states
    # a value of the kind asked for". A goal implying no kind is scored on
    # coverage alone -- there is no value for the page to be missing.
    score = (0.5 * coverage + (0.5 if carries else 0.0)) if kinds else coverage
    return coverage, carries, tuple(values[:_GROUNDING_MAX_VALUES]), max(0.0, min(1.0, score))


async def _fetch_for_grounding(url: str, *, sdk: Any) -> Optional[str]:
    """One candidate's body, browserlessly, or None.

    `FetchLadder.fetch_document` is the repo's existing "cache/static rungs
    only, never the browser" reader -- the named owner, not a second fetch path.
    Never raises: any transport/robots/parse failure is a body that did not
    arrive, which contributes zero.
    """

    from ..data.fetch_ladder import FetchLadder

    try:
        result = await FetchLadder().fetch_document(url, sdk=sdk)
    except Exception as exc:  # noqa: BLE001 - a failed ground is a zero, never a raise
        logger.debug("grounding: fetch_document failed for %s: %s", url, exc)
        return None
    if result is None:
        return None
    for attribute in ("content", "markdown", "text"):
        value = getattr(result, attribute, None)
        if isinstance(value, str) and value.strip():
            return value
    data = getattr(result, "data", None)
    return str(data) if data else None


async def ground_candidates(
    ranked: tuple[DestinationCandidate, ...],
    goal_parse: GoalParse,
    *,
    sdk: Any = None,
    fetcher: Any = None,
    top_k: int = _GROUNDING_TOP_K,
) -> tuple[CandidateGrounding, ...]:
    """Ground the top *top_k* of *ranked* against their own bodies.

    Returns one row per grounded-or-attempted candidate, best-ranked first.
    Never raises.

    THE BOUND, stated exactly rather than optimistically. At most *top_k*
    fetches, issued concurrently, each I/O-bounded to
    `_GROUNDING_DEADLINE_SECONDS`. That timeout bounds the AWAIT, not the
    ladder's own HTML->markdown conversion, which is CPU-bound and cannot be
    preempted by `asyncio.wait_for`: measured, two large Wikipedia articles took
    15.9s wall for a 12s timeout. What bounds that half is the ladder's
    `_MAX_DOCUMENT_BYTES` cap on the body it will convert -- a size bound, not a
    time bound, and the honest way to describe it.
    """

    head = tuple(ranked[: max(0, int(top_k))])
    if len(head) < 2:
        # Nothing to reorder, so nothing to spend. A single candidate is the
        # destination whatever its body says.
        return tuple(_not_attempted(candidate) for candidate in head)

    # THE RULING'S OTHER BOUND: free determinism where determinism is already
    # available. When ranking has already put the named entity's own site first,
    # there is no shifting result set left to consult and no fetch to pay for.
    if _is_entitys_own_site(head[0], goal_parse):
        return tuple(_not_attempted(candidate) for candidate in head)

    # AND SPEND NOTHING WHERE THE OUTCOME CANNOT CHANGE. Grounding is worth at
    # most `_GROUNDED_WEIGHT`, so a candidate further than that behind the leader
    # cannot overtake it however perfect its body -- fetching it would buy a
    # reported field at the price of a live request. MEASURED: one grounding
    # pass over two large Wikipedia articles cost 15.9s (the markdown conversion
    # dominates), which is real money to spend on an outcome that is already
    # decided.
    leader = _candidate_score(head[0], goal_parse)
    attempted = tuple(
        candidate
        for candidate in head
        if leader - _candidate_score(candidate, goal_parse) <= _GROUNDED_WEIGHT
        # An `mcp://app` destination has no body to fetch -- `_search_mcp_apps`
        # mints exactly that shape. Attempting it would spend a rung on a URL
        # scheme the ladder correctly refuses, to learn nothing.
        and str(candidate.url).lower().startswith(("http://", "https://"))
    )
    if len(attempted) < 2:
        return tuple(_not_attempted(candidate) for candidate in head)

    fetch = fetcher if fetcher is not None else (lambda url: _fetch_for_grounding(url, sdk=sdk))

    async def _one(candidate: DestinationCandidate) -> Optional[str]:
        # PER CANDIDATE, not per batch. A shared deadline means the slowest
        # third party decides what everyone else contributes: MEASURED, one
        # host that took 14.8s (robots.txt, then a refusal) blew a 12s batch
        # deadline and zeroed the evidence from a host that had answered in
        # 3.7s. A slow site may cost this resolution time; it may not erase
        # another site's body.
        try:
            return await asyncio.wait_for(
                fetch(candidate.url), timeout=_GROUNDING_DEADLINE_SECONDS
            )
        except Exception as exc:  # noqa: BLE001 - incl. TimeoutError: a failed ground is a zero
            logger.info(
                "grounding: no body for %s (%s); it contributes zero",
                candidate.url,
                exc.__class__.__name__,
            )
            return None

    bodies = await asyncio.gather(
        *(_one(candidate) for candidate in attempted), return_exceptions=False
    )

    rows: list[CandidateGrounding] = []
    for candidate, body in zip(attempted, bodies):
        if not body:
            rows.append(_unreachable(candidate))
            continue
        coverage, carries, values, score = _body_evidence(body, goal_parse)
        rows.append(
            CandidateGrounding(
                candidate_id=candidate.candidate_id,
                url=candidate.url,
                fetched=True,
                entity_coverage=coverage,
                carries_value_kind=carries,
                values=values,
                score=score,
                reason="grounded",
            )
        )
    return tuple(rows)


def _not_attempted(candidate: DestinationCandidate) -> CandidateGrounding:
    return CandidateGrounding(
        candidate_id=candidate.candidate_id,
        url=candidate.url,
        fetched=False,
        entity_coverage=0.0,
        carries_value_kind=False,
        values=(),
        score=0.0,
        reason="not_attempted",
    )


def _unreachable(candidate: DestinationCandidate) -> CandidateGrounding:
    return CandidateGrounding(
        candidate_id=candidate.candidate_id,
        url=candidate.url,
        fetched=False,
        entity_coverage=0.0,
        carries_value_kind=False,
        values=(),
        score=0.0,
        reason="unreachable",
    )


def _grounded_rank(
    ranked: tuple[DestinationCandidate, ...],
    grounding: Sequence[CandidateGrounding],
    goal_parse: GoalParse,
) -> tuple[DestinationCandidate, ...]:
    """*ranked*, re-sorted with each candidate's grounded evidence added.

    Scores only ever RISE, so a candidate whose fetch failed keeps exactly the
    position its title/url earned. The candidate_id tie-break is `_rank`'s own,
    so an exact tie is broken the same way it always was.
    """

    bonus = {row.candidate_id: row.score for row in grounding if row.score > 0.0}
    if not bonus:
        return ranked
    scored = [
        (
            -(_candidate_score(candidate, goal_parse)
              + _GROUNDED_WEIGHT * bonus.get(candidate.candidate_id, 0.0)),
            candidate.candidate_id,
            candidate,
        )
        for candidate in ranked
    ]
    scored.sort(key=lambda item: (item[0], item[1]))
    return tuple(candidate for _, _, candidate in scored)


def source_agreement(grounding: Sequence[CandidateGrounding]) -> Dict[str, Any]:
    """Do the grounded sources STATE THE SAME THING -- reported, never enforced.

    This is half one of the ruling: the field is recorded on the resolution and
    surfaced in the route plan so a run's sources are inspectable. It gates no
    verdict; `gates_verdict` is False and is asserted to be, so the day half two
    lands it is a visible, attributable change rather than a silent one.
    """

    grounded = [row for row in grounding if row.reason == "grounded"]
    sources = [
        {"url": row.url, "values": list(row.values), "entity_coverage": round(row.entity_coverage, 4)}
        for row in grounded
    ]
    if not grounded:
        # "we never looked" and "we looked and nobody stood up" are opposite
        # facts and must not share a word. The first is the bound doing its job
        # (the entity's own site already ranked first, or there was only one
        # candidate); the second is the ruling's low-confidence signal.
        status = (
            "not_attempted"
            if grounding and all(row.reason == "not_attempted" for row in grounding)
            else "no_source_grounded"
        )
        shared: list[str] = []
    elif len(grounded) == 1:
        status = "single_source"
        shared = []
    else:
        value_sets = [set(row.values) for row in grounded if row.values]
        if len(value_sets) < 2:
            status = "no_values_stated"
            shared = []
        else:
            common = set.intersection(*value_sets)
            shared = sorted(common)
            status = "agree" if common else "disagree"
    return {
        "status": status,
        "shared_values": shared,
        "sources": sources,
        # HALF ONE, stated in the payload rather than only in a docstring.
        "gates_verdict": False,
    }


def _candidate_subject(
    candidate: DestinationCandidate, subjects: Sequence[str]
) -> str | None:
    """Which of *subjects* this candidate is ABOUT, or None.

    Matched on word boundaries against the url and title, never as a substring:
    a two-letter subject like `go` would otherwise claim `google`, `django` and
    `logo`. That is the same class as the three keyword-table bugs fixed
    earlier -- `compare` not matching `comparison`, `order` inside `author
    order`, `version` inside `conversion` -- and a two-character name makes it
    far likelier, not less.

    Common spellings of a subject count as the subject (`golang` is Go,
    `nodejs` is Node.js), because a url writes a name the way a host allows,
    not the way a goal does.
    """
    haystack = f"{candidate.url} {candidate.title or ''}".lower()
    for subject in subjects:
        name = str(subject or "").lower()
        if not name:
            continue
        forms = {name, name.replace(".", ""), name.split(".")[0]}
        if len(name) <= 3:
            # `golang` for Go, `rlang` for R: how a short language name is
            # spelled where a bare one would be ambiguous.
            forms |= {f"{name}lang"}
        for form in sorted(forms, key=len, reverse=True):
            # A SINGLE letter is genuinely undecidable -- `r` matches
            # `/r/programming` and `?r=1` on any site -- so an attribution is
            # not attempted for it and the origin rule applies. Two characters
            # bounded by non-alphanumerics is not: `go` inside `google`,
            # `django` and `logo` is blocked by the boundary, and `go.dev`,
            # `/go/` and `Go release history` all match.
            if len(form) < 2:
                continue
            if re.search(rf"(?<![a-z0-9]){re.escape(form)}(?![a-z0-9])", haystack):
                return name
    return None


def _select_multi(
    ranked: tuple[DestinationCandidate, ...],
    *,
    cap: int = 3,
    subjects: Sequence[str] = (),
) -> tuple[DestinationCandidate, ...]:
    """The destinations worth carrying, best first.

    Deduped by ORIGIN by default -- a second host of one site is a genuine
    fallback but not a second SOURCE. When the goal names several subjects,
    the subject is the unit of distinctness instead, because origin is wrong in
    BOTH directions there (measured on the three-project version goal):
    `devguide.python.org` and `www.python.org` are two origins covering one
    subject and took two of three slots, while `versionlog.com/python` and
    `/golang` are one origin covering two subjects and shared a single slot.
    Either way the minority subject lost its slot and could never be answered.

    Rank order is untouched -- it still decides WHICH page fills a subject's
    slot, so a project's own site keeps beating an aggregator. The subject
    decides only how many slots a subject may hold.
    """
    selected: list[DestinationCandidate] = []
    seen_origins: set[str] = set()
    seen_subjects: set[str] = set()
    for candidate in ranked:
        subject = _candidate_subject(candidate, subjects) if subjects else None
        if subject is not None:
            if subject in seen_subjects:
                continue
            seen_subjects.add(subject)
        elif candidate.origin in seen_origins:
            continue
        selected.append(candidate)
        seen_origins.add(candidate.origin)
        if len(selected) >= cap:
            break
    return tuple(selected)


#: A top-two score gap smaller than this fraction of the top score counts as
#: a "tie" for clarification purposes (plan.md L1213-1214: "materially
#: different user intent"). Only consulted for consequential side effects.
_TIE_BAND_RATIO = 0.15


def _is_ambiguous_consequential(
    goal_parse: GoalParse, ranked: tuple[DestinationCandidate, ...]
) -> bool:
    if goal_parse.side_effect_hint not in _CONSEQUENTIAL_EFFECTS:
        return False
    # A goal that asked to compare ACROSS destinations cannot be resolved by making
    # the user pick one -- the question contradicts the request. Live: "find the
    # cheapest Air India flight ... check more than one booking platform, compare
    # the fares ... Do NOT book anything" was classified FINANCIAL on the word
    # "booking", tripped this gate, and returned needs_clarification in 4.4s with
    # zero steps -- despite discovery having found five perfectly good platforms.
    # _select_multi already exists to carry several destinations; this gate must
    # not pre-empt it.
    if goal_parse.wants_multi_destination:
        return False
    if len(ranked) < 2:
        return False
    top, second = ranked[0], ranked[1]
    if top.origin == second.origin:
        return False
    score_top = _candidate_score(top, goal_parse)
    score_second = _candidate_score(second, goal_parse)
    denom = max(abs(score_top), 1e-9)
    gap_ratio = abs(score_top - score_second) / denom
    return gap_ratio < _TIE_BAND_RATIO


def _build_clarification(
    goal_parse: GoalParse, ranked: tuple[DestinationCandidate, ...], *, max_candidates: int = 3
) -> Dict[str, Any]:
    top_candidates = ranked[:max_candidates]
    return {
        "question": (
            "This goal could apply to more than one destination with "
            "different consequences -- which one did you mean: "
            + "; ".join(f"{c.title} ({c.origin})" for c in top_candidates)
            + "?"
        ),
        "candidates": [
            {
                "url": c.url,
                "origin": c.origin,
                "title": c.title,
                "source": c.source,
                "trust": c.trust.value,
            }
            for c in top_candidates
        ],
    }


# ---------------------------------------------------------------------------
# ResolverOutcome
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResolverOutcome:
    selected: Optional[Union[DestinationCandidate, tuple[DestinationCandidate, ...]]] = None
    clarification: Optional[Dict[str, Any]] = None
    no_candidates: bool = False
    #: What the top candidates' own bodies said (council Ruling 8, half one).
    #: REPORTED, never a gate: the orchestrator surfaces both of these in the
    #: route plan and nothing reads them to decide a verdict.
    grounding: tuple[CandidateGrounding, ...] = ()
    source_agreement: Optional[Dict[str, Any]] = None


# ---------------------------------------------------------------------------
# TargetResolver
# ---------------------------------------------------------------------------


class TargetResolver:
    """Resolves a goal-only run to zero/one/a-few candidate destinations.

    Every helper method takes already-constructed sdk-owned objects (the
    ``sdk`` facade itself, or its ``.kernel``/``.archive``/``.mcp_app_bridge``)
    as parameters -- this class owns no session/memory/vault state; it only
    ranks/normalizes read-only views the existing owners expose.
    """

    async def resolve(
        self,
        goal: str,
        *,
        sdk: Any,
        request: Any = None,
        tenant: str = "default",
    ) -> ResolverOutcome:
        goal_parse = parse_goal(goal)

        explicit_target = None
        if request is not None and getattr(request, "target", None):
            explicit_target = str(request.target)
        elif goal_parse.explicit_target:
            explicit_target = goal_parse.explicit_target

        explicit = (
            self._explicit_candidate(explicit_target, goal_parse) if explicit_target else None
        )
        # A named site is a PREFERENCE, not the whole runway. `explicit_target`
        # is set by MERE MENTION -- one `_SERVICE_ALIASES` word or one
        # `_DOMAIN_RE` hit -- so "compare the price on amazon and at least two
        # other Indian shopping sites" collapsed to amazon.com alone, the
        # orchestrator's `alternate_urls` stayed empty, and the run died at step
        # 0 on the WAF with nothing to fall back to. This returns BEFORE the
        # discovery ladder, so on this path nothing was ever discovered or
        # ranked. Same defect the tail of this function already fixed, surviving
        # one branch above it -- and `wants_multi_destination` was computed and
        # never consulted here.
        if explicit is not None and not goal_parse.wants_multi_destination:
            return ResolverOutcome(selected=explicit)

        candidates: tuple[DestinationCandidate, ...] = await self._search_mounted_sessions(sdk, goal_parse)
        if not candidates:
            candidates = await self._search_h8_memory(sdk, goal_parse, tenant)
        if not candidates:
            candidates = await self._search_mcp_apps(sdk, goal_parse)
        if not candidates:
            from . import search_backends

            candidates = await search_backends.discover(goal_parse, sdk=sdk)

        if not candidates:
            # Nothing found to go alongside it, so this resolves to exactly what
            # it always did -- a bare candidate, same established meaning.
            if explicit is not None:
                return ResolverOutcome(selected=explicit)
            return ResolverOutcome(no_candidates=True)

        ranked = _rank(candidates, goal_parse)

        # ASK THE PAGES, not the index (council Ruling 8). `_rank` above scored
        # title and url only, which is metadata the upstream index rewrites
        # between one minute and the next -- measured, two different
        # destinations for one fixed goal in five consecutive runs. Grounding
        # re-scores the top few against their own bodies; a body that does not
        # arrive contributes zero, so this can promote a destination and can
        # never demote one.
        grounding = await ground_candidates(ranked, goal_parse, sdk=sdk)
        ranked = _grounded_rank(ranked, grounding, goal_parse)
        agreement = source_agreement(grounding)

        if _is_ambiguous_consequential(goal_parse, ranked):
            return ResolverOutcome(
                clarification=_build_clarification(goal_parse, ranked),
                grounding=grounding,
                source_agreement=agreement,
            )

        # Always carry the alternates that ranking already produced. They cost
        # nothing to hold and they are the run's only runway when the primary
        # dies at the door: live, a 429 on destination #1 ended a three-platform
        # fare goal at steps=0 because this returned `ranked[0]` and discarded
        # four perfectly good platforms. Gating that on wants_multi_destination
        # made recovery hinge on phrasing -- the goal said "fare-comparison" and
        # "compare" is not a substring of "comparison".
        #
        # _select_multi walks `ranked` in order and always keeps ranked[0] first,
        # so the destination that gets MOUNTED is unchanged for every goal.
        # wants_multi_destination still decides what it actually means: whether
        # to ask the user which ONE they meant (_is_ambiguous_consequential).
        #
        # The tuple form keeps its established meaning -- "there are alternates".
        # With nothing to fall back to, a bare candidate says so plainly.
        #
        # A named site stays PREFERRED by being PREPENDED rather than scored:
        # _select_multi walks in order and keeps the first, so the mention is
        # still the destination that gets MOUNTED and cannot be demoted by a
        # better-ranked discovery. _select_multi dedups by origin, so a
        # discovered candidate for the same site cannot take a second slot.
        if explicit is not None:
            ranked = (explicit,) + ranked
        # `search_backends` owns the one definition of "what subjects does this
        # goal name" -- it already needs it to issue a query per subject, and a
        # second definition here would be the same answer maintained twice.
        from .search_backends import _goal_subjects

        selected = _select_multi(ranked, subjects=_goal_subjects(goal_parse))
        return ResolverOutcome(
            selected=selected if len(selected) > 1 else selected[0],
            grounding=grounding,
            source_agreement=agreement,
        )

    # -- explicit target ---------------------------------------------------

    def _explicit_candidate(self, target: str, goal_parse: GoalParse) -> DestinationCandidate:
        url = target if "://" in target else f"https://{target}"
        now = time.time()
        return DestinationCandidate(
            schema_version=SCHEMA_VERSION,
            candidate_id=_candidate_id("explicit_target", url),
            url=url,
            origin=_origin_only(url),
            title=url,
            snippet="explicit target supplied by the caller or named in the goal text",
            source="explicit_target",
            trust=TrustLevel.TRUSTED,
            side_effect=goal_parse.side_effect_hint,
            auth_available=False,
            capability_confidence=1.0,
            verifier_available=False,
            latency_estimate_ms=None,
            cost_estimate=None,
            retrieved_at=now,
            provenance_digest=_provenance_digest("explicit_target", url, now),
            intent_tags=goal_parse.entities,
        )

    # -- step 3: active mounted sessions ------------------------------------

    async def _search_mounted_sessions(
        self, sdk: Any, goal_parse: GoalParse
    ) -> tuple[DestinationCandidate, ...]:
        kernel = getattr(sdk, "kernel", None)
        sessions = getattr(kernel, "sessions", None)
        if not isinstance(sessions, dict) or not sessions:
            return ()

        now = time.time()
        candidates: list[DestinationCandidate] = []
        for session_id, session in sessions.items():
            if not isinstance(session, dict):
                continue
            target = session.get("target") or session.get("url")
            if not isinstance(target, str) or not target:
                continue
            session_goal = str(session.get("goal") or "")
            haystack = f"{session_goal} {target}".lower()
            haystack_tokens = set(_TOKEN_RE.findall(haystack))
            if goal_parse.entities and not (haystack_tokens & set(goal_parse.entities)):
                continue
            url = target if "://" in target else f"https://{target}"
            candidates.append(
                DestinationCandidate(
                    schema_version=SCHEMA_VERSION,
                    candidate_id=_candidate_id("mounted_session", f"{session_id}:{url}"),
                    url=url,
                    origin=_origin_only(url),
                    title=f"Active session: {target}",
                    snippet=session_goal or "an already-mounted session for this domain",
                    source="mounted_session",
                    trust=TrustLevel.TRUSTED,
                    side_effect=goal_parse.side_effect_hint,
                    auth_available=bool(session.get("authenticated")),
                    capability_confidence=0.9,
                    verifier_available=False,
                    latency_estimate_ms=50.0,
                    cost_estimate=None,
                    retrieved_at=now,
                    provenance_digest=_provenance_digest("mounted_session", f"{session_id}:{url}", now),
                    # What this destination is FOR -- never the goal it is about
                    # to be ranked against. `_fit_score` builds its haystack from
                    # `intent_tags`, so tagging a candidate with the goal's own
                    # entities made the overlap total and every such candidate
                    # scored a PERFECT 1.0 on any goal, at the tier that dominates
                    # ranking. A stale session and an ideal destination became
                    # indistinguishable.
                    intent_tags=parse_goal(session_goal).entities,
                )
            )
        return tuple(candidates)

    # -- step 4: fresh H8 capability memory ----------------------------------

    async def _search_h8_memory(
        self, sdk: Any, goal_parse: GoalParse, tenant: str
    ) -> tuple[DestinationCandidate, ...]:
        archive = getattr(sdk, "archive", None)
        list_fresh_domains = getattr(archive, "list_fresh_domains", None)
        if archive is None or not callable(list_fresh_domains):
            return ()
        try:
            domains = list_fresh_domains(tenant=tenant)
        except Exception:
            return ()
        if not domains:
            return ()

        now = time.time()
        query = goal_parse.intent or " ".join(goal_parse.entities)
        candidates: list[DestinationCandidate] = []
        for entry in domains:
            if not isinstance(entry, dict):
                continue
            domain = entry.get("domain")
            if not isinstance(domain, str) or not domain:
                continue
            policy = FreshnessPolicy(observed_at=_parse_updated_at(entry.get("updated_at")))
            if policy.is_expired(now=now):
                # Stale memory is rejected here -- the resolver falls through
                # to the next backend rather than trusting it silently.
                continue
            search_tools = getattr(archive, "search_tools", None)
            tools: list[Any] = []
            if callable(search_tools):
                try:
                    tools = search_tools(domain, query, tenant=tenant) or []
                except Exception:
                    tools = []
            if not tools and goal_parse.entities:
                # Entities were named but nothing in this domain's tool
                # catalog matches them -- not a relevant candidate.
                continue
            url = f"https://{domain}"
            candidates.append(
                DestinationCandidate(
                    schema_version=SCHEMA_VERSION,
                    candidate_id=_candidate_id("h8_memory", domain),
                    url=url,
                    origin=_origin_only(url),
                    title=f"Previously mapped: {domain}",
                    snippet=f"H8 memory has {len(tools)} known tool(s) for {domain}" if tools else "H8 memory has a fresh profile for this domain",
                    source="h8_memory",
                    trust=TrustLevel.OBSERVED,
                    side_effect=goal_parse.side_effect_hint,
                    auth_available=False,
                    capability_confidence=0.85 if tools else 0.6,
                    verifier_available=bool(entry.get("has_capabilities")),
                    latency_estimate_ms=200.0,
                    cost_estimate=None,
                    retrieved_at=now,
                    provenance_digest=_provenance_digest("h8_memory", domain, now),
                    # The tools H8 actually remembers for this domain -- the same
                    # evidence that admitted it above, not the goal echoed back
                    # (see the mounted-session builder). Bounded to the top few:
                    # search_tools returns every scoring tool, and an unbounded
                    # vocabulary would re-create the free perfect fit.
                    intent_tags=parse_goal(
                        " ".join(
                            f"{tool.get('name', '')} {tool.get('description', '')}"
                            for tool in tools[:10]
                            if isinstance(tool, dict)
                        )
                    ).entities,
                )
            )
        return tuple(candidates)

    # -- step 5: trusted upstream MCP apps -----------------------------------

    async def _search_mcp_apps(
        self, sdk: Any, goal_parse: GoalParse
    ) -> tuple[DestinationCandidate, ...]:
        bridge = getattr(sdk, "mcp_app_bridge", None)
        if bridge is None:
            return ()
        compile_available_capabilities = getattr(bridge, "compile_available_capabilities", None)
        if not callable(compile_available_capabilities):
            return ()
        try:
            capabilities = await compile_available_capabilities()
        except Exception:
            return ()
        if not capabilities:
            return ()

        from ..mcp_app_bridge import _filter_mcp_capabilities_by_goal

        matched = _filter_mcp_capabilities_by_goal(list(capabilities), goal_parse.intent)

        now = time.time()
        candidates: list[DestinationCandidate] = []
        seen_apps: set[str] = set()
        for capability in matched:
            if not isinstance(capability, dict):
                continue
            namespace = str(capability.get("namespace") or "")
            app_name = namespace.split(".", 1)[-1] if "." in namespace else namespace
            if not app_name or app_name in seen_apps:
                continue
            seen_apps.add(app_name)
            origin_url = _SERVICE_ALIASES.get(app_name.lower(), f"mcp://{app_name.lower()}")
            verifier = capability.get("verifier")
            candidates.append(
                DestinationCandidate(
                    schema_version=SCHEMA_VERSION,
                    candidate_id=_candidate_id("mcp_app", app_name),
                    url=origin_url,
                    origin=_origin_only(origin_url),
                    title=f"MCP app: {app_name}",
                    snippet=str(capability.get("description") or f"upstream MCP app {app_name}"),
                    source="mcp_app",
                    trust=TrustLevel.VERIFIED if verifier else TrustLevel.TRUSTED,
                    side_effect=_mcp_side_effect(capability.get("side_effect")),
                    auth_available=bool(capability.get("auth_required")),
                    capability_confidence=float(capability.get("confidence") or 0.9),
                    verifier_available=verifier is not None,
                    latency_estimate_ms=100.0,
                    cost_estimate=None,
                    retrieved_at=now,
                    provenance_digest=_provenance_digest("mcp_app", app_name, now),
                    # The capability that already describes this app on every
                    # other field of this candidate, not the goal echoed back
                    # (see the mounted-session builder).
                    intent_tags=parse_goal(
                        f"{app_name} {capability.get('name', '')} "
                        f"{capability.get('description', '')}"
                    ).entities,
                )
            )
        return tuple(candidates)


def _mcp_side_effect(value: Any) -> SideEffect:
    normalized = str(value or "").strip().lower()
    if normalized in ("read", "read_only", "readonly"):
        return SideEffect.READ_ONLY
    if normalized in ("mutation", "mutating", "write"):
        return SideEffect.MUTATING
    return SideEffect.UNKNOWN
