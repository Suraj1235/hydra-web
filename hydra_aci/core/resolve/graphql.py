"""GraphQL introspection as L4 drafts (§12.1.1).

Why: an introspectable schema names every operation, its typed arguments and
its result type. Queries are reads unless their name says otherwise, mutations
are never reads, and each operation gets one fixed document with the site's
argument names as variables. Introspection is asked by GET first (a safe
method) and by a query-only POST when the server refuses GET.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode

from ..ports import SideEffectClassifier
from ..schema import (AuthRequirement, GraphQlBinding, IdentityMode, McpArg, OutputSchema, Param, Source,
                      SourcePolicy, origin_of, tool_pin)
from .effects import classify
from .mcp_servers import output_from_schema
from .names import derive_operation
from .net import Prober
from .records import Draft
from .schemas import is_secret_field, safe_schema, without_credentials
from .text import PARAM_DESCRIPTION_MAX, clean, input_name, strip_instructions, words

MAX_FIELDS = 100
_SCALARS = {"String": {"type": "string"}, "Int": {"type": "integer"}, "Float": {"type": "number"},
            "Boolean": {"type": "boolean"}, "ID": {"type": "string"}, "DateTime": {"type": "string", "format": "date-time"},
            "Date": {"type": "string", "format": "date"}}

INTROSPECTION_QUERY = (
    "query HydraIntrospection { __schema { queryType { name } mutationType { name } types { kind name description "
    "fields { name description args { name description type { ...T } defaultValue } type { ...T } } "
    "inputFields { name type { ...T } defaultValue } enumValues { name } } } } "
    "fragment T on __Type { kind name ofType { kind name ofType { kind name ofType { kind name ofType "
    "{ kind name } } } } }"
)


def _schema_of(data: Any) -> Mapping[str, Any] | None:
    schema = data.get("data", {}).get("__schema") if isinstance(data, Mapping) and isinstance(
        data.get("data"), Mapping) else None
    return schema if isinstance(schema, Mapping) and isinstance(schema.get("types"), list) else None


async def introspect(prober: Prober, endpoint: str) -> Mapping[str, Any] | None:
    """The server's ``__schema``, or ``None`` when it does not answer introspection."""

    query_url = f"{endpoint}{'&' if '?' in endpoint else '?'}{urlencode({'query': INTROSPECTION_QUERY})}"
    probe = await prober.get(query_url, accept="application/json", max_bytes=4 * 1024 * 1024)
    if _schema_of(probe.json()) is None and probe.response is not None and probe.response.status != 404:
        probe = await prober.post_read(endpoint, {"query": INTROSPECTION_QUERY})
    return _schema_of(probe.json())


class _Types:
    def __init__(self, schema: Mapping[str, Any]) -> None:
        self.by_name = {t["name"]: t for t in schema["types"] if isinstance(t, Mapping) and t.get("name")}

    @staticmethod
    def unwrap(ref: Mapping[str, Any]) -> tuple[str, bool, bool]:
        """``(named type, non-null, is list)``."""

        required = ref.get("kind") == "NON_NULL"
        listed = False
        node: Mapping[str, Any] = ref
        while node.get("kind") in ("NON_NULL", "LIST") and isinstance(node.get("ofType"), Mapping):
            listed = listed or node.get("kind") == "LIST"
            node = node["ofType"]
        return str(node.get("name") or ""), required, listed

    def input_schema(self, ref: Mapping[str, Any], depth: int = 0) -> dict[str, Any]:
        if ref.get("kind") == "NON_NULL":
            return self.input_schema(ref.get("ofType") or {}, depth)
        if ref.get("kind") == "LIST":
            return {"type": "array", "items": self.input_schema(ref.get("ofType") or {}, depth)}
        name = str(ref.get("name") or "")
        kind = self.by_name.get(name, {}).get("kind", ref.get("kind"))
        if kind == "ENUM":
            return {"type": "string",
                    "enum": [v["name"] for v in self.by_name[name].get("enumValues") or () if "name" in v][:200]}
        if kind == "INPUT_OBJECT":
            if depth > 2:
                return {"type": "object"}
            fields = self.by_name.get(name, {}).get("inputFields") or ()
            return {"type": "object",
                    "properties": {f["name"]: self.input_schema(f["type"], depth + 1) for f in fields[:32]},
                    "required": [f["name"] for f in fields[:32]
                                 if f["type"].get("kind") == "NON_NULL" and f.get("defaultValue") is None]}
        return dict(_SCALARS.get(name, {"type": "string"}))

    def selection(self, name: str, depth: int = 1, hops: int = 0) -> tuple[str, dict[str, Any]]:
        """A selection set of scalars (and one level of objects), and its schema."""

        entry = self.by_name.get(name, {})
        kind = entry.get("kind")
        if kind == "ENUM" or kind == "SCALAR" or name in _SCALARS or not entry:
            return "", dict(_SCALARS.get(name, {"type": "string"}))
        if kind == "UNION":
            return "{ __typename }", {"type": "object", "properties": {"__typename": {"type": "string"}}}
        picked: list[str] = []
        properties: dict[str, Any] = {}
        fields = (entry.get("fields") or ())[:32]
        # Relay-style connections wrap rows in ``edges { node }``: the wrappers cost no depth,
        # or every paginated list would select nothing but ``__typename``.
        connection = any(f.get("name") in ("edges", "nodes") for f in fields)
        edge = any(f.get("name") == "node" for f in fields) and len(fields) <= 3
        for field in fields:
            if any(a.get("type", {}).get("kind") == "NON_NULL" and a.get("defaultValue") is None
                   for a in field.get("args") or ()):
                continue
            inner, _, listed = self.unwrap(field["type"])
            sub_kind = self.by_name.get(inner, {}).get("kind")
            wrapper = (connection and field["name"] in ("edges", "nodes")) or (edge and field["name"] == "node")
            if inner in _SCALARS or sub_kind in ("SCALAR", "ENUM"):
                schema: dict[str, Any] = dict(_SCALARS.get(inner, {"type": "string"}))
                picked.append(field["name"])
            elif (depth > 0 or wrapper) and sub_kind in ("OBJECT", "INTERFACE") and hops < 4:
                text, schema = self.selection(inner, depth if wrapper else depth - 1, hops + 1)
                picked.append(f"{field['name']} {text}" if text else field["name"])
            else:
                continue
            properties[field["name"]] = {"type": "array", "items": schema} if listed else schema
        if not picked:
            return "{ __typename }", {"type": "object"}
        return "{ " + " ".join(picked) + " }", {"type": "object", "properties": properties}


