"""Site profile, dossier and command bundle (§11.9).

Why: the profile says what interfaces and commands exist; the dossier says what
was learned about how the site works, each fact with a source and an expiry (a
stale fact is re-checked, never trusted). A bundle is shared, so it carries no
credentials, personal values or captured bodies, and it is signed over
canonical JSON.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Annotated, Any, Final

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import AliasChoices, Field, ValidationError, model_validator

from . import constants
from .base import SCHEMA_VERSION, JsonObject, JsonValue, NonEmpty, SchemaModel, ShortText, Timestamp, canonical_json
from .bindings import HttpUrl, Layout, McpServerId
from .capability import Capability, ChangeEntry
from .drift import DriftLevel
from .enums import FreshnessClass, Method, PauseKind, Route, Rung, Source, Trust, WallKind
from .identity import SiteKey, site_key
from .keys import CapabilityId
from .lifecycle import DescriptorState, ValidationRecord
from .secrets import SecretValueError, find_personal_values, find_secrets


class InterfaceRecord(SchemaModel):
    """What discovery found, per rung."""

    rung: Rung
    source: Source
    location: NonEmpty  # spec URL, server id, page
    found_at: Timestamp
    detail: JsonObject = None


class WallObservation(SchemaModel):
    kind: WallKind
    at: Timestamp
    url: HttpUrl | None = None
    passed_by: Route | None = None


class RateObservation(SchemaModel):
    requests_per_second: Annotated[float, Field(gt=0)] | None = None
    retry_after_s: Annotated[float, Field(ge=0)] | None = None
    limited_at: Timestamp | None = None


class DriftCheck(SchemaModel):
    """One drift check of one command on one layout."""

    capability: CapabilityId
    at: Timestamp
    drift: Annotated[float, Field(ge=0, le=1)]
    level: DriftLevel
    layout: Layout | None = None


class DossierFact(SchemaModel):
    source: NonEmpty
    found_at: Timestamp
    expires_at: Timestamp

    def is_current(self, now: datetime) -> bool:
        return now < self.expires_at


class DocFinding(DossierFact):
    url: HttpUrl
    summary: ShortText


class EndpointFinding(DossierFact):
    method: Method
    url_template: NonEmpty


class FlowNote(DossierFact):
    task_class: NonEmpty
    steps: tuple[ShortText, ...] = ()
    pauses: tuple[PauseKind, ...] = ()
    pitfalls: tuple[ShortText, ...] = ()


class SitePreference(DossierFact):
    name: NonEmpty
    value: JsonValue = None


class Obstruction(DossierFact):
    """§14.10: how an overlay on this site was closed (our addition to Dossier)."""

    signature: NonEmpty
    close: NonEmpty


class ErrorMapping(DossierFact):
    """§14.10: a rejection message pattern -> the parameter and format (our addition)."""

    message_pattern: NonEmpty
    parameter: NonEmpty
    format: NonEmpty | None = None


class ReentryRoute(DossierFact):
    state: NonEmpty
    steps: tuple[ShortText, ...]


class AccessRecord(SchemaModel):
    """Which access route passed (§16.8.2)."""

    route: Route | None = None
    passed_at: Timestamp | None = None
    expires_at: Timestamp | None = None


class ChangeCount(SchemaModel):
    value_class: FreshnessClass = Field(validation_alias=AliasChoices("class", "value_class"),
                                        serialization_alias="class")
    pairs: Annotated[int, Field(ge=0)] = 0
    changes: Annotated[int, Field(ge=0)] = 0


class Dossier(SchemaModel):
    docs: tuple[DocFinding, ...] = ()
    endpoints: tuple[EndpointFinding, ...] = ()
    flows: tuple[FlowNote, ...] = ()
    preferences: tuple[SitePreference, ...] = ()
    access: AccessRecord = Field(default_factory=lambda: AccessRecord())
    session_ttl: Annotated[float, Field(gt=0)] | None = None  # seconds
    single_session: bool = False
    change_counts: tuple[ChangeCount, ...] = ()
    obstructions: tuple[Obstruction, ...] = ()
    error_map: tuple[ErrorMapping, ...] = ()
    reentry_routes: tuple[ReentryRoute, ...] = ()

    def current(self, now: datetime) -> Dossier:
        """The facts still inside their expiry."""

        lists = ("docs", "endpoints", "flows", "preferences", "obstructions", "error_map", "reentry_routes")
        return self.evolve(**{name: tuple(f for f in getattr(self, name) if f.is_current(now)) for name in lists})


class SiteProfile(SchemaModel):
    site: SiteKey
    interfaces: tuple[InterfaceRecord, ...] = ()
    admitted_mcp: tuple[McpServerId, ...] = ()
    commands: tuple[CapabilityId, ...] = ()
    walls: tuple[WallObservation, ...] = ()
    rate: RateObservation = Field(default_factory=lambda: RateObservation())
    last_explored: Timestamp
    drift_checks: tuple[DriftCheck, ...] = ()
    layouts: tuple[Layout, ...] = ()
    dossier: Dossier = Field(default_factory=lambda: Dossier())

    def is_stale(self, now: datetime) -> bool:
        """Discovery runs again when the profile is older than 7 days."""

        return now - self.last_explored > timedelta(days=constants.PROFILE_MAX_AGE_DAYS)


def imported(capability: Capability, *, signer: str, trusted_signer: bool, at: datetime) -> Capability:
    """What an imported command may claim: Learned, unvalidated, health .8 or .5 (LRN-65)."""

    health = constants.IMPORT_HEALTH_TRUSTED_SIGNER if trusted_signer else constants.IMPORT_HEALTH_UNKNOWN_SIGNER
    record = ValidationRecord(state=DescriptorState.CANDIDATE, health=health, unvalidated_since=at)
    reset = [entry.evolve(validation=record) for entry in capability.layouts]
    alternates = [entry.evolve(validation=record) for entry in capability.alternate_bindings]
    history = capability.provenance.history + (ChangeEntry(kind="import", reason="imported bundle", at=at),)
    trust = Trust.UNTRUSTED if capability.trust is Trust.UNTRUSTED else Trust.LEARNED
    return capability.evolve(
        trust=trust, validation=record, layouts=tuple(reset), alternate_bindings=tuple(alternates),
        provenance=capability.provenance.evolve(signer=signer, history=history),
    )


class BundleRefused(ValueError):
    """A bundle Hydra will not read (newer major, bad signature, unsafe content)."""


BUNDLE_FORMAT: Final = SCHEMA_VERSION


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Bundle(SchemaModel):
    """§11.9. ``signer`` is a raw Ed25519 public key and ``signature`` its signature, base64url."""

    format: Annotated[str, Field(pattern=r"^\d+\.\d+\.\d+$")] = BUNDLE_FORMAT
    site: SiteKey
    commands: Annotated[tuple[Capability, ...], Field(max_length=constants.REGISTRY_MAX_ENTRIES)] = ()
    signer: NonEmpty
    signature: NonEmpty

    @model_validator(mode="after")
    def _portable(self) -> Bundle:
        if self.format.split(".")[0] != BUNDLE_FORMAT.split(".")[0]:
            raise BundleRefused(f"bundle format {self.format} is not {BUNDLE_FORMAT}; load it with load_bundle")
        ids = [c.id for c in self.commands]
        if len(ids) != len(set(ids)):
            raise BundleRefused("a bundle holds one entry per command")
        for command in self.commands:
            if command.site != self.site:
                raise BundleRefused(f"{command.name} belongs to {command.site}, not {self.site} (origin lock)")
            if any(b.type == "static" for b in command.request_bindings()):
                raise BundleRefused(f"{command.name} carries captured data")
            foreign = sorted(o for o in command.request_origins()
                             if site_key(o) != self.site and o not in command.provenance.origins)
            if foreign:
                raise BundleRefused(f"{command.name} sends to {foreign} outside {self.site} (origin lock)")
        data = [c.model_dump(mode="json", by_alias=True) for c in self.commands]
        findings = find_secrets(data) + find_personal_values(data)
        if findings:
            raise SecretValueError(findings)
        return self

    @staticmethod
    def signing_bytes(fmt: str, site: str, commands: Any, signer: str) -> bytes:
        return canonical_json({"format": fmt, "site": site, "commands": commands, "signer": signer})

    @classmethod
    def sign(cls, site: str, commands: tuple[Capability, ...], key: Ed25519PrivateKey) -> Bundle:
        signer = _b64(key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))
        dumped = [c.model_dump(mode="json", by_alias=True) for c in commands]
        signature = _b64(key.sign(cls.signing_bytes(BUNDLE_FORMAT, site, dumped, signer)))
        return cls(site=site, commands=commands, signer=signer, signature=signature)

    def verify(self) -> bool:
        """True when the signature covers exactly these commands."""

        dumped = [c.model_dump(mode="json", by_alias=True) for c in self.commands]
        try:
            Ed25519PublicKey.from_public_bytes(_unb64(self.signer)).verify(
                _unb64(self.signature), self.signing_bytes(self.format, self.site, dumped, self.signer))
        except (InvalidSignature, ValueError):
            return False
        return True


def load_bundle(data: bytes | str | Mapping[str, Any]) -> Bundle:
    """Parse a bundle: refuse newer majors and oversize input, verify the signature.

    Older formats would be migrated here; none has been published, so an older
    major is refused until one exists. Imported commands still need
    :func:`imported` and re-validation before use.
    """

    limit = constants.FETCH_MAX_BYTES
    if isinstance(data, (bytes, str)):
        if len(data) > limit:
            raise BundleRefused("bundle is too large")
        data = json.loads(data)
    if not isinstance(data, Mapping):
        raise BundleRefused("a bundle is a JSON object")
    fmt = str(data.get("format", ""))
    major = fmt.split(".")[0]
    if not major.isdigit():
        raise BundleRefused(f"unreadable bundle format {fmt!r}")
    if int(major) > int(BUNDLE_FORMAT.split(".")[0]):
        raise BundleRefused(f"bundle format {fmt} is newer than {BUNDLE_FORMAT}")
    if int(major) < int(BUNDLE_FORMAT.split(".")[0]):
        raise BundleRefused(f"no migration exists for bundle format {fmt}")
    try:
        bundle = Bundle.model_validate(dict(data))
    except ValidationError as error:
        raise BundleRefused(f"bundle content refused: {error.errors()[0]['msg']}") from error
    if not bundle.verify():
        raise BundleRefused("signature does not match the bundle's commands")
    return bundle
