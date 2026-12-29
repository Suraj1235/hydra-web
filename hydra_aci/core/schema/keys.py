"""Operation key and class, capability id, input-signature version and names.

Why (§11.10.1): a command's identity is what the operation *is* (site,
side-effect class, verb, entity and at most one distinguishing input), never a
URL, selector, label or input list, so it survives redesigns. How it is called
today is its version (the input signature).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Iterable, Mapping
from typing import Annotated, Any

from pydantic import StringConstraints

from .base import SchemaModel, canonical_json, thaw_json
from .enums import OperationVerb, SideEffect
from .identity import SiteKey
from .vocabulary import normalize_label

CapabilityId = Annotated[str, StringConstraints(pattern=r"^cap_[0-9a-f]{32}$")]
EntityName = Annotated[str, StringConstraints(min_length=1, max_length=80, pattern=r"^[^\s/|]+$")]
InputName = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[^\s]+$")]

TOOL_NAME_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
_PLURAL_VERBS = frozenset({OperationVerb.SEARCH, OperationVerb.LIST})
_IRREGULAR = {"person": "people", "child": "children"}
# Keywords that describe a schema without changing the value it accepts.
_ANNOTATIONS = frozenset({"title", "description", "$comment", "examples", "example", "default",
                          "deprecated", "readOnly", "writeOnly"})


class OperationClass(SchemaModel):
    """The key without the site: what every site doing the same thing shares."""

    side_effect: SideEffect
    verb: OperationVerb
    entity: EntityName
    distinguishing_input: InputName | None = None


class OperationKey(SchemaModel):
    site: SiteKey
    side_effect: SideEffect
    verb: OperationVerb
    entity: EntityName
    distinguishing_input: InputName | None = None

    @property
    def op_class(self) -> OperationClass:
        return OperationClass(side_effect=self.side_effect, verb=self.verb, entity=self.entity,
                              distinguishing_input=self.distinguishing_input)

    @property
    def merge_key(self) -> tuple[str, OperationVerb, str, str | None]:
        """The key without its side-effect class.

        Why: §11.10.2 merges two descriptions "that share a key" and then takes
        the stricter side effect when they disagree on it; the classes must not
        keep them apart.
        """

        return (self.site, self.verb, self.entity.lower(), self.distinguishing_input)

    def __str__(self) -> str:
        tail = f" by {self.distinguishing_input}" if self.distinguishing_input else ""
        return f"{self.site} {self.side_effect} {self.verb} {self.entity}{tail}"


def capability_id(key: OperationKey) -> str:
    """Stable id: a hash of the operation key's canonical JSON (§11.2)."""

    return "cap_" + hashlib.sha256(canonical_json(key)).hexdigest()[:32]


def _bare_schema(node: Any) -> Any:
    if isinstance(node, Mapping):
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key in _ANNOTATIONS:
                continue
            if key in {"properties", "patternProperties", "$defs", "definitions"} and isinstance(value, Mapping):
                out[key] = {name: _bare_schema(sub) for name, sub in value.items()}
            elif key == "required" and isinstance(value, (list, tuple)):
                out[key] = sorted(value)
            else:
                out[key] = _bare_schema(value)
        return out
    if isinstance(node, (list, tuple)):
        return [_bare_schema(v) for v in node]
    return node


def input_signature(inputs: Iterable[tuple[str, Any, bool]], output_schema: Any) -> str:
    """Digest of ``(name, type schema, required)`` for every input plus the output type.

    A change to this digest is a new version of the same command (§11.10.5).
    """

    typed = sorted(
        ([name, _bare_schema(thaw_json(schema)), bool(required)] for name, schema, required in inputs),
        key=lambda item: item[0],
    )
    payload = {"inputs": typed, "output": _bare_schema(thaw_json(output_schema))}
    return "sig_" + hashlib.sha256(canonical_json(payload)).hexdigest()[:32]


def _kebab(word: str) -> str:
    return normalize_label(word).replace("_", "-")


def plural(word: str) -> str:
    """English plural of the last part of a kebab word."""

    head, _, last = word.rpartition("-")
    if last in _IRREGULAR:
        last = _IRREGULAR[last]
    elif re.search(r"[^aeiou]y$", last):
        last = last[:-1] + "ies"
    elif last.endswith(("s", "x", "z", "ch", "sh")):
        last += "es"
    else:
        last += "s"
    return f"{head}-{last}" if head else last


def command_name(key: OperationKey) -> str:
    """``verb-entity`` (plural for search and list), plus ``-by-<input>`` (§11.10.5).

    A merged command takes its publisher's name instead (§11.10.2).
    """

    entity = _kebab(key.entity)
    if key.verb in _PLURAL_VERBS:
        entity = plural(entity)
    name = f"{key.verb.value}-{entity}"
    if key.distinguishing_input:
        name += f"-by-{_kebab(key.distinguishing_input)}"
    return name


def flag_name(input_name: str) -> str:
    """The command-line flag of an input: ``depart_on`` -> ``--depart-on``."""

    return "--" + normalize_label(input_name).replace("_", "-")


def tool_name(site: str, command: str, *, taken: Collection[str] = (), key: OperationKey | None = None) -> str:
    """MCP tool name ``<site>__<command>``, lower case, matching ``^[A-Za-z0-9_-]{1,64}$``.

    Cut to 64 characters or colliding with ``taken``, it gets a short suffix
    from the operation key (or the full name) so it stays unique and stable.
    """

    def clean(part: str) -> str:
        return re.sub(r"[^a-z0-9_-]", "_", part.lower())

    full = f"{clean(site)}__{clean(command)}"
    if len(full) <= 64 and full not in taken:
        return full
    seed = canonical_json(key) if key is not None else f"{site}|{command}".encode()
    digest = hashlib.sha256(seed).hexdigest()
    for length in range(8, 40, 4):
        candidate = f"{full[: 63 - length]}_{digest[:length]}"
        if candidate not in taken:
            return candidate
    raise ValueError(f"cannot make a unique tool name for {full!r}")
