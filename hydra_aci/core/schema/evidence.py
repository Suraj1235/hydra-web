"""Evidence records (§11.7, §17.1): what the answer is built from.

Why redacted at creation (SAF-101): a record must never hold a secret, whoever
builds it, because it is stored, shown and handed to outside callers.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import AfterValidator, AliasChoices, Field, model_validator

from .base import Id, JsonValue, NonEmpty, SchemaModel, ShortText, Text, Timestamp, canonical_json, freeze_json
from .elements import U64, ElementDescriptor, Expectation
from .enums import FreshnessClass, PageState, Rung, SourcePolicy, Verdict
from .keys import CapabilityId
from .refs import SecretHandle
from .secrets import REDACTED, is_credential_name, redact, redact_text
from .values import Validator

RedactedValue = Annotated[JsonValue, AfterValidator(lambda v: freeze_json(redact(v)))]
RedactedText = Annotated[ShortText, AfterValidator(redact_text)]


class ArgSource(SchemaModel):
    """One argument of an action and where its value came from (§17.3)."""

    name: NonEmpty
    source: SourcePolicy
    value: RedactedValue = None
    original: RedactedValue = None  # before a language or format conversion (SCH-11)
    evidence: Id | None = None
    handle: SecretHandle | None = None  # the handle, never the secret

    @model_validator(mode="before")
    @classmethod
    def _hide_credentials(cls, data: Any) -> Any:
        if isinstance(data, dict) and is_credential_name(str(data.get("name", ""))):
            data = {**data, **{k: REDACTED for k in ("value", "original") if data.get(k) is not None}}
        return data


class ActionSummary(SchemaModel):
    """What was done, with parameter sources."""

    verb: NonEmpty  # "call", a human verb, "prepare", "commit", "confirm"
    description: RedactedText = ""
    args: tuple[ArgSource, ...] = ()


class Observation(SchemaModel):
    """What was seen: a value, an element or a response shape."""

    kind: Literal["value", "element", "response", "page", "none"] = "none"
    value: RedactedValue = None
    element: ElementDescriptor | None = None
    status: int | None = None
    fields: tuple[str, ...] = ()  # response field paths
    page_state: PageState | None = None
    text: RedactedText | None = None


class SourceRef(SchemaModel):
    """Where it was seen: URL, request id, element fingerprint or file."""

    url: Annotated[str, Field(max_length=8192), AfterValidator(redact_text)] | None = None
    request_id: NonEmpty | None = None
    element: U64 | None = None
    file: NonEmpty | None = None
    archived_at: Timestamp | None = None  # set for a public-archive copy


class Span(SchemaModel):
    """Retained page text the answer may quote exactly."""

    text: Annotated[Text, AfterValidator(redact_text)]
    start: Annotated[int, Field(ge=0)] | None = None
    end: Annotated[int, Field(ge=0)] | None = None


class CheckOutcome(SchemaModel):
    """Pre and post results of the step (§14.5: passed, failed or unsure)."""

    pre: Verdict | None = None
    post: Verdict | None = None
    expected: Expectation | None = None
    detail: RedactedText | None = None


class Evidence(SchemaModel):
    id: Id
    node: Id
    step: Annotated[int, Field(ge=0, lt=2**32)]
    at: Timestamp  # when the step ran
    read_at: Timestamp | None = None  # when the value landed (§15.8 rule 1)
    class_: FreshnessClass | None = Field(
        default=None, validation_alias=AliasChoices("class", "class_"), serialization_alias="class")
    validator: Validator | None = None
    rung: Rung
    capability: CapabilityId | None = None
    action: ActionSummary
    observed: Observation = Field(default_factory=lambda: Observation())
    source: SourceRef = Field(default_factory=lambda: SourceRef())
    verbatim: Span | None = None
    check: CheckOutcome = Field(default_factory=lambda: CheckOutcome())
    redacted: bool = False

    @model_validator(mode="after")
    def _timed_reads(self) -> Evidence:
        if self.class_ is not None and self.read_at is None:
            raise ValueError("a classed value states when it was read")
        if not self.redacted and REDACTED.encode() in canonical_json(self):
            object.__setattr__(self, "redacted", True)
        return self
