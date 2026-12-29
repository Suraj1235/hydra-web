"""Which commands can supply another command's missing inputs.

Why: a shortlist by meaning alone often holds "book" but not the "search" that
yields the id booking needs (dependency-aware retrieval, arXiv 2512.17052), and
the plan check must tell "call search first" apart from "ask the person".
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from ..schema import Capability, OperationVerb, Param, SourcePolicy
from .inputs import parameter_concept
from .text import fold

_ID_CONCEPT = re.compile(r"(?:_id$|^id$|number$|reference$|_code$|^sku$)")
_SUFFIX = re.compile(r"_?(id|number|reference|code)$")


def id_like(param: Param) -> bool:
    return bool(_ID_CONCEPT.search(parameter_concept(param.name))) or param.source_policy is SourcePolicy.PAGE_OPTION


def output_fields(capability: Capability) -> set[str]:
    """Field names of a result, or of its list items."""

    schema = capability.output.schema_
    if not schema:
        return set()
    properties = schema.get("properties") or {}
    lists = [v for v in properties.values() if isinstance(v, Mapping) and "items" in v]
    node = lists[0].get("items") if len(lists) == 1 else schema.get("items")
    inner = node.get("properties") if isinstance(node, Mapping) else None
    return set(inner or {}) | set(properties)


def prerequisites(consumer: Capability, pool: Sequence[Capability]) -> list[Capability]:
    """Steps a command needs that no parameter shows: an order is placed from its cart."""

    if consumer.op_key.entity != "Order" or consumer.op_key.verb not in (OperationVerb.SUBMIT, OperationVerb.CREATE):
        return []
    return [other for other in pool if other.site == consumer.site and other.op_key.entity == "Cart"
            and other.op_key.verb in (OperationVerb.CREATE, OperationVerb.UPDATE)]


_yield_cache: dict[str, tuple[Capability, bool, frozenset[str], str]] = {}


def _yields(capability: Capability) -> tuple[bool, frozenset[str], str]:
    """(is a read, its result fields, its entity), computed once per command."""

    cached = _yield_cache.get(capability.id)
    if cached is None or cached[0] is not capability:
        if len(_yield_cache) > 50_000:
            _yield_cache.clear()
        cached = (capability, not capability.side_effect.is_write, frozenset(output_fields(capability)),
                  fold(capability.op_key.entity))
        _yield_cache[capability.id] = cached
    return cached[1], cached[2], cached[3]


def producers(param: Param, consumer: Capability, pool: Sequence[Capability]) -> list[Capability]:
    """Read commands in ``pool`` whose results could fill an id-like ``param``."""

    if not id_like(param):
        return []
    stem = _SUFFIX.sub("", parameter_concept(param.name))
    out = []
    for other in pool:
        read, names, entity = _yields(other)
        if not read or other.id == consumer.id:
            continue
        same_entity = not stem or stem in entity or entity in stem
        if param.name in names or ({"id", "number"} & names and same_entity):
            out.append(other)
    return out
