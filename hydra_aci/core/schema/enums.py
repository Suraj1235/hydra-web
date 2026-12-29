"""Every enumeration of the schema, defined once (§17.4.3, "one enumeration").

Why one module: the first Hydra's loop wrote ``completed`` while its verifier
accepted only ``success``. A word one part writes and another cannot read must
not exist. Wire values are lower snake case, as the doc's JSON result shows.
"""

from __future__ import annotations

from enum import StrEnum


class Kind(StrEnum):
    READ = "read"
    ACT = "act"
    WORKFLOW = "workflow"


class Rung(StrEnum):
    """The interface ladder (§12); L4 is highest."""

    L4 = "L4"  # published interfaces
    L3 = "L3"  # site requests and state
    L2 = "L2"  # components
    L1 = "L1"  # page structure
    L0 = "L0"  # pixels

    @property
    def level(self) -> int:
        return int(self.value[1])


class Source(StrEnum):
    OPENAPI = "openapi"
    GRAPHQL = "graphql"
    MCP = "mcp"
    WEBMCP = "webmcp"
    UCP = "ucp"
    A2A = "a2a"
    OBSERVED_REQUEST = "observed_request"
    EMBEDDED_DATA = "embedded_data"
    COMPONENT = "component"
    DOM = "dom"
    FORM = "form"
    SITEMAP = "sitemap"
    FEED = "feed"
    FILE = "file"
    WORKFLOW = "workflow"
    REPLAY = "replay"

    @property
    def is_published(self) -> bool:
        """True for interfaces the site itself declares (§11.10 "Discovery")."""

        return self in {Source.OPENAPI, Source.GRAPHQL, Source.MCP, Source.WEBMCP, Source.UCP, Source.A2A}


class SideEffect(StrEnum):
    """What a step changes, ordered from least to most strict (§11.2, BUILD).

    Compare with :meth:`rank` or :func:`stricter`, never by string order.
    """

    NONE = "none"
    READ = "read"
    REVERSIBLE = "reversible"
    SEND = "send"
    IDENTITY = "identity"
    FINANCIAL = "financial"
    DESTRUCTIVE = "destructive"

    @property
    def rank(self) -> int:
        return list(SideEffect).index(self)

    @property
    def is_write(self) -> bool:
        return self.rank >= SideEffect.REVERSIBLE.rank


def stricter(*effects: SideEffect) -> SideEffect:
    """The strictest class: "the stricter class wins, always" (§11.10.2)."""

    return max(effects, key=lambda e: e.rank)


class SourcePolicy(StrEnum):
    """Where a parameter's value may come from. No policy allows inventing one."""

    GOAL = "goal"
    PAGE_OPTION = "page_option"
    PERSON_SAVED = "person_saved"
    PERSON_ASK = "person_ask"
    MODEL_CHOICE = "model_choice"
    CALLER = "caller"


class IdentityMode(StrEnum):
    AGENT = "agent"
    PERSON_SESSION = "person_session"


class AuthRequirement(StrEnum):
    NONE = "none"
    SESSION = "session"
    API_KEY = "api_key"
    OAUTH = "oauth"
    PERSON = "person"


class Trust(StrEnum):
    PUBLISHED = "published"
    ADMITTED = "admitted"
    LEARNED = "learned"
    UNTRUSTED = "untrusted"


class Availability(StrEnum):
    AVAILABLE = "available"
    AUTH_REQUIRED = "auth_required"
    STALE = "stale"
    UNAVAILABLE = "unavailable"
    RETIRED = "retired"


class Verb(StrEnum):
    """The human face's ten verbs, plus four used only inside pattern drivers."""

    OPEN = "open"
    FIND = "find"
    CLICK = "click"
    TYPE = "type"
    CHOOSE = "choose"
    SCROLL = "scroll"
    READ = "read"
    WAIT = "wait"
    BACK = "back"
    UPLOAD = "upload"
    HOVER = "hover"
    DRAG = "drag"
    SWIPE = "swipe"
    LONG_PRESS = "long_press"

    @property
    def driver_only(self) -> bool:
        return self in {Verb.HOVER, Verb.DRAG, Verb.SWIPE, Verb.LONG_PRESS}


