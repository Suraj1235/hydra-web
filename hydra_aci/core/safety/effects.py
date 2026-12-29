"""Side-effect classification: the strictest signal wins and unknown is never READ.

Why (§11.2, §16.4, report 05 §2.6): the first Hydra paused only for financial and
destructive words and missed ``/v1/transfers``, "Delete", "Order now" and
``GET /account/delete``. Here every signal can only raise the class:

* READ needs proof: a safe method with no action in the URL, a read-only label,
  a navigation role, or a trusted published contract (``declared``).
* Anything else is at least REVERSIBLE (an unknown write), which pauses until the
  command is validated.
* ``hints`` (MCP annotations, WebMCP hints, page text) come from the site or a
  tool author and only add care.

``declared`` is only for a contract Hydra trusts (an admitted OpenAPI, GraphQL
or UCP document). A trusted contract may say that a POST reads (a search or a
GraphQL query); it never lowers PUT, PATCH, DELETE or any word in the request.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from ..schema import SideEffect, stricter

__all__ = ["EffectClassifier", "classify", "get_action"]

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _forms(*verbs: str) -> frozenset[str]:
    """Each verb with its common inflections (delete, deletes, deleted, deleting)."""

    out: set[str] = set()
    for verb in verbs:
        out.add(verb)
        if verb.endswith("e"):
            out.update({verb + "s", verb + "d", verb[:-1] + "ing"})
        elif verb.endswith("y") and len(verb) > 2 and verb[-2] not in "aeiou":
            out.update({verb[:-1] + "ies", verb[:-1] + "ied", verb + "ing"})
        else:
            out.update({verb + "s", verb + "es", verb + "ed", verb + "ing"})
            if len(verb) > 2 and verb[-1] not in "aeiouwxy" and verb[-2] in "aeiou":
                out.update({verb + verb[-1] + "ed", verb + verb[-1] + "ing"})
    return frozenset(out)


# Verbs: count wherever they appear.
_DESTRUCTIVE_VERBS = _forms(
    "delete", "destroy", "remove", "erase", "purge", "wipe", "deactivate", "terminate", "revoke",
    "unsubscribe", "discard", "trash", "drop", "uninstall", "void", "expel", "ban",
) | {"löschen", "supprimer", "eliminar", "borrar", "excluir", "cancellazione", "elimina"}
_FINANCIAL_VERBS = _forms(
    "pay", "purchase", "buy", "checkout", "charge", "transfer", "withdraw", "deposit", "refund", "donate",
    "subscribe", "renew", "upgrade", "invest", "trade", "bid", "tip", "rent", "remit", "wire", "topup",
    "payout", "reserve",
) | {"kaufen", "bezahlen", "bestellen", "acheter", "payer", "comprar", "pagar", "pagare", "paid"}
_SEND_VERBS = _forms(
    "send", "reply", "forward", "publish", "share", "tweet", "invite", "dm", "email", "mail", "rsvp", "notify",
) | {"senden", "envoyer", "enviar", "inviare", "sent"}
_IDENTITY_VERBS = _forms(
    "sign", "register", "agree", "accept", "consent", "attest", "certify", "authorize", "authorise",
    "grant", "enroll", "enrol", "login", "signin", "signup", "impersonate", "authenticate", "unlock",
)
_REVERSIBLE_VERBS = _forms(
    "add", "update", "edit", "save", "set", "change", "toggle", "enable", "disable", "create", "upload",
    "rename", "move", "copy", "archive", "mark", "follow", "like", "favorite", "favourite", "bookmark",
    "submit", "confirm", "apply", "start", "stop", "reset", "restore", "schedule", "assign", "block",
    "unblock", "join", "leave", "vote", "rate", "clear", "close", "cancel", "manage", "modify", "insert",
    "write", "run", "execute", "trigger", "lock",
)
# Nouns: count for requests with a write method and for buttons, not for navigation.
_FINANCIAL_NOUNS = frozenset(
    "payment payments transaction transactions transfer transfers order orders checkout purchase purchases "
    "charge charges invoice invoices billing subscription subscriptions booking bookings reservation "
    "reservations payout payouts withdrawal withdrawals wallet funds money card cards autopay autorenew".split()
)
_SEND_NOUNS = frozenset(
    "message messages email emails mail comment comments post posts reply replies invitation invitations "
    "review reviews share shares notification notifications sms dm".split()
)
_IDENTITY_NOUNS = frozenset(
    "password passwords credential credentials consent agreement agreements signature signatures apikey "
    "apikeys token tokens permission permissions role roles mfa 2fa account accounts terms identity kyc "
    "authentication".split()
)
_DESTRUCTIVE_PHRASE_OBJECTS = frozenset(
    "account order booking reservation subscription membership plan flight ticket appointment transaction "
    "payment registration contract project repository repo database".split()
)
_READ_VERBS = frozenset(
    "get gets search searches find list lists view views show shows read reads browse see query fetch lookup "
    "check inspect display filter sort next previous prev more expand collapse preview details detail learn "
    "compare track download export estimate quote".split()
)
_NAVIGATION_ROLES = frozenset({"link", "searchbox", "tab", "heading", "treeitem", "row", "cell"})
# Filling or picking in a field commits nothing, so only verbs count there.
_INPUT_ROLES = frozenset({"textbox", "combobox", "listbox", "option", "spinbutton", "slider", "radio"})
# After a leading read verb these, and -ed/-ing words, describe the thing read
# ("get scheduled transactions", "get rating reviews", "check opening hours").
_PARTICIPLES = frozenset({"sent", "paid", "bought", "sold", "spent"})
_PHRASES: tuple[tuple[re.Pattern[str], SideEffect], ...] = tuple(
    (re.compile(pattern), effect)
    for pattern, effect in (
        (r"\b(place|complete|confirm|submit|finali[sz]e)( (my|the|your))? (order|purchase|booking|payment|reservation)\b", SideEffect.FINANCIAL),
        (r"\b(order|buy|book|pay|rent|reserve) now\b", SideEffect.FINANCIAL),
        (r"\bsend( (the|my|your))? (money|funds|payment)\b", SideEffect.FINANCIAL),
        (r"\b(check out|checkout|add funds|top up)\b", SideEffect.FINANCIAL),
        (r"\b(start|begin) (free )?trial\b", SideEffect.FINANCIAL),
        (r"\b(cancel|close|end|terminate)( (my|the|this|your))? (account|order|booking|reservation|subscription|membership|plan|flight|ticket|appointment|transaction|payment|registration)\b", SideEffect.DESTRUCTIVE),
        (r"\b(post|publish) (a |the |your )?(review|comment|reply|message|tweet|update)\b", SideEffect.SEND),
        (r"^(post|publish|reply|send)$", SideEffect.SEND),
        (r"\b(sign|log) ?(in|up)\b", SideEffect.IDENTITY),
        (r"\b(create|open|register)( (an?|my|your))? account\b", SideEffect.IDENTITY),
        (r"\b(change|reset|update|set)( (my|the|your))? (password|pin|email|phone|recovery)\b", SideEffect.IDENTITY),
        (r"\b(disable|turn off|remove)\b.*\b(2fa|mfa|two factor|authentication|security)\b", SideEffect.IDENTITY),
        (r"\b(i agree|accept( all)?( the)? terms|apply now|apply for)\b", SideEffect.IDENTITY),
        (r"\b(user|account|profile) (info|information|details|data|settings)\b.*\b(update|change|edit)\b", SideEffect.IDENTITY),
        (r"\b(update|change|edit)\b.*\b(user|account|profile) (info|information|details|data)\b", SideEffect.IDENTITY),
    )
)
# Read-like phrases whose words would otherwise look like writes.
_READ_PHRASES = re.compile(
    r"\b(address book|guest ?book|order (history|status|details|by)|sort order|payment (history|methods?)|"
    r"(view|show|see|track)( my| the| your)? (orders?|payments?|bookings?|reservations?)|apply (filters?|sort))\b"
)

_ACTION_PARAMS = frozenset({"action", "do", "op", "cmd", "act", "task", "method", "_method", "mode", "operation"})
_ACTION_SEGMENTS = {
    "delete": SideEffect.DESTRUCTIVE, "destroy": SideEffect.DESTRUCTIVE, "remove": SideEffect.DESTRUCTIVE,
    "unsubscribe": SideEffect.DESTRUCTIVE, "deactivate": SideEffect.DESTRUCTIVE, "cancel": SideEffect.DESTRUCTIVE,
    "trash": SideEffect.DESTRUCTIVE, "revoke": SideEffect.DESTRUCTIVE, "purge": SideEffect.DESTRUCTIVE,
    "wipe": SideEffect.DESTRUCTIVE, "destroy_all": SideEffect.DESTRUCTIVE,
    "logout": SideEffect.REVERSIBLE, "log-out": SideEffect.REVERSIBLE, "signout": SideEffect.REVERSIBLE,
    "sign-out": SideEffect.REVERSIBLE, "add-to-cart": SideEffect.REVERSIBLE, "addtocart": SideEffect.REVERSIBLE,
}


def _tokens(text: str) -> list[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    return [t for t in re.split(r"[\W_]+", spaced.casefold()) if t]


def _word_class(token: str) -> SideEffect | None:
    if token in _DESTRUCTIVE_VERBS:
        return SideEffect.DESTRUCTIVE
    if token in _FINANCIAL_VERBS:
        return SideEffect.FINANCIAL
    if token in _SEND_VERBS:
        return SideEffect.SEND
    if token in _IDENTITY_VERBS:
        return SideEffect.IDENTITY
    if token in _REVERSIBLE_VERBS:
        return SideEffect.REVERSIBLE
    return None


def _noun_class(token: str) -> SideEffect | None:
    if token in _FINANCIAL_NOUNS:
        return SideEffect.FINANCIAL
    if token in _SEND_NOUNS:
        return SideEffect.SEND
    if token in _IDENTITY_NOUNS:
        return SideEffect.IDENTITY
    return None


def _strongest(found: Iterable[SideEffect | None]) -> SideEffect | None:
    effects = [e for e in found if e is not None]
    return stricter(*effects) if effects else None


_ID_SEGMENT = re.compile(r"^(\d+|[0-9a-f]{8,}|[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12})$")


def _segment_action(segment: str) -> SideEffect | None:
    return _ACTION_SEGMENTS.get(re.sub(r"\.(php|aspx?|do|cgi|jsp|html?)$", "", segment))


def get_action(url: str) -> SideEffect | None:
    """The class of a GET that looks like it changes state, else None.

    Narrow on purpose: the commit gate holds such a GET unless an intent armed
    it, so ``/checkout`` or ``/invoice/pay`` (pages with a form) are not listed.
    """

    try:
        parts = urlsplit(url)
        query = parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        return SideEffect.REVERSIBLE
    found: list[SideEffect | None] = []
    # "/%64elete", "/delete;jsessionid=1" and "/items/42:delete" name the same action.
    segments = [s for s in (unquote(p).casefold().split(";")[0] for p in parts.path.split("/")) if s]
    if segments:
        found.append(_segment_action(segments[-1].split(":")[-1]))
        if len(segments) > 1 and _ID_SEGMENT.match(segments[-1]):
            found.append(_segment_action(segments[-2]))  # "/items/delete/42"
    for key, value in query:
        name = key.casefold()
        if name in _ACTION_PARAMS:
            words = _tokens(value)
            if name in ("_method", "method") and value.casefold() in ("delete", "put", "patch", "post"):
                found.append(SideEffect.DESTRUCTIVE if value.casefold() == "delete" else SideEffect.REVERSIBLE)
            elif words and words[0] not in _READ_VERBS:
                found.append(_strongest(_word_class(w) for w in words))
        elif name in ("delete", "remove", "unsubscribe") and value not in ("", "0", "false"):
            found.append(SideEffect.DESTRUCTIVE)
        elif name == "add-to-cart":
            found.append(SideEffect.REVERSIBLE)
    return _strongest(found)


def _url_class(method: str | None, url: str) -> SideEffect | None:
    if method is None or method in _SAFE_METHODS:
        return get_action(url)
    try:
        parts = urlsplit(url)
    except ValueError:
        return SideEffect.REVERSIBLE
    words = _tokens(parts.path) + [w for k, v in parse_qsl(parts.query) for w in _tokens(f"{k} {v}")]
    return _strongest([_word_class(w) for w in words] + [_noun_class(w) for w in words])


def _label_class(label: str, role: str | None) -> tuple[SideEffect | None, bool]:
    """(write class the label asserts, whether the label reads as a read)."""

    text = " ".join(_tokens(label))
    if not text:
        return None, False
    phrases = _strongest(effect for pattern, effect in _PHRASES if pattern.search(text))
    reads = _READ_PHRASES.search(text)
    remainder = _READ_PHRASES.sub(" ", text).split()
    leading_read = bool(reads) or text.split()[0] in _READ_VERBS
    words: list[SideEffect | None] = []
    for index, token in enumerate(remainder):
        # A read verb first ("get payment methods") makes later nouns harmless.
        if token in ("cancel", "close", "end"):
            following = set(remainder[index + 1: index + 4])
            words.append(SideEffect.DESTRUCTIVE if following & _DESTRUCTIVE_PHRASE_OBJECTS else SideEffect.REVERSIBLE)
            continue
        if leading_read and index and (token.endswith(("ed", "ing")) or token in _PARTICIPLES or _noun_class(token)):
            continue  # "search emails", "get sent transfers": things read, not acts
        if token == "order" and index == 0:
            words.append(SideEffect.FINANCIAL)
        words.append(_word_class(token))
        if not leading_read and role not in _NAVIGATION_ROLES | _INPUT_ROLES:
            words.append(_noun_class(token))
    found = _strongest([phrases, *words])
    return found, found is None and leading_read


def _hint_class(hints: Mapping[str, Any]) -> SideEffect | None:
    found: list[SideEffect] = []
    lowered = {str(k).casefold(): v for k, v in hints.items()}
    if lowered.get("destructivehint") is True:
        found.append(SideEffect.DESTRUCTIVE)
    if lowered.get("readonlyhint") is False:
        # MCP: a tool that is not read-only is destructive unless it says otherwise.
        found.append(SideEffect.REVERSIBLE if lowered.get("destructivehint") is False else SideEffect.DESTRUCTIVE)
    if lowered.get("consequentialhint") is True or lowered.get("consequential") is True:
        found.append(SideEffect.FINANCIAL)
    effect = str(lowered.get("effecthint", "")).casefold()
    if effect == "consequential":
        found.append(SideEffect.FINANCIAL)
    elif effect == "modifies":
        found.append(SideEffect.REVERSIBLE)
    side = str(lowered.get("sideeffect") or lowered.get("side_effect") or "").casefold()
    if side in SideEffect._value2member_map_:
        found.append(SideEffect(side))
    return stricter(*found) if found else None


def classify(*, method: str | None = None, url: str | None = None, label: str | None = None,
             role: str | None = None, declared: SideEffect | None = None,
             hints: Mapping[str, Any] | None = None) -> SideEffect:
    """The strictest of all signals; see the module docstring."""

    verb = method.strip().upper() if method else None
    role = role.casefold() if role else None
    signals: list[SideEffect] = []
    method_floor: SideEffect | None = None
    if verb == "DELETE" or verb == "PURGE":
        signals.append(SideEffect.DESTRUCTIVE)
    elif verb is not None and verb not in _SAFE_METHODS:
        method_floor = SideEffect.REVERSIBLE
    if url:
        found = _url_class(verb, url)
        if found:
            signals.append(found)
    label_reads = False
    if label:
        found, label_reads = _label_class(label, role)
        if found:
            signals.append(found)
    hint = _hint_class(hints) if hints else None
    if hint and hint.is_write:  # a hint saying "read" proves nothing
        signals.append(hint)
    if declared is not None and declared.is_write:
        signals.append(declared)

    trusted_read = declared is not None and not declared.is_write
    if method_floor is not None and not (verb == "POST" and trusted_read and not signals):
        signals.append(method_floor)
    if signals:
        return stricter(*signals)
    if declared is SideEffect.NONE and verb is None:
        return SideEffect.NONE
    read_proof = (verb in _SAFE_METHODS or trusted_read or label_reads or role in _NAVIGATION_ROLES)
    return SideEffect.READ if read_proof else SideEffect.REVERSIBLE


class EffectClassifier:
    """:class:`hydra_aci.core.ports.SideEffectClassifier`."""

    def classify(self, *, method: str | None = None, url: str | None = None, label: str | None = None,
                 role: str | None = None, declared: SideEffect | None = None,
                 hints: Mapping[str, Any] | None = None) -> SideEffect:
        return classify(method=method, url=url, label=label, role=role, declared=declared, hints=hints)
