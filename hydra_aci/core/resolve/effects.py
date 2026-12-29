"""Hydra's own reading of what an operation changes, before a site's claims.

Why: discovery and templating must give a side-effect class to operations that
nobody has run, and the stricter class always wins (§11.10.2, BUILD "unknown
side effect is never Read"). This local reading is a floor: an injected
:class:`~hydra_aci.core.ports.SideEffectClassifier` (safety/) and a publisher's
hints can only raise it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from ..ports import SideEffectClassifier
from ..schema import SideEffect, stricter
from .text import words

_READ_VERBS = frozenset(
    "get list search find query lookup check read show view fetch describe browse count my suggest autocomplete "
    "filter discover retrieve detail details info status is has availability".split()
)
_WRITE_VERBS = frozenset(
    "add create new insert register signup book order buy purchase pay checkout reserve hold schedule send submit "
    "apply confirm approve reject accept decline publish post share comment reply message email invite follow "
    "unfollow like vote rate update edit change set patch renew extend modify rename move assign toggle enable "
    "disable mark delete remove destroy cancel revoke clear purge drop reset archive close unsubscribe subscribe "
    "logout signout login signin upload import transfer withdraw deposit donate refund activate deactivate start "
    "stop finish lock unlock place request make save write put generate run execute trigger sync enroll issue "
    "escalate merge deploy claim redeem join leave install uninstall dispatch ship".split()
)
# Verbs written as two words: "check_in", "sign_up", "log_out", "opt_in".
_WRITE_PAIRS = frozenset({("check", "in"), ("check", "out"), ("sign", "in"), ("sign", "up"), ("sign", "out"),
                          ("log", "in"), ("log", "out"), ("opt", "in"), ("opt", "out")})
# Write verbs that stay verbs after a noun ("booking_cancel"); words that are usually nouns are left out.
_STRONG_WRITES = _WRITE_VERBS - frozenset(
    "order review message comment post email share archive close set place request report open mark like follow "
    "vote rate start stop run save write put make new schedule hold lock finish complete".split())
# Words that make a GET a write: unambiguous actions, not nouns such as "book" or "order" in "/book/dune".
_GET_ACTIONS = frozenset(
    "add create delete remove cancel logout signout unsubscribe confirm activate deactivate checkout purchase buy "
    "send submit approve reject apply enable disable rename transfer revoke withdraw destroy purge clear unlock "
    "lock pay reset".split()
)
_DESTRUCTIVE = frozenset("delete remove destroy erase purge cancel revoke terminate wipe drop deactivate unsubscribe".split())
_FINANCIAL = frozenset("pay payment payments checkout purchase buy order charge charged donate transfer withdraw "
                       "deposit refund bid tip billing invoice".split())
_IDENTITY = frozenset("password passwords credential credentials account accounts profile login signin signup "
                      "register identity auth authorize permission permissions role roles address".split())
_SEND = frozenset("send message messages sms invite share publish post comment comments reply review reviews notify "
                  "contact email emails follow submit".split())
_BOOKING = frozenset("book booking bookings reserve reservation reservations hold".split())
_MONEY = frozenset("charged charge fee fees price cost card chf eur usd gbp total amount rate money".split())

# Phrases in a description that state a change; they raise, never lower.
_SAYS_WRITE = re.compile(
    r"(?i)\b(?:is|are|will\s+be|gets)\s+charged\b|\bwill\s+(?:send|delete|cancel|create|book|pay|purchase|update|remove)\b"
    r"|\b(?:sends|deletes|cancels|removes|creates|books|places|charges|purchases|submits|updates)\s+(?:a|an|the|your|this)\b"
)
_SAYS_FINANCIAL = re.compile(r"(?i)\bcharged\b|\bpayment\b|\bpays?\s+(?:for|with)\b|\bplaces?\s+(?:an|the)\s+order\b")
_SEARCH_LIKE = frozenset("search query _search lookup autocomplete suggest find".split())


def _writes_by_name(name_words: list[str]) -> bool:
    if not name_words:
        return False
    if name_words[0] in _WRITE_VERBS or tuple(name_words[:2]) in _WRITE_PAIRS:
        return True
    if any(w in ("and", "or", "then") and nxt in _WRITE_VERBS for w, nxt in zip(name_words, name_words[1:])):
        return True
    return name_words[0] not in _READ_VERBS and any(w in _STRONG_WRITES for w in name_words[1:])


def _category(all_words: set[str], text: str, params: set[str]) -> SideEffect:
    """The strictest write class the words point to (at least reversible)."""

    found = [SideEffect.REVERSIBLE]
    if all_words & _DESTRUCTIVE:
        found.append(SideEffect.DESTRUCTIVE)
    if all_words & _FINANCIAL or _SAYS_FINANCIAL.search(text):
        found.append(SideEffect.FINANCIAL)
    if all_words & _BOOKING and (all_words & _MONEY or _MONEY & set(words(text))):
        found.append(SideEffect.FINANCIAL)
    if all_words & _IDENTITY:
        found.append(SideEffect.IDENTITY)
    if all_words & _SEND:
        found.append(SideEffect.SEND)
    if {"amount", "iban", "card", "card_number"} & params and {"recipient", "to", "payee", "iban"} & params:
        found.append(SideEffect.FINANCIAL)
    return stricter(*found)


def read_effect(*, method: str | None = None, name: str = "", path: str = "", text: str = "",
                params: Iterable[str] = (), collection: bool = False) -> SideEffect:
    """Hydra's class for an operation from its method, name, path and description.

    ``method=None`` means the transport method says nothing (MCP, WebMCP,
    GraphQL fields): the name decides. A POST is a read only for a search-like
    last path segment that returns a collection (LRN-14).
    """

    name_words = words(name)
    segments = [s for s in path.split("/") if s and not s.startswith("{")]
    path_words = [w for s in segments for w in words(s)]
    param_set = {p.lower() for p in params}
    verb = (method or "").upper()
    if verb in ("", "GET", "HEAD", "OPTIONS"):
        if verb:
            wrote = bool(name_words[:1] and name_words[0] in _GET_ACTIONS) or any(s.lower() in _GET_ACTIONS
                                                                                 for s in segments)
        else:
            wrote = _writes_by_name(name_words) or bool(
                not (name_words[:1] and name_words[0] in _READ_VERBS) and _SAYS_WRITE.search(text))
        if not wrote:
            return SideEffect.READ
        return _category(set(name_words) | set(path_words), text, param_set)
    if verb == "POST" and collection and segments and segments[-1].lower() in _SEARCH_LIKE:
        all_words = set(name_words) | set(path_words)
        if not _writes_by_name(name_words) and not all_words & (_DESTRUCTIVE | _FINANCIAL | _SEND) \
                and not _SAYS_WRITE.search(text):
            return SideEffect.READ
    effect = _category(set(name_words) | set(path_words), text, param_set)
    return stricter(effect, SideEffect.DESTRUCTIVE) if verb == "DELETE" else effect


def default_classifier() -> SideEffectClassifier | None:
    """The safety module's classifier, when it is installed."""

    try:
        from ..safety import EffectClassifier
    except ImportError:
        return None
    return EffectClassifier()


def classify(classifier: SideEffectClassifier | None, *, method: str | None = None, url: str | None = None,
             name: str = "", path: str = "", text: str = "", params: Iterable[str] = (), collection: bool = False,
             listing: bool = False, hints: Mapping[str, Any] | None = None) -> SideEffect:
    """The stricter of the local reading and the safety module's, when one is injected.

    ``listing`` says the protocol itself names a read (a GraphQL query, a
    ``my...`` listing), so the label is read as "list <name>" and a noun such as
    "bookings" is not taken for the act of booking.
    """

    local = read_effect(method=method, name=name, path=path, text=text, params=params, collection=collection)
    if classifier is None:
        return local
    label = name
    if local is SideEffect.READ and (listing or words(name)[:1] == ["my"]):
        label = f"list {' '.join(words(name))}"
    return stricter(local, classifier.classify(method=method, url=url, label=label or None, declared=local,
                                               hints=hints))
