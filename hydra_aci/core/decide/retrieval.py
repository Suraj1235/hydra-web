"""Tier 2: the shortlist, element grounding and name mapping (§13.5, ``ports.Retriever``).

Why: a site may have hundreds of commands; the model sees at most 20 (60 when
none fits). Vectors are computed when a command is indexed, so only the query is
embedded at decision time (SPN-37). Ranking is dense (e5) with a small lexical
tie-break, or lexical alone without the model; producers of required ids are
pulled in, because a set missing one needed tool fails the task (arXiv
2610.41905: 2 of 39 with an incomplete set, 21 of 21 with a complete one).
Nothing the grant or the command's state forbids is offered.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from ..ports import Clock, CommandStore, ElementCandidate, MappingStore, Shortlisted
from ..schema import (AuthRequirement, Availability, Capability, Grant, IdentityMode, OfferLevel, ReadKind, SideEffect,
                      Use, Verdict, constants)
from .encoder import Encoder, default_encoder
from .graph import prerequisites, producers
from .intent import Intent, goal_intent
from .lexicon import concepts, english_terms, entity_type, field_name
from .text import content_terms, covered, fold, ngrams, similarity, terms

LEXICAL_WEIGHT = 0.1  # small: equal-weight fusion ranked worse than dense alone (report 04)
MENTION_BONUS = 0.03
TAG_BONUS = 0.08
INTENT_BONUS = 0.02
USE_BONUS = 0.02
UNVALIDATED_PENALTY = 0.02
PRODUCERS_PER_PARAM = 2
_DENSE_FLOOR, _DENSE_SPAN = 0.75, 0.2  # e5 cosines sit in about [0.75, 0.95]
_WRITES = frozenset(e for e in SideEffect if e.is_write)  # .is_write is too slow to call per command
_CONCEPT_SCORE = 0.92  # a curated label match: below the exact name, above similarity
_SUBSET_SCORE = 0.86  # "accept all cookies" names the "Accept all" button
_CONFLICT_CAP = 0.45  # "departure city" is not "To", whatever the vectors say
_ROLE_WORDS = {"button": "button", "link": "link", "field": "textbox", "box": "textbox", "textbox": "textbox",
               "checkbox": "checkbox", "tab": "tab", "menu": "menuitem", "dropdown": "combobox", "list": "combobox"}
_ANTONYMS: tuple[tuple[str, str], ...] = (
    ("accept", "reject"), ("accept", "decline"), ("allow", "deny"), ("allow", "block"), ("enable", "disable"),
    ("on", "off"), ("now", "later"), ("confirm", "cancel"), ("keep", "cancel"), ("subscribe", "unsubscribe"),
    ("follow", "unfollow"), ("add", "remove"), ("add", "delete"), ("show", "hide"), ("yes", "no"), ("buy", "sell"),
    ("save", "delete"), ("archive", "delete"), ("next", "previous"), ("open", "close"), ("lock", "unlock"),
    ("block", "unblock"), ("oui", "non"), ("ja", "nein"), ("akzeptieren", "ablehnen"), ("accepter", "refuser"),
    ("aceptar", "rechazar"), ("departure", "return"), ("departure", "arrival"), ("from", "to"),
    ("minimum", "maximum"), ("min", "max"), ("arrive", "depart"), ("check in", "check out"),
    ("आने", "जाने"), ("आगमन", "प्रस्थान"), ("到着", "出発"), ("到达", "出发"), ("入住", "离店"), ("도착", "출발"),
    ("帰り", "行き"), ("返程", "去程"),
)
# Common controls named differently by different sites.
_FILLER = frozenset({"a", "an", "the", "of", "my", "your", "please", "here"})
_SYNONYMS: tuple[frozenset[str], ...] = (
    frozenset({"load more", "show more", "see more", "show more results", "more results"}),
    frozenset({"return flight", "round trip", "return trip", "roundtrip"}),
    frozenset({"log in", "sign in", "login"}), frozenset({"log out", "sign out", "logout"}),
    frozenset({"next", "continue", "next step"}), frozenset({"search", "find"}),
)


def passage(capability: Capability) -> str:
    """The text a command is embedded as."""

    params = " ".join(p.name.replace("_", " ") for p in capability.params)
    words = capability.name.replace(".", " ").replace("_", " ").replace("-", " ")
    tags = " ".join(capability.intent_tags)
    return f"passage: {words}. {capability.description} {capability.op_key.verb.value} {capability.op_key.entity}. " \
           f"{params} {tags}".strip()


def _personal(capability: Capability) -> bool:
    return capability.identity is IdentityMode.PERSON_SESSION or capability.auth in (
        AuthRequirement.SESSION, AuthRequirement.OAUTH, AuthRequirement.PERSON)


def usable(capability: Capability, grant: Grant | None, now: datetime, *, found_in_this_run: bool = False) -> bool:
    """Whether a command may be offered to a plan under this grant."""

    if capability.availability is Availability.RETIRED or capability.validation.offer_level(now) is OfferLevel.RETIRED:
        return False
    write = capability.side_effect in _WRITES
    read = Use.READ_SAME_RUN if found_in_this_run else Use.READ
    if not capability.may_use(Use.PREPARE_WRITE if write else read, found_in_this_run=found_in_this_run):
        return False
    if grant is None:
        return True
    site = grant.site(capability.site)
    if site is None or (write and not grant.may_prepare_writes):
        return False
    if write and capability.auth is AuthRequirement.NONE:
        return True  # the write flag decides; every write is marked as the person's, but this one needs no sign-in
    return not (_personal(capability) and site.read is ReadKind.PUBLIC)  # public reads only, unless granted


@dataclass(frozen=True)
class _Doc:
    capability: Capability
    passage: str
    counts: Counter[str]
    length: int
    mentions: tuple[str, ...]  # words that name this command in a goal
    grams: frozenset[str]  # for the lexical fallback
    vector: Any = None


class HybridRetriever:
    def __init__(self, store: CommandStore | None = None, *, capabilities: Iterable[Capability] = (),
                 mappings: MappingStore | None = None, encoder: Encoder | None | Literal["default"] = "default",
                 clock: Clock | None = None) -> None:
        self.store = store
        self.mappings = mappings
        self.encoder: Encoder | None = default_encoder() if encoder == "default" else encoder
        self.clock = clock
        self._docs: dict[str, _Doc] = {}
        self._extra: dict[str, Capability] = {}
        self._elements: dict[str, Any] = {}
        self.index(capabilities)

    # --- commands -------------------------------------------------------------

    def index(self, capabilities: Iterable[Capability]) -> None:
        """Embed commands now (at creation), not at decision time."""

        fresh = []
        for capability in capabilities:
            self._extra[capability.id] = capability
            if not self._indexed(capability):
                fresh.append(capability)
        self._add_docs(fresh)

    def _indexed(self, capability: Capability) -> bool:
        doc = self._docs.get(capability.id)
        return doc is not None and (doc.capability is capability or doc.passage == passage(capability))

    def _add_docs(self, capabilities: Sequence[Capability]) -> None:
        if not capabilities:
            return
        passages = [passage(c) for c in capabilities]
        vectors = self.encoder.embed(passages) if self.encoder else None
        for i, capability in enumerate(capabilities):
            text = passages[i].removeprefix("passage: ")
            words = terms(text) + terms(" ".join(english_terms(text)))
            mentions = {fold(capability.op_key.entity), fold(capability.site.split(".")[0]), fold(capability.name)}
            self._docs[capability.id] = _Doc(capability, passages[i], Counter(words), len(words),
                                             tuple(m for m in mentions if len(m) > 2), ngrams(text),
                                             None if vectors is None else vectors[i])

    def _now(self) -> datetime:
        return self.clock.now() if self.clock else datetime.now(timezone.utc)

    async def pool(self, sites: Sequence[str]) -> list[Capability]:
        found: dict[str, Capability] = {}
        if self.store is not None:
            for site in sites or await self.store.sites():
                for capability in await self.store.capabilities_for_site(site):
                    found[capability.id] = capability
        for capability in self._extra.values():
            if not sites or capability.site in sites:
                found.setdefault(capability.id, capability)
        self._add_docs([c for c in found.values() if not self._indexed(c)])
        return list(found.values())

    def rank(self, goal: str, capabilities: Sequence[Capability], *, intent: Intent | None = None) \
            -> list[Shortlisted]:
        """Every command scored against the goal, best first."""

        if not capabilities:
            return []
        self._add_docs([c for c in capabilities if not self._indexed(c)])
        docs = [self._docs[c.id] for c in capabilities]
        intent = intent or goal_intent(goal)
        added = english_terms(goal)
        lexical = _bm25(terms(goal) + terms(" ".join(added)), docs)
        top = max(lexical, default=0.0) or 1.0
        dense = self._cosines(goal, docs)
        goal_words = fold(goal)
        named_entities = {entity_type(w) for w in goal_words.split()} - {None}
        said = " ".join(re.findall(r"\w+", goal_words))
        padded = f" {said} "
        wanted = content_terms(f"{goal} {' '.join(added)}")
        goal_grams = ngrams(goal)
        now = self._now()
        out = []
        for i, doc in enumerate(docs):
            capability = capabilities[i]
            if dense is None:
                coverage = len(wanted & doc.counts.keys()) / max(1, len(wanted))
                overlap = len(goal_grams & doc.grams) / max(1, len(goal_grams | doc.grams))
                score, reason = 0.6 * lexical[i] / top + 0.4 * (0.7 * coverage + 0.3 * overlap), "words"
            else:
                score, reason = dense[i] + LEXICAL_WEIGHT * lexical[i] / top, "meaning"
            if capability.op_key.entity in named_entities or any(
                    f" {m} " in padded or f" {m}s " in padded for m in doc.mentions):
                score, reason = score + MENTION_BONUS, f"{reason}, named"
            if any(tag and covered(tag, goal) for tag in capability.intent_tags):
                score, reason = score + TAG_BONUS, f"{reason}, intent tag"
            score += _intent_adjustment(intent, capability.side_effect)
            verified = sum(r.verdict is Verdict.PASSED for r in capability.validation.runs)
            score += USE_BONUS * min(1.0, math.log1p(verified) / 5)
            if capability.validation.offer_level(now) is not OfferLevel.VALIDATED:
                score -= UNVALIDATED_PENALTY
            out.append(Shortlisted(capability, round(score, 6), reason))
        return sorted(out, key=lambda s: (-s.score, s.capability.name, s.capability.id))

    def _cosines(self, goal: str, docs: Sequence[_Doc]) -> list[float] | None:
        if self.encoder is None or any(d.vector is None for d in docs):
            return None
        import numpy as np

        query = self.encoder.embed([f"query: {goal}"])[0]
        return [float(v) for v in np.stack([d.vector for d in docs]) @ query]

    async def shortlist(self, goal: str, *, sites: Sequence[str] = (), grant: Grant | None = None,
                        limit: int = constants.SHORTLIST_SIZE,
                        include: Sequence[Capability] = ()) -> list[Shortlisted]:
        """At most ``limit`` commands (60 once widened); ``include`` adds this run's candidates."""

        limit = max(0, min(limit, constants.SHORTLIST_WIDENED))
        now = self._now()
        pool = [c for c in await self.pool(sites) if usable(c, grant, now)]
        known = {c.id for c in pool}
        pool += [c for c in include if c.id not in known and usable(c, grant, now, found_in_this_run=True)]
        ranked = self.rank(goal, pool)
        chosen = ranked[:limit]
        position = {s.capability.id: i for i, s in enumerate(ranked)}
        ids = {s.capability.id for s in chosen}
        extra: list[Shortlisted] = []
        wanted = [item.capability for item in chosen[:8]]  # the likely commands: their inputs must be obtainable
        for _ in range(2):  # and the inputs of what yields them (cart -> product search)
            added: list[Capability] = []
            for capability in wanted:
                needed = [(f"needed before {capability.name}", c) for c in prerequisites(capability, pool)]
                for param in capability.params:
                    if param.required:
                        found = sorted(producers(param, capability, pool), key=lambda c: position[c.id])
                        needed += [(f"yields {param.name}", c) for c in found[:PRODUCERS_PER_PARAM]]
                for reason, other in needed:
                    if other.id not in ids and len(extra) < max(1, limit // 4):
                        ids.add(other.id)
                        extra.append(Shortlisted(other, ranked[position[other.id]].score, reason))
                    added.append(other)
            wanted = added
        if extra:
            chosen = chosen[: max(0, limit - len(extra))] + extra
        return chosen[:limit]

    # --- elements -------------------------------------------------------------

    def _element_vectors(self, texts: Sequence[str]) -> list[Any]:
        missing = [t for t in dict.fromkeys(texts) if t and t not in self._elements]
        if missing and self.encoder:
            if len(self._elements) > 5_000:
                self._elements.clear()
            for text, vector in zip(missing, self.encoder.embed([f"passage: {t}" for t in missing]), strict=True):
                self._elements[text] = vector
        return [self._elements.get(t) for t in texts]

    def index_elements(self, candidates: Sequence[ElementCandidate]) -> None:
        """Embed element names when a page is read, so a decision embeds only the query (SPN-37)."""

        self._element_vectors([_element_name(c) for c in candidates])

    async def ground(self, query: str, candidates: Sequence[ElementCandidate], *,
                     write: bool = False) -> list[tuple[ElementCandidate, float]]:
        """Candidates scored against words like "departure city", best first; callers apply
        the thresholds (:meth:`pick` does). Meaning is computed only when names and curated
        labels do not already single one out (tier 1 before tier 2)."""

        scored = _score_elements(query, candidates, None)
        top = sorted((score for _, score in scored), reverse=True)[:2] + [0.0, 0.0]
        clear = top[0] >= constants.BIND_SCORE_WRITE and top[0] - top[1] >= constants.BIND_MARGIN_WRITE
        if self.encoder is not None and candidates and not clear:
            vector = self.encoder.embed([f"query: {query}"])[0]
            dense = [0.0 if v is None else max(0.0, min(1.0, (float(v @ vector) - _DENSE_FLOOR) / _DENSE_SPAN))
                     for v in self._element_vectors([_element_name(c) for c in candidates])]
            scored = _score_elements(query, candidates, dense)
        return sorted(scored, key=lambda pair: -pair[1])

    async def pick(self, query: str, candidates: Sequence[ElementCandidate], *,
                   write: bool = False) -> ElementCandidate | None:
        """One element or abstain (BUILD decision 3: .62/.08 reads, .75/.12 writes, a row-key
        gate, and a write also needs the element's own name in the words)."""

        return self.bind(query, candidates, await self.ground(query, candidates, write=write), write=write)

    def bind(self, query: str, candidates: Sequence[ElementCandidate],
             ranked: Sequence[tuple[ElementCandidate, float]], *, write: bool) -> ElementCandidate | None:
        """Apply the thresholds and gates to a ranking."""

        if not ranked:
            return None
        best, score = ranked[0]
        margin = score - (ranked[1][1] if len(ranked) > 1 else 0.0)
        floor, gap = (constants.BIND_SCORE_WRITE, constants.BIND_MARGIN_WRITE) if write else \
            (constants.BIND_SCORE_READ, constants.BIND_MARGIN_READ)
        if score < floor or margin < gap:
            return None
        row = best.descriptor.row_key
        if row and any(c.descriptor.row_key != row and c.descriptor.name == best.descriptor.name for c in candidates) \
                and not covered(row, query):
            return None  # repeated items need their row named
        name = best.descriptor.name or ""
        if write:
            around = " ".join(filter(None, (name, best.descriptor.region, row, *best.descriptor.near)))
            said = content_terms(query) - set(_ROLE_WORDS)
            if not name or not covered(name, query) or not said <= content_terms(around):
                return None  # a write's words must all be on the element or around it
        return best

    # --- names ------------------------------------------------------------------

    async def map_name(self, label: str, *, site: str, kind: Literal["field", "entity"] = "field") -> str | None:
        """The pinned mapping, else the curated vocabulary; never a guess by similarity."""

        if self.mappings is not None:
            pinned = await self.mappings.pinned_name(site, label)
            if pinned:
                return pinned
        return entity_type(label) if kind == "entity" else field_name(label)


def _element_name(candidate: ElementCandidate) -> str:
    return candidate.descriptor.name or candidate.text or candidate.value or ""


def _score_elements(query: str, candidates: Sequence[ElementCandidate], dense: Sequence[float] | None) \
        -> list[tuple[ElementCandidate, float]]:
    wanted_role = next((role for word, role in _ROLE_WORDS.items() if word in terms(query)), None)
    out = []
    for i, candidate in enumerate(candidates):
        descriptor = candidate.descriptor
        said, row_named = _without_row(query, descriptor.row_key)
        label = _label_score(said, _element_name(candidate), dense[i] if dense else 0.0)
        context = " ".join(filter(None, (descriptor.region, descriptor.row_key, *descriptor.near)))
        near = 1.0 if row_named else similarity(query, context) if context else label
        score = 0.8 * label + 0.2 * near
        if wanted_role:
            score += 0.05 if descriptor.role == wanted_role else -0.05
        if not candidate.visible or not candidate.enabled:
            score *= 0.5
        out.append((candidate, round(max(0.0, min(1.0, score)), 6)))
    return out


def _without_row(query: str, row_key: str | None) -> tuple[str, bool]:
    """"delete invoice 1043" on row "Invoice 1043" asks for "delete"."""

    if not row_key or not covered(row_key, query):
        return query, False
    row = set(terms(row_key))
    words = [w for w in fold(query).split() if not set(terms(w)) <= row]
    while words and words[-1] in ("for", "the", "of", "in", "on", "from", "at", "with"):
        words.pop()
    return " ".join(words) or query, True


def _label_score(query: str, name: str, dense: float) -> float:
    """How well a name answers the query: exact, curated label, then similarity."""

    if not name:
        return 0.0
    folded, shown = fold(query), fold(name)
    bare = " ".join(w for w in folded.split() if w not in _ROLE_WORDS) or folded  # "email field" means "email"
    if shown in (folded, bare):
        return 1.0
    if any(shown in group and bare in group for group in _SYNONYMS):
        return _CONCEPT_SCORE
    wanted, have = concepts(query) | concepts(bare), concepts(name)
    if wanted & have:
        return _CONCEPT_SCORE
    label = max(similarity(bare, name), dense * 0.95)
    named = set(terms(name)) - _FILLER  # "From station" keeps its "from"
    if named and named <= set(terms(bare)):
        label = max(label, _SUBSET_SCORE)
    if (wanted and have) or _opposed(folded, shown) or _other_numbers(folded, shown):
        return min(label, _CONFLICT_CAP)  # another field, the opposite act, another number
    return label


def _intent_adjustment(intent: Intent, effect: SideEffect) -> float:
    """A goal that asks to cancel prefers cancelling commands; a question prefers reads."""

    if effect in intent.forbidden:
        return -INTENT_BONUS
    if effect in intent.requested:
        return INTENT_BONUS
    return -INTENT_BONUS if effect in _WRITES and intent.read_only else 0.0


def _opposed(query: str, name: str) -> bool:
    a, b = f" {query} ", f" {name} "

    def has(text: str, word: str) -> bool:
        return f" {word} " in text if word.isascii() else word in text

    return any((has(a, x) and not has(b, x) and has(b, y) and not has(a, y))
               or (has(a, y) and not has(b, y) and has(b, x) and not has(a, x)) for x, y in _ANTONYMS)


def _other_numbers(query: str, name: str) -> bool:
    """Two times, rows or ids are different things, not "almost the same"."""

    asked, shown = Counter(re.findall(r"\d+", query)), Counter(re.findall(r"\d+", name))
    return bool(asked and shown) and asked != shown


def _bm25(query: Sequence[str], docs: Sequence[_Doc], *, k1: float = 1.2, b: float = 0.75) -> list[float]:
    if not docs:
        return []
    wanted = set(query)
    frequency = {term: sum(term in d.counts for d in docs) for term in wanted}
    average = sum(d.length for d in docs) / len(docs) or 1.0
    idf = {term: math.log(1 + (len(docs) - n + 0.5) / (n + 0.5)) for term, n in frequency.items() if n}
    out = []
    for doc in docs:
        norm = k1 * (1 - b + b * doc.length / average)
        out.append(sum(weight * doc.counts[t] * (k1 + 1) / (doc.counts[t] + norm)
                       for t, weight in idf.items() if t in doc.counts))
    return out
