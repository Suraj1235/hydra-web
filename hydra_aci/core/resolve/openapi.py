"""OpenAPI 3.x and Swagger 2 documents as L4 drafts.

Why: the publisher's contract (operation ids, typed parameters, response
schemas, security) becomes commands with no page at all. Credentials in the
security scheme never become parameters; sign-in operations are left to the
access subsystem; only local ``$ref``s are followed, to a bounded depth.
A required query parameter is in the URL template; an optional one is added by
the executor from its ``QueryParam``/``BodyPath`` mapping only when given.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import yaml

from ..ports import SideEffectClassifier
from ..schema import (AuthRequirement, BodyPath, BodyTemplate, DescriptorState, FieldRef, HttpBinding, IdentityMode,
                      Method, OutputSchema, Pagination, Param, QueryParam, Source, SourcePolicy, TokenPos, UrlToken,
                      constants, origin_of, site_key, thaw_json, tool_pin)
from .effects import classify
from .mcp_servers import output_from_schema
from .names import derive_operation
from .records import Draft
from .schemas import is_secret_field, pointer, resolve, safe_schema, without_credentials
from .text import NAME_MAX, PARAM_DESCRIPTION_MAX, clean, input_name, strip_instructions, words

MAX_OPERATIONS = 200
_METHODS = ("get", "post", "put", "patch", "delete")
_AUTH_HEADERS = frozenset({"authorization", "cookie", "x-api-key", "api-key", "x-auth-token", "proxy-authorization"})
_SEARCH_INPUTS = frozenset({"q", "query", "search", "keyword", "keywords", "filter", "filters", "term"})


def parse_document(content: bytes) -> Mapping[str, Any] | None:
    """A JSON or YAML OpenAPI/Swagger document, or ``None``."""

    if len(content) > constants.FETCH_MAX_BYTES:
        return None
    try:
        data = json.loads(content)
    except ValueError:
        try:
            data = yaml.safe_load(content)
        except (yaml.YAMLError, RecursionError, ValueError):
            return None
    if not isinstance(data, Mapping) or not isinstance(data.get("paths"), Mapping):
        return None
    return data if str(data.get("openapi", "")).startswith("3") or str(data.get("swagger", "")) == "2.0" else None


def _server_url(spec: Mapping[str, Any], scope: Mapping[str, Any], spec_url: str) -> str:
    """The API base: operation, path or document servers, resolved against the spec."""

    if "swagger" in spec:
        parts = urlsplit(spec_url)
        scheme = next((s for s in spec.get("schemes") or () if s in ("https", "http")), parts.scheme)
        host = spec.get("host") or parts.netloc
        return f"{scheme}://{host}{spec.get('basePath') or ''}".rstrip("/")
    servers = scope.get("servers") or spec.get("servers") or []
    for server in servers:
        if not isinstance(server, Mapping) or not isinstance(server.get("url"), str):
            continue
        url = server["url"].strip()
        for name, variable in (server.get("variables") or {}).items():
            if isinstance(variable, Mapping) and "default" in variable:
                url = url.replace("{" + str(name) + "}", str(variable["default"]))
        absolute = urljoin(spec_url, url)
        if urlsplit(absolute).scheme in ("http", "https") and "{" not in absolute:
            return absolute.split("?", 1)[0].rstrip("/")
    return urljoin(spec_url, "/").rstrip("/")


def _auth(spec: Mapping[str, Any], operation: Mapping[str, Any]) -> AuthRequirement:
    requirements = operation["security"] if "security" in operation else spec.get("security")
    if not isinstance(requirements, list) or not requirements or {} in requirements:
        return AuthRequirement.NONE
    components = spec.get("components") or {}
    schemes = components.get("securitySchemes") or spec.get("securityDefinitions") or {}
    kinds = {str((schemes.get(name) or {}).get("type", "")).lower()
             for item in requirements if isinstance(item, Mapping) for name in item}
    if kinds & {"oauth2", "openidconnect"}:
        return AuthRequirement.OAUTH
    if "apikey" in kinds:
        return AuthRequirement.API_KEY
    return AuthRequirement.SESSION


def _ref_name(node: Any) -> str | None:
    if isinstance(node, Mapping) and isinstance(node.get("$ref"), str):
        return node["$ref"].rsplit("/", 1)[-1]
    return None


def _json_content(content: Any) -> tuple[str, Any] | None:
    if not isinstance(content, Mapping):
        return None
    for media, value in content.items():
        kind = str(media).split(";")[0].strip().lower()
        if (kind == "application/json" or kind.endswith("+json")) and isinstance(value, Mapping):
            return str(media).split(";")[0], value.get("schema")
    return None


def _response(spec: Mapping[str, Any], operation: Mapping[str, Any]) -> tuple[Any, bool, str | None, str | None]:
    """``(schema, is_collection, items_path, entity_hint)`` of the first 2xx JSON reply."""

    responses = operation.get("responses") or {}
    for code in ("200", "201", "202", "203", "2XX", "default"):
        reply = resolve(responses.get(code) or responses.get(int(code) if code.isdigit() else code), spec)
        if not reply:
            continue
        found = _json_content(reply.get("content"))
        schema = found[1] if found else reply.get("schema")
        if schema is None:
            continue
        hint = _ref_name(schema)
        body = resolve(schema, spec)
        if body.get("type") == "array":
            return schema, True, "$", _ref_name(body.get("items")) or hint
        for name, sub in (body.get("properties") or {}).items():
            inner = resolve(sub, spec)
            if inner.get("type") == "array" and re.fullmatch(r"[\w-]+", str(name)):
                return schema, True, f"$.{name}", _ref_name(inner.get("items")) or str(name)
        return schema, False, None, hint
    return None, False, None, None


def _pagination(query: set[str], output: Mapping[str, Any], items: str | None) -> Pagination | None:
    """Only server-declared cursors or links (SCH-12)."""

    properties = output.get("properties") or {}
    cursor = next((p for p in ("cursor", "page_token", "after", "next_token") if p in query), None)
    declared = next((p for p in ("next_cursor", "nextCursor", "next_page_token", "nextPageToken") if p in properties),
                    None)
    if cursor and declared:
        return Pagination(style="cursor", next_path=f"$.{declared}", cursor_param=cursor, items_path=items)
    if "next" in properties and properties["next"].get("format") == "uri":
        return Pagination(style="next_url", next_path="$.next", items_path=items)
    if "page" in query and {"total_pages", "totalPages"} & set(properties):
        return Pagination(style="page_param", cursor_param="page", items_path=items)
    return None


def _parameters(spec: Mapping[str, Any], path_item: Mapping[str, Any],
                operation: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    merged: dict[tuple[str, str], Mapping[str, Any]] = {}
    for source in (path_item.get("parameters"), operation.get("parameters")):
        for raw in source or ():
            item = resolve(raw, spec)
            if item.get("name") and item.get("in"):
                merged[(str(item["name"]), str(item["in"]))] = item
    return list(merged.values())


def _param_schema(spec: Mapping[str, Any], item: Mapping[str, Any]) -> Any:
    if "schema" in item:
        return item["schema"]
    content = _json_content(item.get("content"))
    if content:
        return content[1]
    return {k: item[k] for k in ("type", "format", "enum", "items", "minimum", "maximum", "default") if k in item}


class _Builder:
    """Parameters and request parts of one operation."""

    def __init__(self, spec: Mapping[str, Any]) -> None:
        self.spec = spec
        self.params: list[Param] = []
        self.taken: set[str] = set()
        self.path_names: dict[str, str] = {}
        self.query: list[str] = []
        self.headers: dict[str, str] = {}
        self.body: dict[str, str] = {}
        self.content_type = ""
        self.blocked = ""

    def add(self, wire: str, schema: Any, *, required: bool, description: Any, ref: FieldRef | None) -> str:
        ty = safe_schema(schema, self.spec)
        name = input_name(wire, self.taken)
        chosen = "enum" in ty or wire == "id" or wire.endswith(("_id", "Id", "ID"))
        self.params.append(Param(
            name=name, ty=ty, required=required, maps_to=(ref,) if ref else (),
            description=strip_instructions(description, PARAM_DESCRIPTION_MAX)[0],
            source_policy=SourcePolicy.PAGE_OPTION if chosen else SourcePolicy.GOAL,
        ))
        return name

    def add_parameter(self, item: Mapping[str, Any], path: str) -> None:
        wire, where = str(item["name"]), str(item["in"])
        required = bool(item.get("required")) or where == "path"
        schema, description = _param_schema(self.spec, item), item.get("description")
        if where != "formData" and is_secret_field(wire, resolve(schema, self.spec)):
            if required and wire.lower() not in _AUTH_HEADERS:  # auth headers are the vault's job
                self.blocked = self.blocked or "needs a credential as an argument"
            return
        if where == "path":
            segments = [s for s in urlsplit(path).path.split("/") if s]
            index = next((i for i, s in enumerate(segments) if "{" + wire + "}" in s), 0)
            self.path_names[wire] = self.add(wire, schema, required=True, description=description,
                                             ref=UrlToken(position=TokenPos(part="path", index=index)))
        elif where == "query":
            name = self.add(wire, schema, required=required, description=description, ref=QueryParam(key=wire))
            if required:
                self.query.append(f"{quote(wire)}={{{name}}}")
        elif where == "header" and required and wire.lower() not in _AUTH_HEADERS:
            name = self.add(wire, schema, required=True, description=description, ref=None)
            self.headers[wire] = "{" + name + "}"
        elif where == "body":  # Swagger 2
            self.add_body(schema, "application/json", required=required)
        elif where == "formData":
            self.add_field(wire, schema, required=required, description=description,
                           content_type="application/x-www-form-urlencoded")

    def add_field(self, wire: str, schema: Any, *, required: bool, description: Any, content_type: str) -> None:
        ty, nested = without_credentials(safe_schema(schema, self.spec))
        if is_secret_field(wire, resolve(schema, self.spec)) or nested:
            if required:
                self.blocked = "sends a credential (sign-in belongs to access)"
            return
        safe = f".{wire}" if re.fullmatch(r"[\w-]+", wire) else "['" + wire.replace("\\", "").replace("'", "") + "']"
        name = self.add(wire, ty, required=required, description=description,
                        ref=BodyPath(path=f"${safe}"))
        self.content_type = content_type
        if required:
            self.body[wire] = "{" + name + "}"

    def add_body(self, schema: Any, content_type: str, *, required: bool) -> None:
        body = resolve(schema, self.spec)
        properties = body.get("properties")
        if isinstance(properties, Mapping) and properties:
            needed = set(body.get("required") or ())
            for wire, sub in list(properties.items())[:32]:
                inner = resolve(sub, self.spec)
                if inner.get("readOnly"):
                    continue
                self.add_field(str(wire), sub, required=wire in needed, description=inner.get("description"),
                               content_type=content_type)
            return
        ty, nested = without_credentials(safe_schema(schema, self.spec))
        if nested or is_secret_field("body", body):
            self.blocked = "sends a credential (sign-in belongs to access)"
            return
        name = self.add("body", ty, required=required, description="Request body", ref=BodyPath(path="$"))
        self.content_type = content_type
        self.body = {"": "{" + name + "}"}

    def request_body(self) -> BodyTemplate | None:
        if not self.content_type:
            return None
        template: Any = self.body.get("") if set(self.body) == {""} else dict(self.body)
        return BodyTemplate(content_type=self.content_type, template=template)


def _draft(spec: Mapping[str, Any], spec_url: str, path: str, method: str, path_item: Mapping[str, Any],
           operation: Mapping[str, Any], classifier: SideEffectClassifier | None, site: str) -> Draft | str:
    base = _server_url(spec, operation if operation.get("servers") else path_item, spec_url)
    full_path = urlsplit(base).path + path
    builder = _Builder(spec)
    for item in _parameters(spec, path_item, operation):
        builder.add_parameter(item, full_path)
    for wire in re.findall(r"\{([^{}]+)\}", path):  # an undeclared path slot is still an input
        if wire not in builder.path_names:
            builder.add_parameter({"name": wire, "in": "path", "schema": {"type": "string"}}, full_path)
    request_body = resolve(operation.get("requestBody"), spec)
    content = request_body.get("content") or {}
    if content:
        picked = _json_content(content)
        if picked is None:
            picked = next(((m, (v or {}).get("schema")) for m, v in content.items()
                           if str(m).startswith(("application/x-www-form-urlencoded", "multipart/form-data"))), None)
        if picked is None:
            return "unsupported request body type"
        builder.add_body(picked[1], picked[0].split(";")[0], required=bool(request_body.get("required")))
    if builder.blocked:
        return builder.blocked

    url = base + path
    for wire, name in builder.path_names.items():
        url = url.replace("{" + wire + "}", "{" + name + "}")
    if builder.query:
        url += "?" + "&".join(builder.query)
    schema, collection, items, hint = _response(spec, operation)
    output = output_from_schema(safe_schema(schema, spec) if schema is not None else None)
    if items:
        output = OutputSchema(schema_=output.schema_, classes=output.classes, source_paths=(items,))

    operation_id = clean(operation.get("operationId"), NAME_MAX)
    fallback = f"{method}_{'_'.join(words(path)) or 'root'}"
    name = operation_id or fallback
    summary, _ = strip_instructions(operation.get("summary"))
    detail, flagged = strip_instructions(operation.get("description"))
    description = " ".join(part for part in (summary, detail) if part)
    effect = classify(classifier, method=method.upper(), url=base + path, name=operation_id, path=path,
                      text=description, params=[p.name for p in builder.params], collection=collection)
    query_inputs = {m.key.lower() for p in builder.params for m in p.maps_to if isinstance(m, QueryParam)}
    optional_query = any(not p.required and any(isinstance(m, QueryParam) for m in p.maps_to) for p in builder.params)
    verb, entity, variant = derive_operation(
        operation_id, method=method.upper(), path=path, write=effect.is_write, collection=collection,
        filtered=bool(query_inputs & _SEARCH_INPUTS) or optional_query, entity_hint=hint,
        inputs=tuple(p.name for p in builder.params))
    auth = _auth(spec, operation)
    binding = HttpBinding(
        method=Method(method.upper()), url=url, headers=builder.headers, body=builder.request_body(),
        pagination=_pagination(query_inputs, output.schema_, items) if method == "get" else None,
    )
    foreign = site_key(base) != site
    return Draft(
        source=Source.OPENAPI, name=name, verb=verb, entity=entity, side_effect=effect, location=spec_url,
        description=description, params=tuple(builder.params), output=output, binding=binding,
        identity=IdentityMode.PERSON_SESSION if effect.is_write or auth is not AuthRequirement.NONE
        else IdentityMode.AGENT,
        auth=auth, origins=(base,), variant=variant,
        state=DescriptorState.OBSERVED if foreign else DescriptorState.CANDIDATE,
        tags=(("other-owner",) if foreign else ()) + (("flagged-description",) if flagged else ()),
        pin=tool_pin(origin_of(base), name, {"method": method, "path": path,
                                              "params": {p.name: thaw_json(p.ty) for p in builder.params}},
                     str(operation.get("description") or "")),
        publisher_named=bool(operation_id),
    )


def openapi_drafts(spec: Mapping[str, Any], *, spec_url: str, site: str,
                   classifier: SideEffectClassifier | None = None) -> tuple[list[Draft], list[str]]:
    """``(drafts, problems)`` for every operation of one document."""

    drafts: list[Draft] = []
    problems: list[str] = []
    count = 0
    for path, raw in (spec.get("paths") or {}).items():
        path_item = resolve(raw, spec) if isinstance(raw, Mapping) and "$ref" in raw else raw
        if not isinstance(path, str) or not path.startswith("/") or not isinstance(path_item, Mapping):
            continue
        for extra in ("query", "additionalOperations"):
            if extra in path_item:
                problems.append(f"openapi:{path}: {extra} operations have no HTTP method in the schema yet")
        for method in _METHODS:
            operation = path_item.get(method)
            if not isinstance(operation, Mapping):
                continue
            count += 1
            if count > MAX_OPERATIONS:
                problems.append(f"openapi: only the first {MAX_OPERATIONS} operations were read")
                return drafts, problems
            try:
                draft = _draft(spec, spec_url, path, method, path_item, operation, classifier, site)
            except (ValueError, TypeError, KeyError, AttributeError) as error:
                draft = f"{type(error).__name__}: {error}"
            if isinstance(draft, str):
                problems.append(f"openapi:{method.upper()} {path}: {clean(draft, 200)}")
            else:
                drafts.append(draft)
    return drafts, problems


__all__ = ["parse_document", "openapi_drafts", "pointer"]
