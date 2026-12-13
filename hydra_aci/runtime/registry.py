"""Immutable executable capability registry."""

from __future__ import annotations

import json
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Optional

from ..capabilities import (
    CapabilityDescriptor,
    capability_id_for,
    semantic_fingerprint,
    thaw_json,
)
from ..side_effects import SideEffect
from .bindings import (
    CapabilityBinding,
    ExecutableCapability,
    WorkflowBinding,
    binding_execution_metadata,
    binding_semantics,
)


class RegistryError(ValueError):
    pass


class RegistryConflict(RegistryError):
    pass


class RegistryValidationError(RegistryError):
    pass


def _binding_key(binding: CapabilityBinding) -> str:
    return json.dumps(
        thaw_json(binding_semantics(binding)),
        sort_keys=True,
        separators=(",", ":"),
    )


class CapabilityRegistry:
    """One immutable generation of public descriptors and private bindings."""

    _by_id: Mapping[str, ExecutableCapability]
    _by_name: Mapping[str, ExecutableCapability]
    _by_alias: Mapping[str, ExecutableCapability]
    _by_binding: Mapping[str, ExecutableCapability]
    _descriptors: tuple[CapabilityDescriptor, ...]
    _public: Mapping[str, Any]

    __slots__ = (
        "_by_id",
        "_by_name",
        "_by_alias",
        "_by_binding",
        "_descriptors",
        "_public",
    )

    def __init__(
        self,
        *,
        by_id: Mapping[str, ExecutableCapability],
        by_name: Mapping[str, ExecutableCapability],
        by_alias: Mapping[str, ExecutableCapability],
        by_binding: Mapping[str, ExecutableCapability],
        descriptors: tuple[CapabilityDescriptor, ...],
        public_payload: Mapping[str, Any],
    ) -> None:
        object.__setattr__(self, "_by_id", MappingProxyType(dict(by_id)))
        object.__setattr__(self, "_by_name", MappingProxyType(dict(by_name)))
        object.__setattr__(self, "_by_alias", MappingProxyType(dict(by_alias)))
        object.__setattr__(self, "_by_binding", MappingProxyType(dict(by_binding)))
        object.__setattr__(self, "_descriptors", descriptors)
        object.__setattr__(self, "_public", MappingProxyType(dict(public_payload)))

    def __setattr__(self, name: str, value: Any) -> None:
        raise TypeError("CapabilityRegistry is immutable")

    @classmethod
    def empty(cls) -> "CapabilityRegistry":
        return cls.build(())

    @classmethod
    def build(
        cls,
        entries: Iterable[ExecutableCapability],
        *,
        max_entries: int = 1_000,
        max_public_bytes: int = 8 * 1024 * 1024,
    ) -> "CapabilityRegistry":
        materialized = tuple(entries)
        if max_entries < 0 or len(materialized) > max_entries:
            raise RegistryValidationError("capability registry exceeds entry limit")

        canonical_ids: set[str] = set()
        canonical_names: set[str] = set()
        for entry in materialized:
            if not isinstance(entry, ExecutableCapability):
                raise RegistryValidationError("registry entry is not executable")
            descriptor = entry.descriptor
            if descriptor.capability_id in canonical_ids:
                raise RegistryConflict(
                    f"duplicate capability_id: {descriptor.capability_id}"
                )
            if descriptor.name in canonical_names:
                raise RegistryConflict(f"duplicate capability name: {descriptor.name}")
            if (
                descriptor.capability_id in canonical_names
                or descriptor.name in canonical_ids
            ):
                raise RegistryConflict("canonical capability identifiers overlap")
            canonical_ids.add(descriptor.capability_id)
            canonical_names.add(descriptor.name)

        aliases: set[str] = set()
        for entry in materialized:
            for alias in entry.aliases:
                if alias in canonical_ids or alias in canonical_names or alias in aliases:
                    raise RegistryConflict(f"duplicate capability alias: {alias}")
                aliases.add(alias)

        by_id: dict[str, ExecutableCapability] = {}
        by_name: dict[str, ExecutableCapability] = {}
        by_alias: dict[str, ExecutableCapability] = {}
        by_binding: dict[str, ExecutableCapability] = {}
        for entry in materialized:
            if not isinstance(entry, ExecutableCapability):
                raise RegistryValidationError("registry entry is not executable")
            descriptor = entry.descriptor
            binding_key = _binding_key(entry.binding)
            if descriptor.capability_id in by_id:
                raise RegistryConflict(
                    f"duplicate capability_id: {descriptor.capability_id}"
                )
            if descriptor.name in by_name:
                raise RegistryConflict(f"duplicate capability name: {descriptor.name}")
            if binding_key in by_binding:
                raise RegistryConflict("duplicate executable binding")
            for alias in entry.aliases:
                if alias in by_id or alias in by_name or alias in by_alias:
                    raise RegistryConflict(f"duplicate capability alias: {alias}")

            expected_fingerprint = semantic_fingerprint(
                origin=descriptor.origin,
                operation=binding_semantics(entry.binding),
                input_schema=descriptor.input_schema,
                output_schema=descriptor.output_schema,
                side_effect=descriptor.side_effect,
                verifier=descriptor.verifier,
            )
            if descriptor.semantic_fingerprint != expected_fingerprint:
                raise RegistryValidationError(
                    f"semantic fingerprint mismatch for {descriptor.name}"
                )
            if descriptor.capability_id != capability_id_for(expected_fingerprint):
                raise RegistryValidationError(
                    f"capability_id mismatch for {descriptor.name}"
                )
            if (
                descriptor.side_effect is not SideEffect.READ_ONLY
                and descriptor.verifier is None
            ):
                raise RegistryValidationError(
                    f"verifier is required for consequential capability {descriptor.name}"
                )
            by_id[descriptor.capability_id] = entry
            by_name[descriptor.name] = entry
            by_binding[binding_key] = entry
            for alias in entry.aliases:
                by_alias[alias] = entry

        references: dict[str, ExecutableCapability] = {}
        for reference_map in (by_id, by_name, by_alias):
            for identifier, entry in reference_map.items():
                if identifier in references and references[identifier] is not entry:
                    raise RegistryConflict(
                        f"ambiguous capability reference: {identifier}"
                    )
                references[identifier] = entry
        cls._validate_references(tuple(materialized), references)
        descriptors = tuple(
            entry.descriptor
            for entry in sorted(materialized, key=lambda item: item.descriptor.capability_id)
        )
        public_payload = {
            "schema_version": "1",
            "capabilities": [descriptor.to_public_dict() for descriptor in descriptors],
        }
        encoded = json.dumps(
            public_payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("utf-8")
        if len(encoded) > max_public_bytes:
            raise RegistryValidationError("capability registry exceeds size limit")
        return cls(
            by_id=by_id,
            by_name=by_name,
            by_alias=by_alias,
            by_binding=by_binding,
            descriptors=descriptors,
            public_payload=public_payload,
        )

    @staticmethod
    def _validate_references(
        entries: tuple[ExecutableCapability, ...],
        by_reference: Mapping[str, ExecutableCapability],
    ) -> None:
        for entry in entries:
            for fallback_id in entry.descriptor.fallback_ids:
                if fallback_id not in by_reference:
                    raise RegistryValidationError(
                        f"missing fallback capability: {fallback_id}"
                    )
            if isinstance(entry.binding, WorkflowBinding):
                for step, fingerprint in zip(
                    entry.binding.steps,
                    entry.binding.step_fingerprints,
                ):
                    if step.capability_id not in by_reference:
                        raise RegistryValidationError(
                            f"missing workflow capability: {step.capability_id}"
                        )
                    dependency = by_reference[step.capability_id]
                    if fingerprint != dependency.descriptor.semantic_fingerprint:
                        raise RegistryValidationError(
                            "workflow step fingerprint does not match referenced capability"
                        )
        CapabilityRegistry._reject_workflow_cycles(by_reference)

    @staticmethod
    def _reject_workflow_cycles(
        by_reference: Mapping[str, ExecutableCapability],
    ) -> None:
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(capability_id: str) -> None:
            if capability_id in visiting:
                raise RegistryValidationError("workflow dependency cycle detected")
            if capability_id in visited:
                return
            visiting.add(capability_id)
            entry = by_reference[capability_id]
            if isinstance(entry.binding, WorkflowBinding):
                for step in entry.binding.steps:
                    visit(step.capability_id)
            visiting.remove(capability_id)
            visited.add(capability_id)

        canonical_ids = {
            entry.descriptor.capability_id for entry in by_reference.values()
        }
        for capability_id in canonical_ids:
            visit(capability_id)

    def __len__(self) -> int:
        return len(self._descriptors)

    def list_descriptors(self) -> tuple[CapabilityDescriptor, ...]:
        return self._descriptors

    def resolve_id(self, capability_id: str) -> ExecutableCapability:
        try:
            return self._by_id[capability_id]
        except KeyError as exc:
            raise KeyError(f"Capability {capability_id!r} is not registered") from exc

    def resolve_name(self, name: str) -> ExecutableCapability:
        try:
            return self._by_name[name]
        except KeyError as exc:
            raise KeyError(f"Capability name {name!r} is not registered") from exc

    def resolve(self, identifier: str) -> ExecutableCapability:
        entry = (
            self._by_id.get(identifier)
            or self._by_name.get(identifier)
            or self._by_alias.get(identifier)
        )
        if entry is None:
            raise KeyError(f"Capability {identifier!r} is not registered")
        return entry

    def descriptor_for_binding(
        self,
        binding: CapabilityBinding,
    ) -> CapabilityDescriptor:
        try:
            return self._by_binding[_binding_key(binding)].descriptor
        except KeyError as exc:
            raise KeyError("Executable binding is not registered") from exc

    def public_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self._public["schema_version"],
            "capabilities": [
                descriptor.to_public_dict() for descriptor in self._descriptors
            ],
        }

    def get(self, identifier: str) -> Optional[ExecutableCapability]:
        return (
            self._by_id.get(identifier)
            or self._by_name.get(identifier)
            or self._by_alias.get(identifier)
        )


