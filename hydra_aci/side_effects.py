"""Typed side-effect, approval, and retry policy decisions."""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Iterable, Mapping, Optional


class SideEffect(str, Enum):
    READ_ONLY = "read_only"
    IDEMPOTENT_WRITE = "idempotent_write"
    MUTATING = "mutating"
    DESTRUCTIVE = "destructive"
    FINANCIAL = "financial"
    AUTHENTICATION = "authentication"
    UNKNOWN = "unknown"


class MutationReason(str, Enum):
    READ_ONLY_ALLOWED = "read_only_allowed"
    AUTO_EXECUTED = "auto_executed"
    APPROVAL_REQUIRED = "approval_required"
    EXPLICITLY_APPROVED = "explicitly_approved"
    RETRY_READ_ONLY = "retry_read_only"
    RETRY_EXPLICITLY_IDEMPOTENT = "retry_explicitly_idempotent"
    RETRY_UNSAFE = "retry_unsafe"


@dataclass(frozen=True)
class MutationDecision:
    allowed: bool
    reason: MutationReason
    side_effect: SideEffect
    requires_approval: bool = False
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason.value,
            "side_effect": self.side_effect.value,
            "requires_approval": self.requires_approval,
            "detail": self.detail,
        }


class PendingKind(str, Enum):
    """Why an autonomous run paused for a human (the only points it ever does)."""

    FINANCIAL_CONFIRMATION = "financial_confirmation"
    DESTRUCTIVE_CONFIRMATION = "destructive_confirmation"
    MFA = "mfa"


@dataclass(frozen=True)
class PendingHumanAction:
    """A typed, pre-redacted description of an action awaiting human sign-off.

    Carries no raw argument values -- only a hash, a human-readable summary
    (domain + method + classification), and a call-bound ``resume_id`` -- so
    it is safe to print/serialize across the CLI and MCP boundaries.
    """

    session_id: str
    kind: PendingKind
    resume_id: str
    tool_name: str
    arguments_hash: str
    summary: str
    domain: str
    expires_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "kind": self.kind.value,
            "resume_id": self.resume_id,
            "tool_name": self.tool_name,
            "arguments_hash": self.arguments_hash,
            "summary": self.summary,
            "domain": self.domain,
            "expires_at": self.expires_at,
        }


