"""A small GraphQL executor on the standard library: queries, mutations, variables,
aliases, fragments, ``@include``/``@skip`` and introspection. It exists because the
testbed must run without extra dependencies; it covers what clients and agents send,
not the whole specification.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

MAX_DEPTH = 24
TOKEN = re.compile(
    r'\s+|,|#[^\n]*|(?P<block>"""[\s\S]*?""")|(?P<string>"(?:\\.|[^"\\\n])*")|(?P<number>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)'
    r"|(?P<name>[_A-Za-z][_0-9A-Za-z]*)|(?P<punct>\.\.\.|[!$():=@\[\]{}|&])|(?P<bad>.)"
)
SCALARS = ("String", "Int", "Float", "Boolean", "ID")


class GraphQLError(Exception):
    pass


@dataclass
class Var:
    name: str


@dataclass
class Field:
    alias: str
    name: str
    args: dict[str, Any]
    directives: list[tuple[str, dict[str, Any]]]
    selections: list[Any]


@dataclass
class Spread:
    name: str
    directives: list[tuple[str, dict[str, Any]]]


@dataclass
class Inline:
    on: str | None
    directives: list[tuple[str, dict[str, Any]]]
    selections: list[Any]


@dataclass
class Operation:
    kind: str
    name: str | None
    defaults: dict[str, Any]
    required: list[str]
    selections: list[Any]


@dataclass
class Document:
    operations: list[Operation] = field(default_factory=list)
    fragments: dict[str, tuple[str, list[Any]]] = field(default_factory=dict)


class _Parser:
    def __init__(self, source: str) -> None:
        self.tokens: list[tuple[str, str]] = []
        for match in TOKEN.finditer(source):
            kind = match.lastgroup
            if kind == "bad":
                raise GraphQLError(f"Syntax Error: unexpected character {match.group()!r}")
            if kind:
                self.tokens.append((kind, match.group()))
        self.pos = 0
        self.depth = 0

    def peek(self) -> str:
        return self.tokens[self.pos][1] if self.pos < len(self.tokens) else ""

    def next(self) -> tuple[str, str]:
        if self.pos >= len(self.tokens):
            raise GraphQLError("Syntax Error: unexpected end of document")
        token = self.tokens[self.pos]
        self.pos += 1
        return token

    def expect(self, value: str) -> None:
        _, token = self.next()
        if token != value:
            raise GraphQLError(f"Syntax Error: expected {value!r}, found {token!r}")

    def name(self) -> str:
        kind, token = self.next()
        if kind != "name":
            raise GraphQLError(f"Syntax Error: expected a name, found {token!r}")
        return token

    def document(self) -> Document:
        doc = Document()
        while self.peek():
            if self.peek() == "fragment":
                self.next()
                fragment = self.name()
                self.expect("on")
                on = self.name()
                self.directives()
                doc.fragments[fragment] = (on, self.selection_set())
            elif self.peek() == "{":
                doc.operations.append(Operation("query", None, {}, [], self.selection_set()))
            else:
                kind = self.name()
                if kind not in ("query", "mutation", "subscription"):
                    raise GraphQLError(f"Syntax Error: unknown operation {kind!r}")
                name = self.name() if self.peek() not in ("(", "{", "@") else None
                defaults, required = self.variable_definitions()
                self.directives()
                doc.operations.append(Operation(kind, name, defaults, required, self.selection_set()))
        if not doc.operations:
            raise GraphQLError("No operation in the document")
        return doc

    def variable_definitions(self) -> tuple[dict[str, Any], list[str]]:
        defaults: dict[str, Any] = {}
        required: list[str] = []
        if self.peek() != "(":
            return defaults, required
        self.next()
        while self.peek() != ")":
            self.expect("$")
            name = self.name()
            self.expect(":")
            type_ref = self.type_ref()
            if self.peek() == "=":
                self.next()
                defaults[name] = self.value()
            elif type_ref.endswith("!"):
                required.append(name)
        self.next()
        return defaults, required

    def type_ref(self) -> str:
        if self.peek() == "[":
            self.next()
            inner = "[" + self.type_ref()
            self.expect("]")
            inner += "]"
        else:
            inner = self.name()
        if self.peek() == "!":
            self.next()
            inner += "!"
        return inner

    def value(self) -> Any:
        kind, token = self.next()
        if token == "$":
            return Var(self.name())
        if kind == "number":
            return float(token) if any(c in token for c in ".eE") else int(token)
        if kind == "string":
            return json.loads(token)
        if kind == "block":
            return token[3:-3].strip()
        if token == "[":
            items = []
            while self.peek() != "]":
                items.append(self.value())
            self.next()
            return items
        if token == "{":
            obj = {}
            while self.peek() != "}":
                key = self.name()
                self.expect(":")
                obj[key] = self.value()
            self.next()
            return obj
        if kind == "name":
            return {"true": True, "false": False, "null": None}.get(token, token)
        raise GraphQLError(f"Syntax Error: unexpected {token!r}")

    def arguments(self) -> dict[str, Any]:
        args: dict[str, Any] = {}
        if self.peek() == "(":
            self.next()
            while self.peek() != ")":
                name = self.name()
                self.expect(":")
                args[name] = self.value()
            self.next()
        return args

    def directives(self) -> list[tuple[str, dict[str, Any]]]:
        found = []
        while self.peek() == "@":
            self.next()
            found.append((self.name(), self.arguments()))
        return found

    def selection_set(self) -> list[Any]:
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise GraphQLError("Query is too deep")
        self.expect("{")
        selections: list[Any] = []
        while self.peek() != "}":
            if self.peek() == "...":
                self.next()
                if self.peek() == "on":
                    self.next()
                    on = self.name()
                    directives = self.directives()
                    selections.append(Inline(on, directives, self.selection_set()))
                elif self.peek() in ("@", "{"):
                    directives = self.directives()
                    selections.append(Inline(None, directives, self.selection_set()))
                else:
                    selections.append(Spread(self.name(), self.directives()))
                continue
            name = self.name()
            alias = name
            if self.peek() == ":":
                self.next()
                name = self.name()
            args = self.arguments()
            directives = self.directives()
            children = self.selection_set() if self.peek() == "{" else []
            selections.append(Field(alias, name, args, directives, children))
        self.next()
        self.depth -= 1
        return selections


def parse(source: str) -> Document:
    return _Parser(source).document()


def named_type(type_ref: str) -> str:
    return type_ref.strip("[]!")


@dataclass(frozen=True)
class SchemaField:
    type: str
    args: dict[str, str] = field(default_factory=dict)
    description: str = ""


@dataclass
class Schema:
    """Object types as ``{type: {field: SchemaField}}``; root types are Query and Mutation."""

    types: dict[str, dict[str, SchemaField]]
    descriptions: dict[str, str] = field(default_factory=dict)

    def type_object(self, type_ref: str) -> dict[str, Any]:
        """The introspection ``__Type`` for a type reference such as ``[Event!]!``."""
        if type_ref.endswith("!"):
            return {"__typename": "__Type", "kind": "NON_NULL", "name": None, "ofType": self.type_object(type_ref[:-1])}
        if type_ref.startswith("["):
            return {"__typename": "__Type", "kind": "LIST", "name": None, "ofType": self.type_object(type_ref[1:-1])}
        if type_ref in SCALARS:
            return {"__typename": "__Type", "kind": "SCALAR", "name": type_ref, "ofType": None}
        return _LazyType(self, type_ref)

    def full_type(self, name: str) -> dict[str, Any] | None:
        base = {"__typename": "__Type", "name": name, "ofType": None, "description": self.descriptions.get(name),
                "inputFields": None, "enumValues": None, "possibleTypes": None, "interfaces": None, "fields": None}
        if name in SCALARS:
            return {**base, "kind": "SCALAR"}
        if name not in self.types:
            return None
        fields = [
            {
                "__typename": "__Field", "name": fname, "description": f.description or None, "isDeprecated": False,
                "deprecationReason": None, "type": self.type_object(f.type),
                "args": [
                    {"__typename": "__InputValue", "name": a, "description": None, "defaultValue": None,
                     "type": self.type_object(t)}
                    for a, t in f.args.items()
                ],
            }
            for fname, f in self.types[name].items()
        ]
        return {**base, "kind": "OBJECT", "fields": fields, "interfaces": []}

    def introspection(self) -> dict[str, Any]:
        names = [*self.types, *SCALARS]
        directives = [
            {"__typename": "__Directive", "name": n, "description": None, "isRepeatable": False,
             "locations": ["FIELD", "FRAGMENT_SPREAD", "INLINE_FRAGMENT"],
             "args": [{"__typename": "__InputValue", "name": "if", "description": None, "defaultValue": None,
                       "type": self.type_object("Boolean!")}]}
            for n in ("include", "skip")
        ]
        return {
            "__typename": "__Schema", "description": None,
            "queryType": {"__typename": "__Type", "name": "Query", "kind": "OBJECT"},
            "mutationType": {"__typename": "__Type", "name": "Mutation", "kind": "OBJECT"} if "Mutation" in self.types else None,
            "subscriptionType": None,
            "types": [self.full_type(n) for n in names],
            "directives": directives,
        }


class _LazyType(dict):
    """A named type reference that expands to its full definition only when fields are asked."""

    def __init__(self, schema: Schema, name: str) -> None:
        super().__init__(__typename="__Type", kind="OBJECT", name=name, ofType=None)
        self.schema = schema

    def get(self, key: str, default: Any = None) -> Any:
        if key in self:
            return dict.__getitem__(self, key)
        full = self.schema.full_type(self["name"]) or {}
        return full.get(key, default)


Resolver = Callable[[dict[str, Any]], Any]


class Executor:
    def __init__(self, schema: Schema, resolvers: dict[str, dict[str, Resolver]]) -> None:
        self.schema = schema
        self.resolvers = resolvers

    def execute(self, query: str, variables: dict[str, Any] | None = None, operation_name: str | None = None) -> dict[str, Any]:
        try:
            document = parse(query)
            operation = self._pick(document, operation_name)
            values = {**operation.defaults, **(variables or {})}
            missing = [n for n in operation.required if values.get(n) is None]
            if missing:
                raise GraphQLError(f"Variable ${missing[0]} of required type was not provided.")
            root = "Query" if operation.kind == "query" else "Mutation"
            if operation.kind == "subscription" or root not in self.schema.types:
                raise GraphQLError(f"Operation {operation.kind} is not supported")
        except GraphQLError as exc:
            return {"errors": [{"message": str(exc)}]}
        errors: list[dict[str, Any]] = []
        data = self._root(root, operation.selections, document, values, errors)
        return {"data": data, **({"errors": errors} if errors else {})}

    @staticmethod
    def _pick(document: Document, name: str | None) -> Operation:
        if name:
            for op in document.operations:
                if op.name == name:
                    return op
            raise GraphQLError(f"Unknown operation named {name!r}")
        if len(document.operations) > 1:
            raise GraphQLError("Must provide operationName when the document has several operations")
        return document.operations[0]

    def _resolve_value(self, value: Any, values: dict[str, Any]) -> Any:
        if isinstance(value, Var):
            return values.get(value.name)
        if isinstance(value, list):
            return [self._resolve_value(v, values) for v in value]
        if isinstance(value, dict):
            return {k: self._resolve_value(v, values) for k, v in value.items()}
        return value

    def _included(self, directives: list[tuple[str, dict[str, Any]]], values: dict[str, Any]) -> bool:
        for name, args in directives:
            condition = bool(self._resolve_value(args.get("if"), values))
            if (name == "skip" and condition) or (name == "include" and not condition):
                return False
        return True

    def _fields(
        self, selections: list[Any], type_name: str, document: Document, values: dict[str, Any], seen: set[str]
    ) -> list[Field]:
        fields: list[Field] = []
        for selection in selections:
            if not self._included(selection.directives, values):
                continue
            if isinstance(selection, Field):
                fields.append(selection)
            elif isinstance(selection, Inline):
                if selection.on in (None, type_name):
                    fields += self._fields(selection.selections, type_name, document, values, seen)
            elif selection.name not in seen:
                seen.add(selection.name)
                on, inner = document.fragments.get(selection.name, ("", []))
                if on == type_name:
                    fields += self._fields(inner, type_name, document, values, seen)
        return fields

    def _root(
        self, root: str, selections: list[Any], document: Document, values: dict[str, Any], errors: list[dict[str, Any]]
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for selected in self._fields(selections, root, document, values, set()):
            key = selected.alias
            if selected.name == "__typename":
                out[key] = root
                continue
            if root == "Query" and selected.name == "__schema":
                out[key] = self._complete_meta(self.schema.introspection(), selected.selections, document, values, 0)
                continue
            if root == "Query" and selected.name == "__type":
                name = str(self._resolve_value(selected.args.get("name"), values))
                out[key] = self._complete_meta(self.schema.full_type(name), selected.selections, document, values, 0)
                continue
            definition = self.schema.types[root].get(selected.name)
            if definition is None:
                errors.append({"message": f'Cannot query field "{selected.name}" on type "{root}".'})
                continue
            args = {k: self._resolve_value(v, values) for k, v in selected.args.items()}
            try:
                self._check_args(selected.name, definition, args)
                result = self.resolvers[root][selected.name](args)
            except GraphQLError as exc:
                errors.append({"message": str(exc), "path": [key]})
                out[key] = None
                continue
            out[key] = self._complete(result, definition.type, selected.selections, document, values, errors, 0)
        return out

    @staticmethod
    def _check_args(name: str, definition: SchemaField, args: dict[str, Any]) -> None:
        unknown = set(args) - set(definition.args)
        if unknown:
            raise GraphQLError(f'Unknown argument "{sorted(unknown)[0]}" on field "{name}".')
        for arg, type_ref in definition.args.items():
            value = args.get(arg)
            if value is None:
                if type_ref.endswith("!"):
                    raise GraphQLError(f'Field "{name}" argument "{arg}" of type "{type_ref}" is required.')
                continue
            base = named_type(type_ref)
            if base == "Int" and (not isinstance(value, int) or isinstance(value, bool)):
                raise GraphQLError(f'Argument "{arg}" must be an Int.')
            if base in ("String", "ID"):
                args[arg] = str(value)

    def _complete(
        self, value: Any, type_ref: str, selections: list[Any], document: Document, values: dict[str, Any],
        errors: list[dict[str, Any]], depth: int,
    ) -> Any:
        if value is None:
            return None
        bare = type_ref[:-1] if type_ref.endswith("!") else type_ref
        if bare.startswith("["):
            return [self._complete(v, bare[1:-1], selections, document, values, errors, depth) for v in value]
        if bare not in self.schema.types:
            return value
        if not selections:
            errors.append({"message": f'Field of type "{type_ref}" must have a selection of subfields.'})
            return None
        out: dict[str, Any] = {}
        for selected in self._fields(selections, bare, document, values, set()):
            if selected.name == "__typename":
                out[selected.alias] = bare
                continue
            definition = self.schema.types[bare].get(selected.name)
            if definition is None:
                errors.append({"message": f'Cannot query field "{selected.name}" on type "{bare}".'})
                continue
            out[selected.alias] = self._complete(
                value.get(selected.name), definition.type, selected.selections, document, values, errors, depth + 1
            )
        return out

    def _complete_meta(
        self, value: Any, selections: list[Any], document: Document, values: dict[str, Any], depth: int
    ) -> Any:
        if value is None or depth > MAX_DEPTH:
            return None
        if isinstance(value, list):
            return [self._complete_meta(v, selections, document, values, depth) for v in value]
        if not isinstance(value, dict) or not selections:
            return value
        type_name = str(value.get("__typename"))
        return {
            selected.alias: type_name
            if selected.name == "__typename"
            else self._complete_meta(value.get(selected.name), selected.selections, document, values, depth + 1)
            for selected in self._fields(selections, type_name, document, values, set())
        }
