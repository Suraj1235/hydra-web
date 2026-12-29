"""Verb and entity of an operation, and the canonical names of its fields (§11.10.1).

Why: two sites, two sources and two devices must mint the same key for the same
operation, or their commands never merge or transfer. The verb is from a fixed
list, the entity from the canonical vocabulary (schema.org first), and a field's
mapping is made once and pinned per site.
"""

from __future__ import annotations

import re

from ..ports import MappingStore, Retriever
from ..schema import OperationVerb, canonical_entity, canonical_name, entity_name, normalize_label
from .text import words

_VERBS: dict[str, OperationVerb] = {
    **dict.fromkeys("search find query lookup suggest autocomplete filter discover".split(), OperationVerb.SEARCH),
    **dict.fromkeys("list browse all index my".split(), OperationVerb.LIST),
    **dict.fromkeys("get read fetch show view retrieve check describe count detail details info".split(),
                    OperationVerb.GET),
    **dict.fromkeys("create add new insert register signup book order purchase buy make place upload schedule".split(),
                    OperationVerb.CREATE),
    **dict.fromkeys("update edit change set patch renew extend modify rename mark toggle enable disable move assign "
                    "save put".split(), OperationVerb.UPDATE),
    **dict.fromkeys("delete remove destroy clear purge drop unsubscribe".split(), OperationVerb.DELETE),
    **dict.fromkeys("cancel revoke void abort withdraw".split(), OperationVerb.CANCEL),
    **dict.fromkeys("hold reserve".split(), OperationVerb.HOLD),
    **dict.fromkeys("submit send apply checkout pay confirm approve reply publish share comment review rate vote "
                    "follow message post".split(), OperationVerb.SUBMIT),
}
_READ_VERBS = frozenset({OperationVerb.SEARCH, OperationVerb.LIST, OperationVerb.GET})
# What a verb creates when the request names nothing else: ``POST /api/book`` makes a Reservation.
_VERB_ENTITIES = {"book": "Reservation", "reserve": "Reservation", "order": "Order", "checkout": "Order",
                  "purchase": "Order", "buy": "Order", "subscribe": "Subscription", "message": "Message",
                  "review": "Review", "comment": "Comment"}
_STOP = frozenset("my all the a an by for of to from with on in new current available and or".split())
_PATH_NOISE = frozenset("api apis v1 v2 v3 v4 rest json public graphql search query find lookup autocomplete suggest "
                        "all list _search index".split())
_GENERIC = frozenset("object string response error item items result results data array integer number boolean "
                     "message json status success page list paginated value record records entry entries node "
                     "nodes edge edges hit hits".split())
_WRAPPERS = re.compile(r"(Response|Results?|List|Page|Collection|Envelope|Payload|Data|DTO|Dto|Model|Schema|"
                       r"Connection|Edge|Output)$")


def clean_entity(label: str | None) -> str | None:
    """A response type or array name that says what is returned, else ``None``."""

    if not label:
        return None
    trimmed = _WRAPPERS.sub("", label.strip()) or label.strip()
    normalized = normalize_label(trimmed)
    if not normalized or normalized in _GENERIC or not re.search(r"[^\d_]", normalized):
        return None
    return entity_name(trimmed)


def _method_verb(method: str | None, *, write: bool, collection: bool, filtered: bool) -> OperationVerb:
    if method == "DELETE":
        return OperationVerb.DELETE
    if method in ("PUT", "PATCH"):
        return OperationVerb.UPDATE
    if write:
        return OperationVerb.CREATE
    if collection or method == "POST":
        return OperationVerb.SEARCH if filtered or method == "POST" else OperationVerb.LIST
    return OperationVerb.GET


def path_nouns(path: str) -> list[str]:
    """Literal path segments that name things, not verbs, versions or files."""

    segments = [s for s in path.split("/") if s and not s.startswith("{")]
    return [s for s in segments if normalize_label(s) not in _PATH_NOISE and not _VERBS.get((words(s) or [""])[0])
            and not re.fullmatch(r"v\d+|\d+(\.\d+)*", s) and "." not in s]


def derive_operation(name: str, *, method: str | None = None, path: str = "", write: bool = False,
                     collection: bool = False, filtered: bool = False, entity_hint: str | None = None,
                     inputs: tuple[str, ...] = ()) -> tuple[OperationVerb, str, str | None]:
    """``(verb, entity, variant)``; ``variant`` tells apart two same-verb operations."""

    name_words = words(name)
    verb = _VERBS.get(name_words[0]) if name_words else None
    if name_words[1:2] == ["hold"] and name_words[0] in ("place", "create", "add", "make", "put"):
        verb = OperationVerb.HOLD
    method = method.upper() if method else None
    if verb is None:
        verb = _method_verb(method, write=write, collection=collection, filtered=filtered)
    elif write and verb in _READ_VERBS:
        verb = next((v for w in name_words if (v := _VERBS.get(w)) and v not in _READ_VERBS),
                    _method_verb(method, write=True, collection=collection, filtered=filtered))
    elif not write and verb not in _READ_VERBS:
        verb = _method_verb(method, write=False, collection=collection, filtered=filtered)
    elif verb is OperationVerb.GET and collection:
        verb = OperationVerb.SEARCH if filtered else OperationVerb.LIST

    nouns = path_nouns(path)
    entity = clean_entity(entity_hint)
    if entity is None:
        rest = name_words[1:] if name_words and _VERBS.get(name_words[0]) else name_words
        if "by" in rest:
            rest = rest[: rest.index("by")]
        tail = [w for w in rest if w not in _STOP and w not in _GENERIC and w != "hold"]
        entity = clean_entity(tail[-1] if tail else None) or clean_entity(nouns[-1] if nouns else None)
    if entity is None and write:
        entity = next((e for w in [*name_words, *words(path)] if (e := _VERB_ENTITIES.get(w))), None)
    entity = entity or "Item"
    if verb is OperationVerb.HOLD and entity == "Hold":  # what is held is what matters: book_id -> Book
        held = next((i for i in inputs if re.fullmatch(r"(?i)\w+?_?id", i) and i.lower() != "id"), None)
        entity = clean_entity(re.sub(r"_?(id|Id|ID)$", "", held)) if held else None
        entity = entity or "Item"
    variant = None
    if nouns:
        last = normalize_label(nouns[-1])
        if canonical_entity(last) != canonical_entity(entity) and last.rstrip("s") != entity.lower().rstrip("s"):
            variant = last
    return verb, entity, variant


class NameMapper:
    """Canonical field names, pinned per site: the first admitted mapping wins."""

    def __init__(self, mappings: MappingStore | None = None, retriever: Retriever | None = None) -> None:
        self.mappings = mappings
        self.retriever = retriever

    async def canonical(self, site: str, label: str) -> str:
        """The pinned name, else the retriever's or the vocabulary's, else the site's own label."""

        if self.mappings is not None and (pinned := await self.mappings.pinned_name(site, label)):
            return pinned
        name = None
        if self.retriever is not None:
            name = await self.retriever.map_name(label, site=site, kind="field")
        name = name or canonical_name(label) or normalize_label(label) or "value"
        if self.mappings is not None:
            name = await self.mappings.pin_name(site, label, name)
        return name
