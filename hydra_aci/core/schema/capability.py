"""The capability descriptor, the one IR every source normalises into (§11.2).

Why one type: the decision layer, planner and executor never branch on where a
capability came from. Invariants the doc states are enforced here, so no path
can build a descriptor that hides a pause, holds a secret, disagrees with its
own key, or claims validation without anything to check.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import AfterValidator, AliasChoices, Field, model_validator

from . import constants
from .base import (FrozenDict, JsonObject, JsonValue, NonEmpty, SchemaModel, ShortText,
                   Timestamp, canonical_json, json_shape)
from .bindings import (Binding, ComponentBinding, FormBinding, GraphQlBinding, HttpBinding, HumanStep, Layout,
                       PageBinding, UcpBinding, WebMcpBinding, WorkflowBinding)
from .drift import DriftFingerprint
from .elements import ConditionKind, Condition, ElementDescriptor, Expectation, VecRef
from .enums import (AuthRequirement, Availability, DisclosureClass, FreshnessClass, IdentityMode, Kind,
                    Method, PauseKind, Rung, SideEffect, Source, SourcePolicy, Trust)
from .identity import Origin, SiteKey, origin_of
from .json_schema import JsonSchema
from .keys import CapabilityId, OperationClass, OperationKey, capability_id, command_name, input_signature
from .lifecycle import ALLOWED_USES, DescriptorState, Use, ValidationRecord
from .paths import JsonPath
from .refs import ParamRef
from .secrets import find_secrets, SecretValueError

__all__ = ["Capability", "Param", "FieldRef", "OutputSchema", "GuidedStep", "LayoutBinding",
           "AlternateBinding", "PausePoint", "CostEstimate", "Provenance", "ChangeEntry", "Alias",
           "RedactionRules", "Scale", "FieldClass", "LangPolicy", "TokenPos", "Encoding",
           "UrlToken", "QueryParam", "BodyPath", "ElementRef", "McpArg"]


class TokenPos(SchemaModel):
    """Where in a URL a value sits."""

    part: Literal["path", "host", "fragment"] = "path"
    index: Annotated[int, Field(ge=0)]


class Encoding(SchemaModel):
    """How a value is written on the wire (dates, scaled numbers, option codes)."""

    kind: Literal["raw", "date", "number", "bool", "enum"] = "raw"
    format: ShortText | None = None  # e.g. "%d-%m-%Y", "epoch_s"
    scale: float | None = None  # wire = value * scale
    values: Annotated[dict[str, str], AfterValidator(FrozenDict)] = Field(  # shown option -> wire code
        default_factory=lambda: FrozenDict())


class UrlToken(SchemaModel):
    type: Literal["url_token"] = "url_token"
    position: TokenPos
    encoding: Encoding = Field(default_factory=lambda: Encoding())


class QueryParam(SchemaModel):
    type: Literal["query_param"] = "query_param"
    key: NonEmpty
    encoding: Encoding = Field(default_factory=lambda: Encoding())


class BodyPath(SchemaModel):
    type: Literal["body_path"] = "body_path"
    path: JsonPath


class ElementRef(SchemaModel):
    """``FieldRef::Element``: a page field."""

    type: Literal["element"] = "element"
    descriptor: ElementDescriptor


class McpArg(SchemaModel):
    type: Literal["mcp_arg"] = "mcp_arg"
    name: NonEmpty


FieldRef = Annotated[UrlToken | QueryParam | BodyPath | ElementRef | McpArg, Field(discriminator="type")]


class LangPolicy(SchemaModel):
    """The language a text parameter must be filled in (§11.2.1)."""

    type: Literal["fixed", "follow_page", "follow_goal"]
    tag: Annotated[str, Field(pattern=r"^[A-Za-z]{2,8}(-[A-Za-z0-9]{1,8})*$")] | None = None  # BCP 47

    @model_validator(mode="after")
    def _fixed_needs_tag(self) -> LangPolicy:
        if (self.type == "fixed") != (self.tag is not None):
            raise ValueError("exactly the fixed policy carries a language tag")
        return self


class Param(SchemaModel):
    name: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[^\s]+$")]
    ty: JsonSchema  # type, enum, format, bounds
    description: ShortText = ""
    required: bool = False
    maps_to: tuple[FieldRef, ...] = ()
    source_policy: SourcePolicy
    example: JsonValue = None
    language: LangPolicy | None = None


class Scale(SchemaModel):
    """A raw value is shown as ``raw / factor`` (cents shown as currency: 100)."""

    factor: Annotated[float, Field(gt=0)]
    unit: ShortText | None = None


class FieldClass(SchemaModel):
    """Per output field: freshness class (§15.8) and disclosure class (§20.5.6).

    A field with no disclosure class is withheld from outside callers.
    """

    path: JsonPath
    freshness: FreshnessClass
    disclosure: DisclosureClass | None = None


class OutputSchema(SchemaModel):
    schema_: JsonSchema = Field(default_factory=lambda: FrozenDict(),
                                validation_alias=AliasChoices("schema", "schema_"), serialization_alias="schema")
    source_paths: tuple[JsonPath, ...] = ()
    scale: Scale | None = None
    classes: tuple[FieldClass, ...] = ()


class GuidedStep(SchemaModel):
    """Plain language plus an exact expectation, so a weak model can follow (§11.4)."""

    say: NonEmpty
    capability: CapabilityId | None = None
    human: HumanStep | None = None
    observe: bool = False  # the next choice depends on the page
    expect: Expectation = Field(default_factory=lambda: Expectation())

    @model_validator(mode="after")
    def _does_something(self) -> GuidedStep:
        if self.capability is not None and self.human is not None:
            raise ValueError("a guided step calls a capability or acts, not both")
        if self.capability is None and self.human is None and not self.observe:
            raise ValueError("a guided step needs a capability, a human step or observe")
        if self.human is not None and self.human.verb.driver_only:
            raise ValueError("driver gestures are not guided steps")
        return self


class PausePoint(SchemaModel):
    """Which step pauses for the person; ``step=None`` means before the commit."""

    kind: PauseKind
    step: Annotated[int, Field(ge=0)] | None = None


class CostEstimate(SchemaModel):
    """Expected cost of one run (our definition of the doc's ``CostEstimate``)."""

    latency_ms: Annotated[int, Field(ge=0)] = 0
    bytes: Annotated[int, Field(ge=0)] = 0
    model_calls: Annotated[int, Field(ge=0)] = 0
    requests: Annotated[int, Field(ge=0)] = 1


class ChangeEntry(SchemaModel):
    """One line of the changelog and descriptor history (§11.10.2, §11.10.5)."""

    kind: Literal["version", "merge", "alias", "mapping", "repair", "conflict", "migration", "import"]
    reason: ShortText
    at: Timestamp | None = None
    detail: JsonObject = None


class Alias(SchemaModel):
    """A deprecated name or parameter still accepted for 90 days (§11.10.5)."""

    kind: Literal["name", "param", "tool"]
    old: NonEmpty
    new: NonEmpty | None = None
    expires: Timestamp


class Provenance(SchemaModel):
    """Where a descriptor came from and how it changed (our definition)."""

    discovered_by: Source
    discovered_at: Timestamp | None = None
    interface: ShortText | None = None  # spec URL, server id, page
    signer: ShortText | None = None
    origins: tuple[Origin, ...] = ()  # origins the validated trace touched (origin lock)
    migrated_from: ShortText | None = None
    aliases: tuple[Alias, ...] = ()
    history: tuple[ChangeEntry, ...] = ()


class RedactionRules(SchemaModel):
    """What to hide when a call or its result is logged (our definition)."""

    sensitive_params: tuple[str, ...] = ()
    redact_result_keys: tuple[str, ...] = ("authorization", "cookie", "set_cookie", "access_token",
                                           "refresh_token", "password", "api_key", "secret")


class LayoutBinding(SchemaModel):
    """An L2 or L1 binding for one layout, validated and drift-checked alone (§11.3.1)."""

    layout: Layout
    binding: Binding
    validation: ValidationRecord = Field(default_factory=lambda: ValidationRecord())
    drift: DriftFingerprint = Field(default_factory=lambda: DriftFingerprint())

    @model_validator(mode="after")
    def _component_or_page(self) -> LayoutBinding:
        if not isinstance(self.binding, (ComponentBinding, PageBinding)):
            raise ValueError("a layout binding is a component or page binding")
        return self


class AlternateBinding(SchemaModel):
    """A second request binding under the same key (our addition).

    Why: §11.3.1 says a mobile site's different request "is a second L3 binding
    under the same operation key", and a merge keeps what the learned side knows
    (§11.10.2), but the struct has one ``binding`` slot.
    """

    binding: Binding
    rung: Rung
    source: Source
    layout: Layout | None = None
    validation: ValidationRecord = Field(default_factory=lambda: ValidationRecord())
    drift: DriftFingerprint = Field(default_factory=lambda: DriftFingerprint())

    @model_validator(mode="after")
    def _request_binding(self) -> AlternateBinding:
        if isinstance(self.binding, (ComponentBinding, PageBinding)):
            raise ValueError("page and component bindings belong in layouts")
        return self


def _param_refs(steps: tuple[GuidedStep, ...], bindings: list[Any]) -> set[str]:
    humans = [s.human for s in steps if s.human is not None]
    for binding in bindings:
        if isinstance(binding, PageBinding):
            humans.extend(binding.steps)
    return {h.value.name for h in humans if isinstance(h.value, ParamRef)}


class Capability(SchemaModel):
    """§11.2 ``Capability``. Field names are the doc's."""

    schema_version: Literal["3.0.0"] = "3.0.0"
    id: CapabilityId
    op_key: OperationKey
    op_class: OperationClass
    fingerprint: VecRef | None = None  # meaning-vector id (SemanticFingerprint)
    site: SiteKey
    namespace: Annotated[str, Field(max_length=256)] = ""
    name: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[^\x00-\x1f]+$")]
    description: ShortText
    intent_tags: tuple[ShortText, ...] = ()
    kind: Kind
    rung: Rung
    source: Source
    params: tuple[Param, ...] = ()
    output: OutputSchema = Field(default_factory=lambda: OutputSchema())
    # Doc: mandatory. Optional here because L2/L1 commands bind per layout and a
    # migrated record may never have held one; validated states require one.
    binding: Binding | None = None
    layouts: tuple[LayoutBinding, ...] = ()
    alternate_bindings: tuple[AlternateBinding, ...] = ()
    steps: tuple[GuidedStep, ...] = ()
    expected: Expectation = Field(default_factory=lambda: Expectation())
    pre: tuple[Condition, ...] = ()
    post: tuple[Condition, ...] = ()
    side_effect: SideEffect
    pause: PausePoint | None = None
    auth: AuthRequirement = AuthRequirement.NONE
    identity: IdentityMode
    trust: Trust
    validation: ValidationRecord = Field(default_factory=lambda: ValidationRecord())
    drift: DriftFingerprint = Field(default_factory=lambda: DriftFingerprint())
    version: Annotated[int, Field(ge=1, lt=2**32)] = 1
    cost: CostEstimate = Field(default_factory=lambda: CostEstimate())
    fallback_ids: tuple[CapabilityId, ...] = ()
    provenance: Provenance
    redaction: RedactionRules = Field(default_factory=lambda: RedactionRules())
    availability: Availability = Availability.AVAILABLE

    @model_validator(mode="after")
    def _identity_of_the_operation(self) -> Capability:
        key = self.op_key
        if self.site != key.site or self.side_effect != key.side_effect or self.op_class != key.op_class:
            raise ValueError("site, side_effect and op_class must match op_key")
        if self.id != capability_id(key):
            raise ValueError("id is the hash of the operation key")
        return self

    @model_validator(mode="after")
    def _safe_by_type(self) -> Capability:
        if self.kind is Kind.READ and self.side_effect.is_write:
            raise ValueError("a read cannot have a write side effect")
        if self.trust is Trust.PUBLISHED and not self.source.is_published:
            raise ValueError("only an interface the site declares is Published")
        required = PauseKind.for_side_effect(self.side_effect)
        if required is not None and (self.pause is None or self.pause.kind != required):
            raise ValueError(f"a {self.side_effect} capability must pause ({required})")
        if self.pause is not None and self.pause.step is not None and self.pause.step >= max(len(self.steps), 1):
            raise ValueError("pause.step names no step")
        if not self.side_effect.is_write:
            for binding in self.request_bindings():
                if isinstance(binding, HttpBinding) and binding.method in (Method.PUT, Method.PATCH, Method.DELETE):
                    raise ValueError(f"a {binding.method} request is not a read")
                if isinstance(binding, GraphQlBinding) and binding.is_mutation:
                    raise ValueError("a GraphQL mutation is not a read")
                if isinstance(binding, FormBinding):
                    raise ValueError("a form that posts is not a read")
        names = [p.name for p in self.params]
        if len(names) != len(set(names)):
            raise ValueError("parameter names must be unique")
        for binding in self.request_bindings():
            if isinstance(binding, (HttpBinding, GraphQlBinding, FormBinding)) and binding.placeholders() - set(names):
                unfilled = sorted(binding.placeholders() - set(names))
                raise ValueError(f"nothing fills template slots: {unfilled}")
        unknown = _param_refs(self.steps, [self.binding, *(lb.binding for lb in self.layouts)]) - set(names)
        if unknown:
            raise ValueError(f"steps refer to unknown parameters: {sorted(unknown)}")
        layouts = [(lb.layout.form_factor, lb.layout.variant) for lb in self.layouts]
        if len(layouts) != len(set(layouts)):
            raise ValueError("one binding per layout")
        if isinstance(self.binding, (ComponentBinding, PageBinding)):
            raise ValueError("component and page bindings are kept per layout, in layouts")
        if isinstance(self.binding, WorkflowBinding) and self.kind is not Kind.WORKFLOW:
            raise ValueError("a workflow binding makes a workflow")
        return self

    @model_validator(mode="after")
    def _validated_means_checkable(self) -> Capability:
        if self.validation.state in (DescriptorState.VALIDATED, DescriptorState.ADMITTED):
            missing = self.missing_for_validation()
            if missing:
                raise ValueError(f"a {self.validation.state} capability needs: {', '.join(missing)}")
        return self

    @model_validator(mode="after")
    def _bounded_and_clean(self) -> Capability:
        data = self.model_dump(mode="json", by_alias=True)
        depth, nodes = json_shape(data)
        if depth > constants.JSON_MAX_DEPTH or nodes > constants.JSON_MAX_NODES:
            raise ValueError(f"descriptor exceeds depth {constants.JSON_MAX_DEPTH} or {constants.JSON_MAX_NODES} nodes")
        if len(canonical_json(data)) > constants.DESCRIPTOR_MAX_BYTES:
            raise ValueError("descriptor exceeds 256 KiB")
        findings = find_secrets(data)
        if findings:
            raise SecretValueError(findings)
        return self

    def missing_for_validation(self) -> tuple[str, ...]:
        """What a descriptor lacks to be validated: a binding, steps, an exact postcondition."""

        missing = []
        if self.binding is None and not self.layouts and not self.alternate_bindings:
            missing.append("a binding")
        if not self.steps:
            missing.append("plain-language steps")
        exact = self.expected.is_exact or any(
            c.kind is ConditionKind.EXPECT and c.expect is not None and c.expect.is_exact for c in self.post)
        if not exact:
            missing.append("an exact postcondition")
        return tuple(missing)

    def request_bindings(self) -> tuple[Any, ...]:
        """The primary and alternate request bindings."""

        primary = (self.binding,) if self.binding is not None else ()
        return primary + tuple(a.binding for a in self.alternate_bindings)

    def request_origins(self) -> frozenset[str]:
        """Every origin the request bindings (and their producers) send to."""

        urls: list[str] = []

        def visit(binding: Any) -> None:
            if isinstance(binding, HttpBinding):
                urls.append(binding.url)
            elif isinstance(binding, GraphQlBinding):
                urls.append(binding.endpoint)
            elif isinstance(binding, WebMcpBinding):
                urls.append(binding.origin)
            elif isinstance(binding, UcpBinding):
                urls.append(binding.manifest)
            elif isinstance(binding, FormBinding):
                urls.extend((binding.page, binding.action))
            for value in getattr(binding, "derived", ()):
                if value.request is not None:
                    visit(value.request)

        for binding in self.request_bindings():
            visit(binding)
        return frozenset(origin_of(url.replace("{", "").replace("}", "")) for url in urls)

    def layout_binding(self, layout: Layout) -> LayoutBinding | None:
        """The binding validated for this layout, or one for the same page (§11.3.1)."""

        for entry in self.layouts:
            if entry.layout == layout:
                return entry
        return next((e for e in self.layouts if e.layout.same_page_as(layout)), None)

    @property
    def is_pressed(self) -> bool:
        """A write its page's buttons send, learned by pressing them: run through that page (§11.10.3)."""

        return (self.provenance.discovered_by is Source.DOM and isinstance(self.binding, HttpBinding)
                and self.side_effect.is_write and bool(self.layouts))

    def may_use(self, use: Use, *, found_in_this_run: bool = False) -> bool:
        """Table 20, plus: a write the site itself declares may commit on the first visit under its pause.

        Declared means a published interface, or the site's own HTML form: its
        request is not inferred, it is read fresh from the form at prepare time and
        sent as a browser without scripts would send it (§11.10.3). A button's
        request learned on a page that held it is prepared by pressing that page
        again, and only the request shown may leave.

        A retired command is never used; a demoted one is not served out.
        """

        if self.availability is Availability.RETIRED or (use is Use.SERVE and (
                self.validation.demoted or self.validation.results_disagree)):
            return False
        state = self.validation.state
        if use is Use.PREPARE_WRITE and state is DescriptorState.CANDIDATE and found_in_this_run and (
                self.trust is Trust.PUBLISHED and self.source.is_published or isinstance(self.binding, FormBinding)
                or self.is_pressed):
            return True
        if use is Use.READ_SAME_RUN and not found_in_this_run and state is DescriptorState.CANDIDATE:
            return False
        if use in (Use.READ_SAME_RUN, Use.READ) and self.side_effect.is_write:
            return False
        return use in ALLOWED_USES[state]

    def signature(self) -> str:
        """The input signature whose change bumps :attr:`version` (§11.10.1)."""

        return input_signature(((p.name, p.ty, p.required) for p in self.params), self.output.schema_)

    def next_version(self, params: tuple[Param, ...], output: OutputSchema) -> int:
        """``version`` if the signature is unchanged, else ``version + 1``."""

        new = input_signature(((p.name, p.ty, p.required) for p in params), output.schema_)
        return self.version if new == self.signature() else self.version + 1

    @classmethod
    def build(cls, *, op_key: OperationKey, **fields: Any) -> Capability:
        """Construct with ``id``, ``op_class``, ``site`` and ``side_effect`` taken from the key."""

        fields["name"] = fields.get("name") or command_name(op_key)
        return cls(id=capability_id(op_key), op_key=op_key, op_class=op_key.op_class, site=op_key.site,
                   side_effect=op_key.side_effect, **fields)