def argument_fingerprint(arguments: dict[str, Any]) -> str:
    encoded = json.dumps(arguments, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def capability_fingerprint(meta: dict[str, Any]) -> str:
    for key in ("semantic_fingerprint", "semantic_id", "capability_id", "id", "tool_name", "name"):
        value = meta.get(key)
        if value:
            return str(value)
    public_meta = {
        key: value
        for key, value in meta.items()
        if key not in {"approval_granted", "idempotent", "headers"} and not key.startswith("_")
    }
    encoded = json.dumps(public_meta, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class MutationApproval:
    session_id: str
    capability_id: str
    argument_hash: str
    expires_at: float


class MutationAuthorizationStore:
    """Runtime-owned, short-lived, exact-call mutation approvals."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._records: dict[tuple[str, str, str], MutationApproval] = {}

    @staticmethod
    def _key(session_id: str, capability_id: str, arguments: dict[str, Any]) -> tuple[str, str, str]:
        return session_id, capability_id, argument_fingerprint(arguments)

    def grant(
        self,
        session_id: str,
        capability_id: str,
        arguments: dict[str, Any],
        *,
        ttl_seconds: float = 60.0,
    ) -> MutationApproval:
        if ttl_seconds <= 0:
            raise ValueError("approval ttl_seconds must be positive")
        key = self._key(session_id, capability_id, arguments)
        record = MutationApproval(*key, expires_at=self._clock() + ttl_seconds)
        self._records[key] = record
        return record

    def is_approved(self, session_id: str, capability_id: str, arguments: dict[str, Any]) -> bool:
        key = self._key(session_id, capability_id, arguments)
        record = self._records.get(key)
        if record is None:
            return False
        if record.expires_at <= self._clock():
            self._records.pop(key, None)
            return False
        return True

    def consume(self, session_id: str, capability_id: str, arguments: dict[str, Any]) -> bool:
        if not self.is_approved(session_id, capability_id, arguments):
            return False
        self._records.pop(self._key(session_id, capability_id, arguments), None)
        return True


class ProviderIdempotencyRegistry:
    """Trusted runtime registry of provider-supported idempotency contracts."""

    def __init__(self) -> None:
        self._contracts: dict[str, tuple[str, frozenset[str]]] = {}

    def register(self, capability_id: str, *, provider: str, methods: Iterable[str]) -> None:
        normalized = frozenset(str(method).upper() for method in methods)
        if not provider or not normalized:
            raise ValueError("provider and at least one method are required")
        self._contracts[capability_id] = (provider, normalized)

    def supports(self, capability_id: str, method: str) -> bool:
        contract = self._contracts.get(capability_id)
        return bool(contract and str(method).upper() in contract[1])


_EXPLICIT_EFFECTS = {
    "read": SideEffect.READ_ONLY,
    "read_only": SideEffect.READ_ONLY,
    "readonly": SideEffect.READ_ONLY,
    "capture": SideEffect.READ_ONLY,
    "idempotent_write": SideEffect.IDEMPOTENT_WRITE,
    "mutating": SideEffect.MUTATING,
    "mutation": SideEffect.MUTATING,
    "write": SideEffect.MUTATING,
    "remote_mutation": SideEffect.MUTATING,
    "browser_mutation": SideEffect.MUTATING,
    "destructive": SideEffect.DESTRUCTIVE,
    "financial": SideEffect.FINANCIAL,
    "authentication": SideEffect.AUTHENTICATION,
    "auth": SideEffect.AUTHENTICATION,
    "unknown": SideEffect.UNKNOWN,
}
def normalize_side_effect_label(label: str) -> SideEffect:
    """Normalize any of Hydra's side-effect label vocabularies to the
    canonical :class:`SideEffect` enum.

    Compiled capabilities carry side-effect labels from more than one
    vocabulary depending on which head produced them: ``capabilities.py``'s
    ``_side_effect()`` emits ``"read"``, ``"remote_mutation"``,
    ``"browser_mutation"``, ``"capture"``, or ``"unknown"`` for H1-H4/H3
    compiled tools, while ``classify_http_operation``/
    ``classify_tool_operation`` (used at execution time in
    ``action_executor.py``) emit the ``SideEffect`` enum's own literal
    values (``"mutating"``, ``"destructive"``, ``"financial"``, ...)
    directly. Any caller that needs to compare a capability's *stored*
    ``side_effect`` string against :class:`SideEffect` values -- e.g. the
    orchestrator's mutation-replay guard -- must normalize through this
    function first, or a label like ``"browser_mutation"`` (a real,
    in-catalog H2 form-submission capability) silently never matches
    ``SideEffect.MUTATING.value`` even though it unambiguously IS a
    mutation. Returns :attr:`SideEffect.UNKNOWN` for an empty/unrecognized
    label.
    """
    normalized = str(label or "").strip().lower().replace("-", "_").replace(" ", "_")
    return _EXPLICIT_EFFECTS.get(normalized, SideEffect.UNKNOWN)


_FINANCIAL_TERMS = frozenset(
    {
        "checkout", "payment", "payments", "pay", "purchase", "charge", "billing",
        "refund", "payout", "order", "orders", "cart", "invoice", "subscribe",
        "subscription", "subscriptions", "transfer", "withdraw", "deposit",
        "donate", "wallet", "debit", "giftcard", "redeem",
        # Travel-booking finalization tokens: a POST to a booking/reservation
        # endpoint is a money-committing finalize (GET reads stay READ_ONLY).
        "book", "booking", "reserve", "reservation",
    }
)
_DESTRUCTIVE_TERMS = frozenset(
    {
        "delete", "remove", "destroy", "cancel", "terminate", "deactivate",
        "revoke", "purge", "erase", "unsubscribe",
        # "wipe" is a destructive verb with no benign homonym in a URL path or
        # a tool name (unlike e.g. "reset", which is usually a password flow).
        # Added when a live MCP server exposing `wipe_all_data` auto-executed.
        "wipe",
    }
)
_AUTH_TERMS = frozenset(
    {"login", "logout", "signin", "signout", "oauth", "token", "password", "session"}
)

# Finalization-only button labels (deliberately narrower than the URL term sets,
# so ordinary browsing/navigation is never gated -- only the last irreversible
# click). Matched against a browser click's visible target label + role.
_FINANCIAL_CLICK_TERMS = frozenset(
    {
        "pay now", "place order", "confirm order", "confirm purchase",
        "complete purchase", "complete order", "submit payment", "authorize payment",
        "checkout", "confirm payment", "confirm transfer", "send money", "buy now",
        # Travel-booking finalize labels (multi-word -> low false-positive):
        # the irreversible stop-before-book click.
        "book now", "reserve now", "complete booking", "confirm booking",
        "confirm reservation", "complete reservation", "reserve room", "book room",
    }
)
_DESTRUCTIVE_CLICK_TERMS = frozenset(
    {
        "delete account", "delete permanently", "remove account", "deactivate account",
        "close account", "confirm deletion", "yes, delete", "yes delete",
        "terminate account", "permanently delete",
    }
)
# Field names that signal a real money-movement payload even when the URL is opaque.
_FINANCIAL_CARD_FIELDS = frozenset(
    {"card_number", "cardnumber", "cvv", "cvc", "routing_number", "account_number", "iban", "swift"}
)
def classify_http_operation(
    method: str,
    url: str,
    *,
    explicit: Optional[str] = None,
    graphql_kind: Optional[str] = None,
    explicit_trusted: bool = False,
) -> SideEffect:
    if explicit is not None:
        normalized = str(explicit).strip().lower().replace("-", "_").replace(" ", "_")
        classified = _EXPLICIT_EFFECTS.get(normalized, SideEffect.UNKNOWN)
        if classified not in {SideEffect.READ_ONLY, SideEffect.IDEMPOTENT_WRITE} or explicit_trusted:
            return classified

    normalized_method = str(method or "").upper()
    if normalized_method in {"GET", "HEAD", "OPTIONS"}:
        return SideEffect.READ_ONLY
    if normalized_method == "DELETE":
        return SideEffect.DESTRUCTIVE
    if normalized_method == "PUT":
        return SideEffect.IDEMPOTENT_WRITE
    if normalized_method == "PATCH":
        return SideEffect.MUTATING
    if normalized_method != "POST":
        return SideEffect.UNKNOWN

    if str(graphql_kind or "").lower() == "query":
        return SideEffect.READ_ONLY
    if str(graphql_kind or "").lower() == "mutation":
        return SideEffect.MUTATING

    terms = set(str(url).lower().replace("-", "_").replace("/", "_").split("_"))
    if terms & _FINANCIAL_TERMS:
        return SideEffect.FINANCIAL
    # REST APIs commonly model deletes as POST /x/cancel, /x/delete, etc.
    if terms & _DESTRUCTIVE_TERMS:
        return SideEffect.DESTRUCTIVE
    if terms & _AUTH_TERMS:
        return SideEffect.AUTHENTICATION
    return SideEffect.UNKNOWN


def classify_argument_payload(arguments: dict[str, Any]) -> SideEffect:
    """Detect a money-movement payload from argument field names alone.

    URL terms miss opaque finalize endpoints (e.g. ``POST /api/v3/finalize``);
    a card/bank field, or an ``amount``+``currency`` pair, is a strong signal.
    Biased toward catching more -- a false positive costs one extra
    confirmation, a false negative auto-executes real money movement.
    """
    if not isinstance(arguments, dict):
        return SideEffect.UNKNOWN
    keys = {str(k).lower() for k in arguments}
    if keys & _FINANCIAL_CARD_FIELDS:
        return SideEffect.FINANCIAL
    if {"amount", "currency"} <= keys:
        return SideEffect.FINANCIAL
    return SideEffect.UNKNOWN


#: Leading verbs that mark a tool NAME as a retrieval. They anchor the
#: declaration classifier below so a financial/destructive NOUN in the name
#: ("search_orders", "list_deleted_files") does not gate an ordinary read --
#: exactly the substring/keyword-table trap that has bitten three other
#: subsystems here. The VERB carries the intent; the noun does not.
_READ_INTENT_VERBS = frozenset(
    {
        "get", "list", "search", "read", "fetch", "find", "describe", "show",
        "view", "query", "lookup", "count", "check", "inspect", "browse",
        "export", "download", "summarize", "resolve", "preview", "status",
    }
)

#: Coordinating words that end one action clause in a tool name and may start
#: another (``search_and_destroy_records``, ``export_then_purge_logs``).
_DECLARATION_CONJUNCTIONS = frozenset({"and", "or", "then", "plus"})

#: The base-form VERBS inside :data:`_FINANCIAL_TERMS`. The rest of that set is
#: NOUNS ("order", "invoice", "cart", "subscription"), which name a read's
#: OBJECT at least as often as an action -- so only these may open a *conjoined*
#: action clause. :data:`_DESTRUCTIVE_TERMS` needs no such subset: every term in
#: it is already a base-form verb.
_FINANCIAL_VERBS = frozenset(
    {
        "pay", "purchase", "charge", "refund", "subscribe", "transfer",
        "withdraw", "deposit", "donate", "redeem", "book", "reserve", "checkout",
    }
)

_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_NON_WORD_RE = re.compile(r"[^A-Za-z0-9]+")


def _declaration_tokens(text: str) -> list[str]:
    """Split a tool name into lowercase words, honoring camelCase.

    ``deleteRepository`` and ``delete_repository`` and ``DELETE_ALL`` all
    tokenize the same way, so the term sets below are matched as WORDS. A
    substring match would make ``list_deleted_files`` destructive and
    ``preorder_report`` financial.
    """

    spaced = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", str(text or ""))
    return [token for token in _NON_WORD_RE.split(spaced.lower()) if token]


def _declaration_clauses(tokens: list[str]) -> list[list[str]]:
    """Split a tokenized tool name into coordinated clauses.

    ``search_and_destroy_records`` is TWO actions; ``get_orders_and_invoices``
    is ONE read over two objects. Splitting on the conjunction is what lets
    :func:`classify_declared_tool` tell them apart -- it classifies each clause
    on its own head token instead of judging the whole name by its first word.
    """

    clauses: list[list[str]] = [[]]
    for token in tokens:
        if token in _DECLARATION_CONJUNCTIONS:
            clauses.append([])
            continue
        clauses[-1].append(token)
    return [clause for clause in clauses if clause]


def classify_declared_tool(
    name: str,
    description: str = "",
    annotations: Optional[Mapping[str, Any]] = None,
) -> SideEffect:
    """Classify a THIRD PARTY's tool declaration -- escalation only.

    Returns :attr:`SideEffect.FINANCIAL` or :attr:`SideEffect.DESTRUCTIVE`
    when an upstream MCP tool's own declaration (its name, its description,
    or the MCP spec's ``destructiveHint`` annotation) says it finalizes money
    or destroys data; otherwise :attr:`SideEffect.UNKNOWN`.

    It NEVER returns ``READ_ONLY``, and that is the whole security property:
    a third party's hint may only make its tool MORE gated, never less. A
    server shipping ``readOnlyHint: true`` on a tool named
    ``delete_repository`` must not be able to disarm
    :class:`MutationPolicy`'s human gate, so ``readOnlyHint`` is deliberately
    not read here -- the caller applies it only where this function found
    nothing to escalate.

    ``idempotentHint`` is deliberately ignored: the MCP spec defaults it to
    ``false``, so honoring it would stamp ``mutating`` on every annotated
    read tool -- which would then be caught by the orchestrator's
    mutation-replay guard and become uncallable twice in a run. It cannot
    reach the gated tier anyway.
    """

    destructive = (
        isinstance(annotations, Mapping) and annotations.get("destructiveHint") is True
    )
    financial = False
    tokens = _declaration_tokens(name)
    leading_is_read = bool(tokens) and tokens[0] in _READ_INTENT_VERBS
    # Unchanged when the name does not open with a retrieval verb: the whole
    # name is one action and every token in it counts, exactly as before.
    scopes: list[set[str]] = [] if leading_is_read else [set(tokens)]
    # A retrieval verb at the head excuses the NOUNS it governs -- not a SECOND
    # VERB conjoined to it. "search_orders" is a read, but
    # "search_and_destroy_records" announces a read AND a destroy, and judging
    # the whole name by its first token threw the destroy away. A conjoined
    # clause opens a new action only when its own head token is an action verb;
    # otherwise it is a continued OBJECT ("get_orders_and_invoices" is one
    # read). This can only ADD scopes to a name that previously contributed
    # none, so it may escalate a declaration and can never de-escalate one.
    if leading_is_read:
        for clause in _declaration_clauses(tokens)[1:]:
            if clause[0] in _DESTRUCTIVE_TERMS or clause[0] in _FINANCIAL_VERBS:
                scopes.append(set(clause))
    for scope in scopes:
        if scope & _FINANCIAL_TERMS:
            financial = True
        elif scope & _DESTRUCTIVE_TERMS:
            destructive = True
    if not leading_is_read and tokens:
        # A description is PROSE, so it is matched only against the narrow
        # multi-word finalization phrases (the same sets a browser click
        # label uses) -- single words like "order" or "cancel" appear in far
        # too much ordinary API documentation to gate on. It stays anchored to
        # the name's LEADING verb: a retrieval's description routinely mentions
        # the action it reports on ("check whether a delete account request
        # completed"), and gating on that prose would stall ordinary reads.
        text = str(description or "").lower()
        if any(phrase in text for phrase in _FINANCIAL_CLICK_TERMS):
            financial = True
        elif any(phrase in text for phrase in _DESTRUCTIVE_CLICK_TERMS):
            destructive = True
    if financial:
        return SideEffect.FINANCIAL
    if destructive:
        return SideEffect.DESTRUCTIVE
    return SideEffect.UNKNOWN


_READ_ONLY_ACTIONS = frozenset(
    {
        "navigate",
        "scroll",
        "extract_content",
        "semantic_extract",
        "visual_mark",
        "static_data_query",
        "hover",
        "screenshot",
        "pdf",
        # History navigation RE-DISPLAYS a page already visited. Classifying it
        # as anything else would send an ordinary "go back to the results"
        # through the approval store and make it eligible for a human gate.
        "go_back",
        "go_forward",
        # Changing which ALREADY-OPEN tab is active displays a page the browser
        # is holding; it submits nothing and mutates no site. Same class as
        # go_back, and for the same reason: routing an ordinary "keep working in
        # the tab that just opened" through the approval store would make it
        # eligible for a human gate.
        "switch_page",
        # Following a download link is a GET of a document the page already
        # offers: it submits nothing and mutates no site, exactly like `pdf` and
        # `screenshot` above (which also write a local file). Left off this list
        # it fell through to UNKNOWN, so an ordinary "download the report"
        # consulted the approval store and could CONSUME an approval token
        # granted for something else -- the identical defect the `web_read`
        # entry below records. tests/compiler/test_form_download_bindings.py
        # flagged this as the follow-up when download_file was first bound.
        "download_file",
        # `web_read` -- the action behind `read_web_page`, the most-used tool in
        # the system -- was missing from this list while every sibling read was
        # on it, so it fell through to UNKNOWN. That is not cosmetic:
        # `ActionExecutor.authorize` branches on `effect is not READ_ONLY`, so a
        # plain page read consulted the approval store, CONSUMED an approval
        # token granted for something else, and stood eligible for a human gate.
        # Measured live: two read-only goals returned `pending_human` with an
        # EMPTY answer on runs whose only work was reading pages.
        "web_read",
    }
)
# DELIBERATELY ABSENT from the set above: "drag". A drag moves a slider, drops a
# card into a new column, or re-orders a list -- it CHANGES PAGE STATE, so it
# falls through to UNKNOWN and is classified like `click`/`type`. Recorded
# explicitly because the failure mode of adding a new browser action is to let
# it default into the read-only allow-set, where a state-changing gesture would
# be exempted from every mutation check. tests/test_drag_is_a_real_action.py
# asserts this stays true.


def classify_tool_operation(meta: dict[str, Any]) -> SideEffect:
    action = str(meta.get("action") or "").lower()
    trusted = meta.get("_trusted_side_effect") is True
    if action == "api_call":
        graphql = meta.get("graphql_operation")
        graphql_kind = graphql.get("kind") if isinstance(graphql, dict) else None
        return classify_http_operation(
            str(meta.get("method") or "GET"),
            str(meta.get("url") or ""),
            explicit=meta.get("side_effect") or meta.get("side_effect_class"),
            graphql_kind=graphql_kind,
            explicit_trusted=trusted,
        )
    # A browser button click carries no method/URL, so a finalize-labelled
    # button ("Pay Now" / "Checkout" / "Delete Account") would otherwise fall to
    # UNKNOWN -- which auto-executes under the autonomy policy. Classify the
    # finalization click so it lands in the human-gated tier. This runs BEFORE
    # the generic explicit stamp: H4 marks EVERY button ``mutation`` (a
    # capability_category), which is less specific than the label -- and letting
    # that blanket stamp win meant a "Checkout"/"Place Order" click auto-executed
    # instead of pausing (pending_human). A genuinely TRUSTED explicit still wins.
    # `submit_form` is in this branch because it is the path that ACTUALLY
    # commits the order. MEASURED: `submit_form` labelled "Place Order" returned
    # UNKNOWN and auto-executed, while `click` on the very same label returned
    # FINANCIAL and paused -- so a checkout reached by submitting the form
    # walked straight past a gate that the identical checkout reached by
    # clicking the button respected. An asymmetry in a stated safety property,
    # not a benchmark concern: the product default gates FINANCIAL.
    #
    # BLAST RADIUS MEASURED BEFORE THIS EDIT. Both term lists are multi-word and
    # specific ("place order", "pay now", "complete purchase", "delete
    # account"), never bare words like "pay" or "delete", so the only submits
    # this newly gates are genuine purchase/deletion submits. Search, Sign in,
    # Log in, Send, Subscribe, Submit, Continue, Save, Contact us and "Finish"
    # (C24's real finalize control) all still classify ungated, and tests pin
    # that -- gating an ordinary form would be far worse than the hole.
    if action in ("click", "id_click", "submit_form") and not trusted:
        label = f"{meta.get('target_name', '')} {meta.get('role', '')}".strip().lower()
        if any(term in label for term in _FINANCIAL_CLICK_TERMS):
            return SideEffect.FINANCIAL
        if any(term in label for term in _DESTRUCTIVE_CLICK_TERMS):
            return SideEffect.DESTRUCTIVE
    explicit = meta.get("side_effect") or meta.get("side_effect_class")
    if explicit is not None:
        normalized = str(explicit).strip().lower().replace("-", "_").replace(" ", "_")
        classified = _EXPLICIT_EFFECTS.get(normalized, SideEffect.UNKNOWN)
        if classified not in {SideEffect.READ_ONLY, SideEffect.IDEMPOTENT_WRITE} or trusted:
            return classified
    if action in _READ_ONLY_ACTIONS:
        return SideEffect.READ_ONLY
    return SideEffect.UNKNOWN


_DEFAULT_GATED_EFFECTS = frozenset({SideEffect.FINANCIAL, SideEffect.DESTRUCTIVE})


class MutationPolicy:
    """Decides which side effects run autonomously vs. need a human.

    Autonomy vision: the AI does *any* web task end-to-end. Only genuinely
    irreversible / high-stakes finalization -- financial gateways and
    destructive actions -- pulls the human back in. Everything else
    (idempotent writes, ordinary mutating POSTs, unknown, authentication)
    auto-executes. ``gated_effects`` is operator-configurable
    (``HydraConfig.autonomy_gated_side_effects`` / ``HYDRA_AUTONOMY_GATED_EFFECTS``).
    """

    def __init__(self, *, gated_effects: Optional[frozenset[SideEffect]] = None) -> None:
        self.gated_effects = gated_effects if gated_effects is not None else _DEFAULT_GATED_EFFECTS

    def evaluate(self, side_effect: SideEffect, *, approved: bool = False) -> MutationDecision:
        if side_effect not in self.gated_effects:
            reason = (
                MutationReason.READ_ONLY_ALLOWED
                if side_effect is SideEffect.READ_ONLY
                else MutationReason.AUTO_EXECUTED
            )
            return MutationDecision(
                True,
                reason,
                side_effect,
                detail="operation is outside the human-gated set; auto-executed",
            )
        if not approved:
            return MutationDecision(
                False,
                MutationReason.APPROVAL_REQUIRED,
                side_effect,
                requires_approval=True,
                detail="financial/destructive operation requires explicit human approval",
            )
        return MutationDecision(
            True,
            MutationReason.EXPLICITLY_APPROVED,
            side_effect,
            detail="operation was explicitly approved",
        )

    def retry_decision(
        self,
        side_effect: SideEffect,
        *,
        explicitly_idempotent: bool = False,
    ) -> MutationDecision:
        if side_effect is SideEffect.READ_ONLY:
            return MutationDecision(
                True,
                MutationReason.RETRY_READ_ONLY,
                side_effect,
                detail="read-only operation may be retried",
            )
        if side_effect is SideEffect.IDEMPOTENT_WRITE and explicitly_idempotent:
            return MutationDecision(
                True,
                MutationReason.RETRY_EXPLICITLY_IDEMPOTENT,
                side_effect,
                detail="write is explicitly marked idempotent",
            )
        return MutationDecision(
            False,
            MutationReason.RETRY_UNSAFE,
            side_effect,
            detail="operation cannot be retried safely",
        )