class Method(StrEnum):
    GET = "GET"
    HEAD = "HEAD"
    OPTIONS = "OPTIONS"
    POST = "POST"
    PUT = "PUT"
    PATCH = "PATCH"
    DELETE = "DELETE"

    @property
    def is_safe(self) -> bool:
        return self in {Method.GET, Method.HEAD, Method.OPTIONS}


class FormFactor(StrEnum):
    NARROW = "narrow"  # viewport under 600 CSS px
    MEDIUM = "medium"  # 600 to 1,023
    WIDE = "wide"  # 1,024 and up

    @classmethod
    def for_width(cls, css_px: float) -> FormFactor:
        if css_px < 600:
            return cls.NARROW
        return cls.MEDIUM if css_px < 1024 else cls.WIDE


class DisclosureClass(StrEnum):
    """What an outside caller may see of a personal read (§20.5.6)."""

    STATUS = "status"  # a state, a date, a count, a total
    IDENTIFYING = "identifying"  # address, phone, payment method, government number
    CONTENT = "content"  # order lines, message bodies, document text


class Strength(StrEnum):
    EXACT = "exact"
    WEAK = "weak"


class Verdict(StrEnum):
    """A step check has three results (§14.5.1); unsure is never passed."""

    PASSED = "passed"
    FAILED = "failed"
    UNSURE = "unsure"

    @classmethod
    def combine(cls, verdicts: list[Verdict]) -> Verdict:
        """All passed -> passed; any failed -> failed; otherwise (or empty) unsure."""

        if cls.FAILED in verdicts:
            return cls.FAILED
        if verdicts and all(v == cls.PASSED for v in verdicts):
            return cls.PASSED
        return cls.UNSURE


class NodeStatus(StrEnum):
    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    WAITING = "waiting"  # a lease, rate limit or network
    PAUSED = "paused"  # a pause point or the person
    DONE = "done"
    PARTIAL = "partial"
    UNSURE = "unsure"
    BLOCKED = "blocked"
    FAILED = "failed"

    @property
    def terminal(self) -> bool:
        return self in {NodeStatus.DONE, NodeStatus.PARTIAL, NodeStatus.UNSURE, NodeStatus.BLOCKED, NodeStatus.FAILED}


class Loop(StrEnum):
    """The seven loops of §13.3; every node is in exactly one (SPN-16)."""

    PROBE = "probe"
    PROCEDURE = "procedure"
    EXPLORE = "explore"
    RESEARCH = "research"
    NEGOTIATE = "negotiate"
    REPAIR = "repair"
    BUILD = "build"


class RunStatus(StrEnum):
    VERIFIED = "verified"
    PARTIAL = "partial"
    UNSURE = "unsure"
    NEEDS_AUTH = "needs_auth"
    NEEDS_CLARIFICATION = "needs_clarification"
    NEEDS_CONFIRMATION = "needs_confirmation"
    BLOCKED = "blocked"
    FAILED = "failed"


class PauseKind(StrEnum):
    """The six pause points (§16.4, Table 43)."""

    FINANCIAL = "financial"
    DESTRUCTIVE = "destructive"
    SEND = "send"
    IDENTITY = "identity"
    SECRET = "secret"
    UNVALIDATED_ACT = "unvalidated_act"

    @classmethod
    def for_side_effect(cls, effect: SideEffect) -> PauseKind | None:
        """The pause every write of this class takes; None for other classes."""

        return {
            SideEffect.FINANCIAL: cls.FINANCIAL,
            SideEffect.DESTRUCTIVE: cls.DESTRUCTIVE,
            SideEffect.SEND: cls.SEND,
            SideEffect.IDENTITY: cls.IDENTITY,
        }.get(effect)