def _type_text(ref: Mapping[str, Any]) -> str:
    if ref.get("kind") == "NON_NULL":
        return _type_text(ref.get("ofType") or {}) + "!"
    if ref.get("kind") == "LIST":
        return "[" + _type_text(ref.get("ofType") or {}) + "]"
    return str(ref.get("name") or "String")


def _draft(types: _Types, field: Mapping[str, Any], kind: str, endpoint: str,
           classifier: SideEffectClassifier | None) -> Draft | str:
    name = str(field["name"])
    if not re.fullmatch(r"[_A-Za-z][_0-9A-Za-z]{0,127}", name):
        return "not a GraphQL name"
    description, flagged = strip_instructions(field.get("description"))
    params: list[Param] = []
    declarations: list[str] = []
    arguments: list[str] = []
    variables: dict[str, str] = {}
    taken: set[str] = set()
    for arg in (field.get("args") or ())[:32]:
        wire = str(arg["name"])
        required = arg["type"].get("kind") == "NON_NULL" and arg.get("defaultValue") is None
        ty, nested = without_credentials(safe_schema(types.input_schema(arg["type"])))
        if is_secret_field(wire, ty) or nested:  # e.g. login(input: {email, password})
            if required:
                return "needs a credential as an argument"
            continue
        param = input_name(wire, taken)
        inner, _, _ = types.unwrap(arg["type"])
        enum = types.by_name.get(inner, {}).get("kind") == "ENUM"
        params.append(Param(
            name=param, ty=ty, required=required,
            description=strip_instructions(arg.get("description"), PARAM_DESCRIPTION_MAX)[0],
            maps_to=(McpArg(name=wire),),
            source_policy=SourcePolicy.PAGE_OPTION if enum or inner == "ID" else SourcePolicy.GOAL,
        ))
        declarations.append(f"${wire}: {_type_text(arg['type'])}")
        arguments.append(f"{wire}: ${wire}")
        variables[wire] = "{" + param + "}"
    inner, _, listed = types.unwrap(field["type"])
    selection, schema = types.selection(inner)
    output_schema = {"type": "array", "items": schema} if listed else schema
    operation = "Hydra" + name[:1].upper() + name[1:]
    head = f"{kind} {operation}" + (f"({', '.join(declarations)})" if declarations else "")
    call = name + (f"({', '.join(arguments)})" if arguments else "")
    document = f"{head} {{ {call}{' ' + selection if selection else ''} }}"
    write = kind == "mutation"
    effect = classify(classifier, method="POST" if write else None, url=endpoint, name=name, text=description,
                      params=[p.name for p in params], listing=not write)
    hint = inner if types.by_name.get(inner, {}).get("kind") in ("OBJECT", "INTERFACE") else None
    verb, entity, variant = derive_operation(name, write=effect.is_write, collection=listed, filtered=bool(params),
                                             entity_hint=hint, inputs=tuple(p.name for p in params))
    personal = words(name)[:1] in (["my"], ["me"], ["viewer"])
    output = output_from_schema(output_schema)
    return Draft(
        source=Source.GRAPHQL, name=name, verb=verb, entity=entity, side_effect=effect, location=endpoint,
        description=description, params=tuple(params),
        output=OutputSchema(schema_=output.schema_, classes=output.classes, source_paths=(f"$.data.{name}",)),
        binding=GraphQlBinding(endpoint=endpoint, document=document, variables=variables),
        identity=IdentityMode.PERSON_SESSION if effect.is_write or personal else IdentityMode.AGENT,
        auth=AuthRequirement.SESSION if personal else AuthRequirement.NONE,
        origins=(endpoint,), variant=variant, tags=("flagged-description",) if flagged else (),
        pin=tool_pin(origin_of(endpoint), f"{kind}.{name}", field.get("args") or [],
                     str(field.get("description") or "")),
    )


def graphql_drafts(schema: Mapping[str, Any], *, endpoint: str,
                   classifier: SideEffectClassifier | None = None) -> tuple[list[Draft], list[str]]:
    """``(drafts, problems)`` for the query and mutation root fields."""

    types = _Types(schema)
    drafts: list[Draft] = []
    problems: list[str] = []
    for kind, root in (("query", schema.get("queryType")), ("mutation", schema.get("mutationType"))):
        entry = types.by_name.get((root or {}).get("name", ""), {})
        for field in (entry.get("fields") or ())[:MAX_FIELDS]:
            if str(field.get("name", "")).startswith("__"):
                continue
            try:
                draft = _draft(types, field, kind, endpoint, classifier)
            except (ValueError, TypeError, KeyError, AttributeError) as error:
                draft = f"{type(error).__name__}: {error}"
            if isinstance(draft, str):
                problems.append(f"graphql:{clean(field.get('name'), 80)}: {clean(draft, 200)}")
            else:
                drafts.append(draft)
    return drafts, problems
