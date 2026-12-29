"""Bindings, human-face steps and layouts (§11.3, §11.3.1).

Why: a binding tells the executor how to run a capability without asking a
model. Tagged unions use ``type`` as the discriminator because the doc's
component binding already has a ``kind`` field.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import AfterValidator, AliasChoices, Field, StringConstraints, model_validator

from . import constants
from .base import FrozenDict, Id, Identifier, JsonObject, JsonValue, NonEmpty, SchemaModel, Text, iter_strings
from .elements import ElementDescriptor
from .enums import ComponentKind, ComponentOp, FormFactor, Method, Transport, Verb
from .identity import Origin
from .paths import JsonPath, parse_json_path, template_placeholders
from .refs import ArgValue, ValueRef


def _http_url(value: str) -> str:
    authority = value.split("://", 1)[-1]
    authority = authority[: min((i for i in (authority.find(c) for c in "/?#") if i >= 0), default=len(authority))]
    if "{" in authority:  # a filled value must never choose the host that receives data
        raise ValueError("a URL template cannot take its scheme, host or port from a value")
    parts = urlsplit(value.replace("{", "").replace("}", ""))
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"an absolute http(s) URL is required: {value[:120]!r}")
    if parts.username or parts.password:
        raise ValueError("URLs must not carry credentials")
    return value


HttpUrl = Annotated[str, StringConstraints(max_length=8192), AfterValidator(_http_url)]
UrlTemplate = HttpUrl
"""An absolute http(s) URL with ``{name}`` placeholders."""

_TRANSPORT_HEADERS = frozenset({"host", "content-length", "transfer-encoding", "connection", "proxy-authorization"})


def _headers(value: dict[str, str]) -> FrozenDict:
    for name, text in value.items():
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name) or name.lower() in _TRANSPORT_HEADERS:
            raise ValueError(f"header {name!r} is set by the transport or is not a header name")
        if any(c in text for c in "\r\n\0"):
            raise ValueError(f"header {name!r} holds a line break")
    return FrozenDict(value)


HeaderTemplate = Annotated[dict[str, str], AfterValidator(_headers)]
VarMap = JsonObject
ArgMap = Annotated[dict[str, ArgValue], AfterValidator(FrozenDict)]
McpServerId = Id


class HumanStep(SchemaModel):
    """One verb of the human face over an element (§12.4)."""

    verb: Verb
    target: ElementDescriptor | None = None
    value: ValueRef | None = None

    @model_validator(mode="after")
    def _has_operands(self) -> HumanStep:
        if self.verb in {Verb.CLICK, Verb.TYPE, Verb.CHOOSE, Verb.UPLOAD} and self.target is None:
            raise ValueError(f"{self.verb} needs a target element")
        if self.verb in {Verb.TYPE, Verb.CHOOSE, Verb.UPLOAD} and self.value is None:
            raise ValueError(f"{self.verb} needs a value reference")
        return self


class BodyTemplate(SchemaModel):
    content_type: NonEmpty = "application/json"
    template: JsonValue = None


class Pagination(SchemaModel):
    """Only server-declared links or cursors (or a validated paging parameter)."""

    style: Literal["link_header", "next_url", "cursor", "page_param"]
    next_path: JsonPath | None = None
    cursor_param: NonEmpty | None = None
    items_path: JsonPath | None = None
    max_pages: Annotated[int, Field(ge=1, le=constants.PAGINATION_MAX_PAGES)] = constants.PAGINATION_DEFAULT_PAGES

    @model_validator(mode="after")
    def _style_operands(self) -> Pagination:
        if self.style in ("next_url", "cursor") and self.next_path is None:
            raise ValueError(f"{self.style} pagination needs next_path")
        if self.style in ("cursor", "page_param") and self.cursor_param is None:
            raise ValueError(f"{self.style} pagination needs cursor_param")
        return self


class DerivedValue(SchemaModel):
    """A template slot filled at run time and never stored (our addition).

    Why: learned requests need CSRF tokens, public search keys and ids from an
    earlier response (§15.2: the place search before the availability query).
    ``one_time`` values are refetched on every call.
    """

    name: Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][\w.]{0,63}$")]  # fills {name}
    origin: Literal["page_state", "meta", "hidden_input", "cookie", "storage", "response"]
    selector: NonEmpty  # JSON path, meta or input name, cookie or storage key
    request: HttpBinding | None = None  # the producing request for origin="response"
    one_time: bool = False

    @model_validator(mode="after")
    def _response_has_a_producer(self) -> DerivedValue:
        if (self.origin == "response") != (self.request is not None):
            raise ValueError("exactly a response-derived value names its producing request")
        if self.request is not None:
            if not self.request.method.is_safe:
                raise ValueError("a producing request must be a read (GET or HEAD)")
            parse_json_path(self.selector)
        return self


class McpBinding(SchemaModel):
    type: Literal["mcp"] = "mcp"
    server: McpServerId
    tool: NonEmpty


class WebMcpBinding(SchemaModel):
    type: Literal["webmcp"] = "webmcp"
    origin: Origin
    tool: NonEmpty
    declarative: bool = False


class HttpBinding(SchemaModel):
    """Published APIs (L4) and learned site requests (L3).

    Each ``{name}`` in the URL, headers or body names a parameter, a
    ``derived`` value or a vault handle (``{secret:...}``).
    """

    type: Literal["http"] = "http"
    method: Method
    url: UrlTemplate
    headers: HeaderTemplate = Field(default_factory=lambda: FrozenDict())
    body: BodyTemplate | None = None
    pagination: Pagination | None = None
    derived: tuple[DerivedValue, ...] = ()

    def placeholders(self) -> frozenset[str]:
        """Every slot this request and its producers need from parameters."""

        texts = [self.url, *self.headers.values()]
        if self.body is not None:
            texts += [text for _, text in iter_strings(self.body.template)]
        names = {n for text in texts for n in template_placeholders(text)}
        for value in self.derived:
            if value.request is not None:
                names |= value.request.placeholders()
        local = {value.name for value in self.derived}
        return frozenset(n for n in names - local if not n.startswith(("secret:", "vault:")))


class GraphQlBinding(SchemaModel):
    type: Literal["graphql"] = "graphql"
    endpoint: HttpUrl
    document: Text
    variables: VarMap = Field(default_factory=lambda: FrozenDict())
    headers: HeaderTemplate = Field(default_factory=lambda: FrozenDict())  # our addition (CSRF)
    derived: tuple[DerivedValue, ...] = ()

    def placeholders(self) -> frozenset[str]:
        texts = [*self.headers.values(), *(text for _, text in iter_strings(self.variables))]
        names = {n for text in texts for n in template_placeholders(text)}
        for value in self.derived:
            if value.request is not None:
                names |= value.request.placeholders()
        local = {value.name for value in self.derived}
        return frozenset(n for n in names - local if not n.startswith(("secret:", "vault:")))

    @property
    def is_mutation(self) -> bool:
        """A mutation never runs as a read (§12.1.4)."""

        lines = [ln.split("#", 1)[0] for ln in self.document.splitlines()]
        return any(ln.strip().startswith(("mutation", "subscription")) for ln in lines) or \
            "}mutation" in "".join(lines).replace(" ", "")


class UcpBinding(SchemaModel):
    type: Literal["ucp"] = "ucp"
    manifest: HttpUrl
    capability: NonEmpty
    transport: Transport = Transport.REST


class ComponentBinding(SchemaModel):
    """A recognised widget operated through its own state (L2)."""

    type: Literal["component"] = "component"
    element: ElementDescriptor
    kind: ComponentKind
    op: ComponentOp


class PageBinding(SchemaModel):
    """A sequence of human-face verbs (L1)."""

    type: Literal["page"] = "page"
    steps: Annotated[tuple[HumanStep, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _no_driver_gestures(self) -> PageBinding:
        if any(step.verb.driver_only for step in self.steps):
            raise ValueError("hover, drag, swipe and long press belong to pattern drivers only")
        return self


class CapabilityCall(SchemaModel):
    name: Identifier
    capability: Id
    args: ArgMap = Field(default_factory=lambda: FrozenDict())


class Edge(SchemaModel):
    """Feed fields of one call's output into another call's inputs."""

    source: Identifier = Field(validation_alias=AliasChoices("from", "source"), serialization_alias="from")
    target: Identifier = Field(validation_alias=AliasChoices("to", "target"), serialization_alias="to")
    inputs: Annotated[dict[str, JsonPath], AfterValidator(FrozenDict)]


class WorkflowBinding(SchemaModel):
    type: Literal["workflow"] = "workflow"
    nodes: Annotated[tuple[CapabilityCall, ...], Field(min_length=1)]
    edges: tuple[Edge, ...] = ()

    @model_validator(mode="after")
    def _acyclic(self) -> WorkflowBinding:
        names = [node.name for node in self.nodes]
        if len(names) != len(set(names)):
            raise ValueError("workflow node names must be unique")
        graph: dict[str, list[str]] = {name: [] for name in names}
        for edge in self.edges:
            if edge.source not in graph or edge.target not in graph:
                raise ValueError("workflow edge names an unknown node")
            graph[edge.source].append(edge.target)
        state: dict[str, int] = {}

        def visit(name: str) -> None:
            if state.get(name) == 1:
                raise ValueError("workflow edges form a cycle")
            if state.get(name) != 2:
                state[name] = 1
                for child in graph[name]:
                    visit(child)
                state[name] = 2

        for name in names:
            visit(name)
        return self


class StaticBinding(SchemaModel):
    type: Literal["static"] = "static"
    value: JsonValue


class FormBinding(SchemaModel):
    """A site's own POST form (§15.1.3, §14.7): read fresh, filled, sent once.

    ``page`` holds the form and ``action`` is the shape of its target; hidden
    fields and current values are read from the page when the write is prepared.
    ``review`` says the button leads to a review page whose form commits. With
    ``cart``, ``page`` is where an item is added and the order is checked out
    from the cart. ``readback`` are the pages that show what the send did.
    """

    type: Literal["form"] = "form"
    page: UrlTemplate
    action: UrlTemplate
    inputs: Annotated[dict[str, str], AfterValidator(FrozenDict)] = Field(default_factory=dict)  # param -> field
    review: bool = False
    cart: HttpUrl | None = None
    readback: tuple[UrlTemplate, ...] = ()
    record: Identifier = "reference"  # what the site calls what the send makes: "order_number"

    def placeholders(self) -> frozenset[str]:
        return frozenset(name for url in (self.page, self.action) for name in template_placeholders(url))


DerivedValue.model_rebuild()
HttpBinding.model_rebuild()
GraphQlBinding.model_rebuild()

Binding = Annotated[
    McpBinding | WebMcpBinding | HttpBinding | GraphQlBinding | UcpBinding
    | ComponentBinding | PageBinding | WorkflowBinding | StaticBinding | FormBinding,
    Field(discriminator="type"),
]


class VariantKey(SchemaModel):
    """The page's own signals: the serving host, a declared alternate, its landmarks."""

    host: NonEmpty
    alternate_of: NonEmpty | None = None
    landmarks: Annotated[tuple[str, ...], AfterValidator(lambda v: tuple(sorted(set(v))))] = ()


class Layout(SchemaModel):
    form_factor: FormFactor
    variant: VariantKey

    def same_page_as(self, other: Layout) -> bool:
        """The same host and landmarks share one binding (§11.3.1)."""

        return (self.variant.host, self.variant.landmarks) == (other.variant.host, other.variant.landmarks)


def binding_for_method(binding: Any) -> Method | None:
    """The HTTP method a request binding will use, if it has one."""

    if isinstance(binding, HttpBinding):
        return binding.method
    if isinstance(binding, GraphQlBinding):
        return Method.POST
    return None