class PauseReason(StrEnum):
    """Why a run stops for the person: a pause point, a value, sign-in or a check."""

    FINANCIAL = "financial"
    DESTRUCTIVE = "destructive"
    SEND = "send"
    IDENTITY = "identity"
    SECRET = "secret"
    UNVALIDATED_ACT = "unvalidated_act"
    CLARIFICATION = "clarification"
    AUTHENTICATION = "authentication"
    HUMAN_CHECK = "human_check"
    ADMISSION = "admission"  # our addition: admit a found MCP server (§12.1.3)

    @property
    def run_status(self) -> RunStatus:
        if self is PauseReason.CLARIFICATION:
            return RunStatus.NEEDS_CLARIFICATION
        if self in {PauseReason.AUTHENTICATION, PauseReason.HUMAN_CHECK}:
            return RunStatus.NEEDS_AUTH
        return RunStatus.NEEDS_CONFIRMATION


class FailureClass(StrEnum):
    """The closed set of step failures (§14.10.1)."""

    OBSTRUCTION = "obstruction"
    WRONG_STATE = "wrong_state"
    REJECTION = "rejection"
    SILENT_NON_EFFECT = "silent_non_effect"
    LOSS = "loss"
    PARTIAL_COMPLETION = "partial_completion"
    WALL_OR_RATE_LIMIT = "wall_or_rate_limit"
    GOAL_UNMET = "goal_unmet"
    UNKNOWN = "unknown"


class WallKind(StrEnum):
    RATE_LIMIT = "rate_limit"
    INTERACTIVE_CHECK = "interactive_check"
    REFUSAL = "refusal"
    SIGN_IN = "sign_in"
    OTHER = "other"


class Route(StrEnum):
    """Access routes (§16.8.2), in the doc's numbering, plus the public archive."""

    PUBLISHED = "published"  # 1
    PERSON_BROWSER = "person_browser"  # 2
    HYDRA_BROWSER = "hydra_browser"  # 3
    SIGNED_IDENTITY = "signed_identity"  # 4
    PRICED = "priced"  # 5
    CONFIGURED = "configured"  # 6
    SUSPEND = "suspend"  # 7
    ALTERNATE_ENTRY = "alternate_entry"
    ARCHIVE = "archive"


class PageState(StrEnum):
    LOADED = "loaded"
    LOADING = "loading"
    ANIMATING = "animating"
    CHANGING = "changing"
    OVERLAY = "overlay"
    ERROR = "error"
    WALL = "wall"
    LOGIN = "login"
    DONE = "done"

    @property
    def settled(self) -> bool:
        """Never act on a page classified as not settled (§14.2)."""

        return self in {PageState.LOADED, PageState.DONE}


class FreshnessClass(StrEnum):
    """Table 80 (§15.8). ``price`` and ``schedule`` match the doc's JSON example."""

    LIVE_INVENTORY = "live_inventory"
    PRICE = "price"
    BALANCE_STATUS = "balance_status"
    SCHEDULE = "schedule"
    SLOW_RECORD = "slow_record"
    RARE_RECORD = "rare_record"
    WRITE_BOUND = "write_bound"


class ComponentKind(StrEnum):
    DATE_PICKER = "date_picker"
    DATE_RANGE = "date_range"
    SELECT = "select"
    COMBOBOX = "combobox"
    TYPEAHEAD = "typeahead"
    SLIDER = "slider"
    TABLE = "table"
    TREE = "tree"
    ACCORDION = "accordion"
    TABS = "tabs"
    PAGINATION = "pagination"
    LIST = "list"
    CHECKBOX_GROUP = "checkbox_group"
    RADIO_GROUP = "radio_group"
    CHIPS = "chips"
    CAROUSEL = "carousel"


class ComponentOp(StrEnum):
    SET = "set"
    CHOOSE = "choose"
    SORT = "sort"
    FILTER = "filter"
    EXPAND = "expand"
    COLLAPSE = "collapse"
    SELECT = "select"
    GO = "go"


class Transport(StrEnum):
    """How a UCP capability is called."""

    REST = "rest"
    MCP = "mcp"
    A2A = "a2a"


class OperationVerb(StrEnum):
    """The fixed verbs of the operation key (§11.10.1)."""

    SEARCH = "search"
    LIST = "list"
    GET = "get"
    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"
    SUBMIT = "submit"
    HOLD = "hold"
    CANCEL = "cancel"