def tool_dict_for_entry(entry: ExecutableCapability) -> dict[str, Any]:
    """Project one installed registry entry into the legacy tool-dict shape.

    This is the per-entry building block behind :func:`to_jit_tools`. Callers
    that already hold a resolved ``ExecutableCapability`` (e.g. after
    ``registry.resolve(capability_id)``) can use this directly instead of
    scanning a projected list to find the entry they already have.
    """

    descriptor = entry.descriptor
    meta = binding_execution_metadata(entry.binding)
    meta.setdefault("source_type", descriptor.source.value)
    meta["side_effect"] = descriptor.side_effect.value
    meta["confidence"] = descriptor.confidence
    meta["legacy_capability_id"] = descriptor.capability_id
    if descriptor.verifier is not None:
        meta["verifier"] = {
            "type": descriptor.verifier.type,
            "checks": list(descriptor.verifier.checks),
        }
    if entry.auth_handles:
        meta["auth_handles"] = list(entry.auth_handles)
    if entry.aliases:
        meta["legacy_aliases"] = list(entry.aliases)
    output_schema = descriptor.output_schema
    return {
        "name": descriptor.name,
        "description": descriptor.description,
        "parameters": thaw_json(descriptor.input_schema),
        "output_schema": thaw_json(output_schema) if output_schema is not None else None,
        "confidence": descriptor.confidence,
        "meta": meta,
    }


def to_jit_tools(registry: CapabilityRegistry) -> list[dict[str, Any]]:
    """Project a registry generation back into the legacy jit_tools shape.

    This is the read-only mirror of ``executable_from_legacy_tool``: for every
    descriptor+binding pair currently installed in ``registry`` it emits the
    exact legacy tool-dict shape (``name``/``description``/``parameters``/
    ``output_schema``/``confidence``/``meta``) that historical consumers of
    ``session["jit_tools"]`` expect.

    The registry remains the sole resolution/execution authority. This
    function only regenerates a compatibility projection -- callers must
    never resolve or execute against its output, and it must never be used to
    seed a registry (that direction is ``executable_from_legacy_tool``).
    """

    return [
        tool_dict_for_entry(registry.resolve_id(descriptor.capability_id))
        for descriptor in registry.list_descriptors()
    ]
