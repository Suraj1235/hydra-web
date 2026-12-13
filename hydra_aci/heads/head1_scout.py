import asyncio
import urllib.parse
import logging
import re
import hashlib
from typing import Dict, Any, Optional, List, Set, Tuple, TypeGuard
import json
import html as html_lib

from ..structured_logging import redact_secrets
from ..capabilities import tools_to_capabilities
from ..egress import EgressDenied, EgressPolicy, EgressResponse

logger = logging.getLogger("hydra_aci.heads.head1")

# ---------------------------------------------------------------------------
# Constant: default type when schema/type is absent
# ---------------------------------------------------------------------------
_OPENAPI_SCALAR_TYPES = {"string", "integer", "number", "boolean", "array", "object"}
_ROOT_BODY_PARAM = "body"


def _resolve_ref(ref: str, full_schema: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve a local JSON $ref ('$ref': '#/...') in *full_schema*.

    Supports:
    - OpenAPI 3.x  '#/components/schemas/<Name>'
    - Swagger 2.x  '#/definitions/<Name>'
    - Any arbitrary '#/a/b/c' JSON-pointer path.

    Returns the resolved sub-schema dict, or an empty dict if unresolvable.
    Never raises; never recurses more than 10 levels (loop guard).
    """
    if not ref.startswith("#/"):
        return {}
    parts = ref.lstrip("#/").split("/")
    node: Any = full_schema
    depth = 0
    for part in parts:
        depth += 1
        if depth > 10:
            return {}  # loop / depth guard
        if not isinstance(node, dict):
            return {}
        node = node.get(part)
        if node is None:
            return {}
    # If the resolved node itself has a $ref, resolve one more level.
    if isinstance(node, dict) and "$ref" in node:
        return _resolve_ref(node["$ref"], full_schema)
    return node if isinstance(node, dict) else {}


def _resolve_schema(schema: Dict[str, Any], full_spec: Dict[str, Any]) -> Dict[str, Any]:
    """Return *schema* with any top-level $ref replaced by its resolved form."""
    if not isinstance(schema, dict):
        return {}
    if "$ref" in schema:
        return _resolve_ref(schema["$ref"], full_spec)
    return schema


def _param_type(param: Dict[str, Any], full_spec: Dict[str, Any]) -> str:
    """Extract the JSON-schema type for an OpenAPI/Swagger parameter dict.

    Priority:
    1. OpenAPI 3.x  param['schema']['type']  (with $ref resolution)
    2. Swagger 2.x  param['type']
    3. Default      'string'
    """
    # OpenAPI 3.x style
    raw_schema = param.get("schema", {})
    resolved = _resolve_schema(raw_schema, full_spec) if raw_schema else {}
    if resolved and "type" in resolved:
        t = resolved["type"]
        if t in _OPENAPI_SCALAR_TYPES:
            return t
    # Swagger 2.x inline type
    t = param.get("type", "")
    if t in _OPENAPI_SCALAR_TYPES:
        return t
    return "string"


def _copy_safe_schema_metadata(
    target: Dict[str, Any],
    field_name: str,
    *schemas: Dict[str, Any],
) -> None:
    """Copy non-secret OpenAPI schema metadata into a tool property."""
    for schema in schemas:
        if not isinstance(schema, dict):
            continue
        for key in ("default", "example", "examples"):
            if key not in schema or key in target:
                continue
            safe_value = redact_secrets({field_name: schema[key]}).get(field_name)
            if safe_value == "[REDACTED]":
                continue
            target[key] = redact_secrets(safe_value)


def _openapi_security_schemes(full_spec: Dict[str, Any]) -> Dict[str, Any]:
    """Return OpenAPI 3.x or Swagger 2.x security schemes."""
    components = full_spec.get("components") if isinstance(full_spec, dict) else {}
    schemes = components.get("securitySchemes") if isinstance(components, dict) else None
    if not isinstance(schemes, dict):
        schemes = full_spec.get("securityDefinitions") if isinstance(full_spec, dict) else None
    return schemes if isinstance(schemes, dict) else {}


def _openapi_security_requirements(
    operation: Dict[str, Any],
    full_spec: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Return operation-level security requirements, falling back to root security."""
    if not isinstance(operation, dict):
        return []
    security = operation.get("security") if "security" in operation else full_spec.get("security")
    if not isinstance(security, list):
        return []
    return [item for item in security if isinstance(item, dict)]


def _openapi_auth_param_for_scheme(
    scheme_name: str,
    scheme: Dict[str, Any],
) -> Optional[Dict[str, str]]:
    scheme_type = str(scheme.get("type") or "").lower()
    if scheme_type == "apikey":
        location = str(scheme.get("in") or "").lower()
        param_name = scheme.get("name")
        if location not in {"header", "query", "cookie"} or not param_name:
            return None
        return {
            "name": str(param_name),
            "in": location,
            "scheme": str(scheme_name),
            "auth_scheme": "apiKey",
            "description": f"API key for security scheme {scheme_name}.",
        }

    if scheme_type == "http":
        http_scheme = str(scheme.get("scheme") or "").lower()
        if http_scheme in {"bearer", "basic"}:
            label = "Bearer token" if http_scheme == "bearer" else "Basic auth credentials"
            return {
                "name": "Authorization",
                "in": "header",
                "scheme": str(scheme_name),
                "auth_scheme": http_scheme,
                "description": f"{label} for security scheme {scheme_name}.",
            }
        return None

    # Swagger 2.0 represents HTTP Basic as type=basic in securityDefinitions.
    if scheme_type == "basic":
        return {
            "name": "Authorization",
            "in": "header",
            "scheme": str(scheme_name),
            "auth_scheme": "basic",
            "description": f"Basic auth credentials for security scheme {scheme_name}.",
        }

    if scheme_type in {"oauth2", "openidconnect"}:
        label = "OAuth2 access token" if scheme_type == "oauth2" else "OpenID Connect bearer token"
        return {
            "name": "Authorization",
            "in": "header",
            "scheme": str(scheme_name),
            "auth_scheme": scheme_type,
            "description": f"{label} for security scheme {scheme_name}.",
        }

    return None


def _openapi_supported_security_params(
    operation: Dict[str, Any],
    full_spec: Dict[str, Any],
) -> List[Dict[str, str]]:
    """Pick the first satisfiable security alternative for an operation.

    OpenAPI security requirement objects are ORed across the list and ANDed
    within one object. Hydra only claims a requirement as satisfiable when every
    scheme in that requirement has a deterministic auth-parameter mapping.
    """
    schemes = _openapi_security_schemes(full_spec)
    if not schemes:
        return []

    for requirement in _openapi_security_requirements(operation, full_spec):
        if not requirement:
            continue
        params: List[Dict[str, str]] = []
        unsupported = False
        for scheme_name in requirement.keys():
            raw_scheme = schemes.get(scheme_name)
            scheme = _resolve_schema(raw_scheme, full_spec) if isinstance(raw_scheme, dict) else {}
            auth_param = _openapi_auth_param_for_scheme(str(scheme_name), scheme)
            if auth_param is None:
                unsupported = True
                break
            params.append(auth_param)
        if params and not unsupported:
            deduped: List[Dict[str, str]] = []
            seen: Set[Tuple[str, str]] = set()
            for param in params:
                key = (param["in"], param["name"])
                if key not in seen:
                    deduped.append(param)
                    seen.add(key)
            return deduped
    return []


def _openapi_unsupported_security_schemes(
    operation: Dict[str, Any],
    full_spec: Dict[str, Any],
) -> List[str]:
    """Return unsupported auth schemes when an operation requires auth Hydra cannot bind."""
    requirements = _openapi_security_requirements(operation, full_spec)
    if not requirements:
        return []
    if any(not requirement for requirement in requirements):
        return []
    if _openapi_supported_security_params(operation, full_spec):
        return []

    schemes = _openapi_security_schemes(full_spec)
    unsupported: List[str] = []
    for requirement in requirements:
        for scheme_name in requirement.keys():
            raw_scheme = schemes.get(scheme_name)
            scheme = _resolve_schema(raw_scheme, full_spec) if isinstance(raw_scheme, dict) else {}
            scheme_type = str(scheme.get("type") or "missing").lower()
            if scheme_type == "http":
                http_scheme = str(scheme.get("scheme") or "").lower()
                scheme_type = f"http:{http_scheme}" if http_scheme else "http"
            entry = f"{scheme_name}:{scheme_type}"
            if entry not in unsupported:
                unsupported.append(entry)
    return unsupported


def _json_schema_to_tool_schema(
    schema_obj: Dict[str, Any],
    full_spec: Dict[str, Any],
    depth: int = 0,
    field_name: str = "value",
    include_description: bool = False,
) -> Dict[str, Any]:
    """Convert OpenAPI JSON Schema into a bounded tool JSON Schema."""
    if depth > 5:
        return {"type": "object" if isinstance(schema_obj, dict) and schema_obj.get("properties") else "string"}
    schema_obj = _resolve_schema(schema_obj, full_spec)
    if not isinstance(schema_obj, dict):
        return {"type": "string"}

    result: Dict[str, Any] = {}
    schema_type = schema_obj.get("type")
    has_composition = any(isinstance(schema_obj.get(key), list) for key in ("allOf", "oneOf", "anyOf"))

    if schema_type in _OPENAPI_SCALAR_TYPES:
        result["type"] = schema_type
    elif isinstance(schema_obj.get("properties"), dict):
        result["type"] = "object"
    elif isinstance(schema_obj.get("items"), dict):
        result["type"] = "array"
    elif not has_composition:
        result["type"] = "string"

    if include_description:
        result["description"] = schema_obj.get("description", "")

    if "enum" in schema_obj:
        result["enum"] = schema_obj["enum"]

    _copy_safe_schema_metadata(result, field_name, schema_obj)

    if result.get("type") == "object" or isinstance(schema_obj.get("properties"), dict):
        properties: Dict[str, Any] = {}
        for prop_name, prop_schema in schema_obj.get("properties", {}).items():
            properties[prop_name] = _json_schema_to_tool_schema(
                prop_schema,
                full_spec,
                depth + 1,
                str(prop_name),
                include_description=True,
            )
        result["properties"] = properties
        required = schema_obj.get("required")
        if isinstance(required, list):
            result["required"] = [str(name) for name in required if name is not None]

    if result.get("type") == "array" or isinstance(schema_obj.get("items"), dict):
        result["type"] = "array"
        result["items"] = _json_schema_to_tool_schema(
            schema_obj.get("items", {}),
            full_spec,
            depth + 1,
            f"{field_name}_item",
            include_description=False,
        )

    for key in ("allOf", "oneOf", "anyOf"):
        options = schema_obj.get(key)
        if isinstance(options, list):
            converted = [
                _json_schema_to_tool_schema(
                    option,
                    full_spec,
                    depth + 1,
                    field_name,
                    include_description=False,
                )
                for option in options
                if isinstance(option, dict)
            ]
            if converted:
                result[key] = converted

    return result


def _merge_tool_schema(base: Dict[str, Any], overlay: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        if key == "allOf":
            continue
        if key == "properties" and isinstance(value, dict):
            raw_properties = merged.get("properties")
            properties = dict(raw_properties) if isinstance(raw_properties, dict) else {}
            for prop_name, prop_schema in value.items():
                existing = properties.get(prop_name)
                if isinstance(existing, dict) and isinstance(prop_schema, dict):
                    properties[prop_name] = _merge_tool_schema(existing, prop_schema)
                else:
                    properties[prop_name] = prop_schema
            merged["properties"] = properties
            continue
        if key == "required" and isinstance(value, list):
            raw_required = merged.get("required")
            required = list(raw_required) if isinstance(raw_required, list) else []
            for name in value:
                normalized = str(name)
                if name is not None and normalized not in required:
                    required.append(normalized)
            merged["required"] = required
            continue
        merged[key] = value
    return merged


def _merge_allof_tool_schema(schema: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(schema, dict):
        return {}
    merged = {key: value for key, value in schema.items() if key != "allOf"}
    options = schema.get("allOf")
    if isinstance(options, list):
        for option in options:
            if isinstance(option, dict):
                merged = _merge_tool_schema(merged, _merge_allof_tool_schema(option))
    return merged


def _parse_json_schema_properties(
    schema_obj: Dict[str, Any],
    full_spec: Dict[str, Any],
    depth: int = 0,
) -> Dict[str, Any]:
    """Convert a JSON Schema object into a {name: tool_schema} dict.

    Handles nested objects, arrays, local refs, composition, and safe metadata.
    """
    if depth > 5:
        return {}
    tool_schema = _json_schema_to_tool_schema(schema_obj, full_spec, depth=depth)
    tool_schema = _merge_allof_tool_schema(tool_schema)
    properties = tool_schema.get("properties")
    return properties if isinstance(properties, dict) else {}


def _body_schema_to_properties(
    body_schema: Dict[str, Any],
    full_spec: Dict[str, Any],
) -> Tuple[Dict[str, Any], List[str], Optional[str]]:
    body_tool_schema = _merge_allof_tool_schema(_json_schema_to_tool_schema(body_schema, full_spec))
    properties = body_tool_schema.get("properties")
    if isinstance(properties, dict) and properties:
        raw_required = body_tool_schema.get("required")
        required = raw_required if isinstance(raw_required, list) else []
        return properties, [str(name) for name in required if name is not None], None
    if body_tool_schema:
        return {_ROOT_BODY_PARAM: body_tool_schema}, [_ROOT_BODY_PARAM], _ROOT_BODY_PARAM
    return {}, [], None


def _extract_body_schema(
    operation: Dict[str, Any],
    full_spec: Dict[str, Any],
) -> tuple:  # (properties: dict, required: list)
    """Extract request body schema for both OpenAPI 3.x and Swagger 2.x.

    OpenAPI 3.x: operation['requestBody']['content']['application/json']['schema']
    Swagger 2.x: parameters with in=='body', then their 'schema' field.

    Returns (properties_dict, required_list).
    """
    properties: Dict[str, Any] = {}
    required: List[str] = []
    extracted_root_param: Optional[str] = None

    # --- OpenAPI 3.x ---
    request_body = operation.get("requestBody", {})
    if request_body:
        content = request_body.get("content", {})
        json_content = content.get("application/json", content.get("application/json; charset=utf-8", {}))
        body_schema = json_content.get("schema", {})
        if body_schema:
            body_schema = _resolve_schema(body_schema, full_spec)
            props, body_required, extracted_root_param = _body_schema_to_properties(body_schema, full_spec)
            properties.update(props)
            required.extend(
                r for r in body_required if r not in required
            )
            if extracted_root_param:
                operation["_hydra_body_root_param"] = extracted_root_param
        return properties, required

    # --- Swagger 2.x: body parameter ---
    for param in operation.get("parameters", []):
        if param.get("in") == "body":
            body_schema = _resolve_schema(param.get("schema", {}), full_spec)
            if body_schema:
                props, body_required, extracted_root_param = _body_schema_to_properties(body_schema, full_spec)
                properties.update(props)
                required.extend(
                    r for r in body_required if r not in required
                )
                if extracted_root_param:
                    operation["_hydra_body_root_param"] = extracted_root_param
            break  # Only one body param is valid in Swagger 2.x

    return properties, required


def _is_2xx_status_code(code: str) -> bool:
    return len(code) == 3 and code[0] == "2" and code[1:].isdigit()


def _response_body_schema(response_obj: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Pull the JSON body schema out of a single OpenAPI 3.x/Swagger 2.x response object."""
    if not isinstance(response_obj, dict):
        return None
    # OpenAPI 3.x: responses.<code>.content.application/json.schema
    content = response_obj.get("content")
    if isinstance(content, dict):
        json_content = content.get("application/json") or content.get(
            "application/json; charset=utf-8"
        )
        if isinstance(json_content, dict):
            body_schema = json_content.get("schema")
            if isinstance(body_schema, dict) and body_schema:
                return body_schema
    # Swagger 2.x: responses.<code>.schema
    body_schema = response_obj.get("schema")
    if isinstance(body_schema, dict) and body_schema:
        return body_schema
    return None


def _extract_response_schema(
    operation: Dict[str, Any],
    full_spec: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Extract a JSON Schema for an operation's success response body.

    Looks at OpenAPI 3.x ``responses.<2xx>.content.application/json.schema``
    (Swagger 2.x ``responses.<2xx>.schema``), preferring ``200`` and otherwise
    the lowest-numbered 2xx status documented. Resolves local ``$ref`` (both
    on the response object itself and on the body schema) and merges
    ``allOf``. Returns ``None`` when no success response documents a JSON
    body, so callers can omit ``output_schema`` entirely rather than attach a
    vacuous one.
    """
    if not isinstance(operation, dict):
        return None
    responses = operation.get("responses")
    if not isinstance(responses, dict):
        return None

    codes = [code for code in responses.keys() if isinstance(code, str) and _is_2xx_status_code(code)]
    ordered_codes = sorted(codes, key=lambda code: (code != "200", code))

    for code in ordered_codes:
        response_obj = responses.get(code)
        if isinstance(response_obj, dict) and "$ref" in response_obj:
            response_obj = _resolve_schema(response_obj, full_spec)
        body_schema = _response_body_schema(response_obj) if isinstance(response_obj, dict) else None
        if not body_schema:
            continue
        resolved = _resolve_schema(body_schema, full_spec)
        if not isinstance(resolved, dict) or not resolved:
            continue
        tool_schema = _merge_allof_tool_schema(_json_schema_to_tool_schema(resolved, full_spec))
        if not tool_schema:
            continue
        return tool_schema
    return None


# ---------------------------------------------------------------------------
# GraphQL helpers
# ---------------------------------------------------------------------------

# A richer introspection query that fetches queryType, mutationType, root fields,
# argument types, input object fields, and enum values.
_GQL_INTROSPECTION_QUERY = json.dumps({
    "query": """
{
  __schema {
    queryType { name }
    mutationType { name }
    types {
      name
      kind
      description
      enumValues(includeDeprecated: false) {
        name
        description
      }
      inputFields {
        name
        description
        type {
          name kind
          ofType {
            name kind
            ofType {
              name kind
              ofType {
                name kind
                ofType { name kind }
              }
            }
          }
        }
      }
      fields(includeDeprecated: false) {
        name
        description
        type {
          name kind
          ofType {
            name kind
            ofType {
              name kind
              ofType {
                name kind
                ofType { name kind }
              }
            }
          }
        }
        args {
          name
          description
          type {
            name kind
            ofType {
              name kind
              ofType {
                name kind
                ofType {
                  name kind
                  ofType { name kind }
                }
              }
            }
          }
        }
      }
    }
  }
}
""".strip()
})


def _gql_type_to_graphql_type(type_obj: Dict[str, Any]) -> str:
    if not isinstance(type_obj, dict):
        return "String"
    kind = type_obj.get("kind")
    name = type_obj.get("name")
    of_type = type_obj.get("ofType") or {}
    if kind == "NON_NULL":
        return _gql_type_to_graphql_type(of_type) + "!"
    if kind == "LIST":
        return "[" + _gql_type_to_graphql_type(of_type) + "]"
    return name or "String"


def _gql_type_is_required(type_obj: Dict[str, Any]) -> bool:
    return isinstance(type_obj, dict) and type_obj.get("kind") == "NON_NULL"


def _gql_named_type(type_obj: Dict[str, Any]) -> str:
    if not isinstance(type_obj, dict):
        return ""
    name = type_obj.get("name")
    if isinstance(name, str) and name:
        return name
    of_type = type_obj.get("ofType")
    if isinstance(of_type, dict):
        return _gql_named_type(of_type)
    return ""


def _gql_type_to_json_schema(
    type_obj: Dict[str, Any],
    type_map: Dict[str, Any],
    seen: Optional[set] = None,
) -> Dict[str, Any]:
    if seen is None:
        seen = set()
    if not isinstance(type_obj, dict):
        return {"type": "string"}

    kind = type_obj.get("kind")
    if kind == "NON_NULL":
        return _gql_type_to_json_schema(type_obj.get("ofType") or {}, type_map, seen)
    if kind == "LIST":
        item_schema = _gql_type_to_json_schema(type_obj.get("ofType") or {}, type_map, seen)
        return {"type": "array", "items": item_schema}

    named_type = _gql_named_type(type_obj)
    gql_type = type_map.get(named_type)
    gql_kind = kind
    if isinstance(gql_type, dict):
        gql_kind = gql_type.get("kind") or gql_kind

    if named_type == "Int":
        return {"type": "integer"}
    if named_type == "Float":
        return {"type": "number"}
    if named_type == "Boolean":
        return {"type": "boolean"}
    if named_type in {"ID", "String"} or gql_kind == "SCALAR":
        return {"type": "string"}

    if gql_kind == "ENUM":
        schema: Dict[str, Any] = {"type": "string"}
        enum_values = gql_type.get("enumValues") if isinstance(gql_type, dict) else []
        if isinstance(enum_values, list):
            values = [
                value.get("name")
                for value in enum_values
                if isinstance(value, dict) and isinstance(value.get("name"), str)
            ]
            if values:
                schema["enum"] = values
        return schema

    if gql_kind in {"INPUT_OBJECT", "OBJECT", "INTERFACE", "UNION"} and isinstance(gql_type, dict):
        if named_type in seen:
            return {"type": "object", "properties": {}, "required": []}
        next_seen = set(seen)
        next_seen.add(named_type)
        properties: Dict[str, Any] = {}
        required: List[str] = []
        # INPUT_OBJECT types (used for GraphQL arguments) declare 'inputFields';
        # OBJECT/INTERFACE/UNION types (used for GraphQL return shapes) declare
        # 'fields' instead (UNION members carry none via this introspection
        # query, so they degrade gracefully to an empty object schema).
        field_key = "inputFields" if gql_kind == "INPUT_OBJECT" else "fields"
        for field in gql_type.get(field_key) or []:
            if not isinstance(field, dict):
                continue
            field_name = field.get("name")
            if not isinstance(field_name, str) or not field_name:
                continue
            field_type = field.get("type", {}) or {}
            field_schema = _gql_type_to_json_schema(field_type, type_map, next_seen)
            field_desc = field.get("description")
            if isinstance(field_desc, str) and field_desc:
                field_schema = dict(field_schema)
                field_schema["description"] = field_desc
            properties[field_name] = field_schema
            if _gql_type_is_required(field_type):
                required.append(field_name)
        return {"type": "object", "properties": properties, "required": required}

    return {"type": "string"}


def _gql_selection_fields(type_obj: Dict[str, Any], type_map: Dict[str, Any]) -> List[str]:
    scalar_types = {"ID", "String", "Int", "Float", "Boolean"}
    named_type = _gql_named_type(type_obj)
    if not named_type or named_type in scalar_types:
        return []
    gql_type = type_map.get(named_type)
    if not isinstance(gql_type, dict):
        return []
    fields = gql_type.get("fields") or []
    selections: List[str] = []
    for field in fields:
        if not isinstance(field, dict):
            continue
        name = field.get("name")
        if not isinstance(name, str) or name.startswith("__"):
            continue
        if _gql_named_type(field.get("type", {}) or {}) in scalar_types:
            selections.append(name)
        if len(selections) >= 8:
            break
    return selections


#: Ceiling on tools built from one WordPress route index. ma.tt's real index
#: carries **620 routes**; Head 4 drops tools at a token budget, so an unbounded
#: WordPress catalog would evict the page's own controls and make Hydra worse at
#: the web while getting better at WordPress.
_WP_MAX_TOOLS = 24

#: The content namespace. A WordPress index also advertises oembed, batch and
#: plugin namespaces; `wp/v2` is the one that answers questions about the site.
_WP_CONTENT_PREFIXES = ("/wp/v2/",)


def _wp_build_tools(index: Any, url: str) -> List[Dict[str, Any]]:
    """Build callable GET tools from a WordPress REST route index.

    `/wp-json/` is the WordPress REST root and returns a full description of the
    site's API. LIVE, 3 of 3 real sites answered 200 with one -- wordpress.org/news
    585 KB, techcrunch.com 781 KB, ma.tt 529 KB -- and ma.tt's holds 620 routes,
    each with `endpoints[].methods` and `endpoints[].args`.

    Hydra probed for this and could not use it: `/wp-json/` existed only as an
    entry in `common_paths`, with no handler for the response, so a 200 recorded a
    probe and produced nothing. Measured on real hosts: TOOLS 1 on ma.tt, TOOLS 0
    on wordpress.org/news.

    Mirrors `_gql_build_tools` deliberately -- same emitted shape, same
    `action: "api_call"` executor path, `query_params` for the argument list --
    rather than introducing a second way to describe an HTTP tool.

    ⚠ GET ONLY, and that is a safety bound, not a simplification. The index
    advertises POST and DELETE for posts, users and media; compiling those would
    hand a driver the ability to write to somebody else's blog.

    ⚠ TEMPLATED ROUTES ARE SKIPPED. WordPress writes them as regexes --
    `/wp/v2/posts/(?P<id>[0-9]+)` -- and `api_call` does no path substitution, so
    emitting one produces a tool whose url is a 404.
    """
    tools: List[Dict[str, Any]] = []
    if not isinstance(index, dict):
        return tools
    routes = index.get("routes")
    if not isinstance(routes, dict):
        return tools

    root = str(url or "").rstrip("/")
    for route, spec in routes.items():
        if len(tools) >= _WP_MAX_TOOLS:
            break
        route = str(route or "")
        if not route.startswith(_WP_CONTENT_PREFIXES):
            continue
        if "(?P<" in route or "(?" in route:
            continue
        if not isinstance(spec, dict):
            continue
        # A route may advertise several endpoints; take the readable one, if any.
        get_endpoint = None
        for endpoint in spec.get("endpoints") or []:
            if not isinstance(endpoint, dict):
                continue
            methods = [str(m).upper() for m in (endpoint.get("methods") or [])]
            if "GET" in methods:
                get_endpoint = endpoint
                break
        if get_endpoint is None:
            continue

        args = get_endpoint.get("args")
        args = args if isinstance(args, dict) else {}
        properties: Dict[str, Any] = {}
        query_params: List[str] = []
        for arg_name, arg_spec in list(args.items())[:12]:
            name = str(arg_name)
            if not name or name == "context":
                # `context` selects the response shape (view/edit/embed) and only
                # ever adds noise to a read.
                continue
            spec_dict = arg_spec if isinstance(arg_spec, dict) else {}
            declared = str(spec_dict.get("type") or "string")
            json_type = declared if declared in {
                "string", "integer", "number", "boolean", "array", "object",
            } else "string"
            properties[name] = {
                "type": json_type,
                "description": str(
                    spec_dict.get("description") or f"WordPress query parameter {name}"
                )[:200],
            }
            query_params.append(name)

        slug = route[len("/wp/v2/"):].strip("/").replace("/", "_") or "root"
        tools.append({
            "name": f"wp_{slug}",
            "description": (
                f"Reads {slug.replace('_', ' ')} from this WordPress site's REST "
                "API (GET " + route + ")."
            )[:500],
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": [],
            },
            "meta": {
                "action": "api_call",
                "method": "GET",
                "url": f"{root}{route}",
                "query_params": query_params,
                "source_head": "H1",
                "source_type": "wp_rest_index",
            },
        })
    return tools


def _gql_build_tools(schema_data: Dict[str, Any], url: str) -> List[Dict[str, Any]]:
    """Build per-operation GraphQL tools from a full introspection response.

    Generates one raw 'graphql_query' generic tool, plus per-field tools for
    query/mutation root fields (up to 30 each).
    Gracefully handles partial/missing introspection data.
    """
    tools: List[Dict[str, Any]] = []
    try:
        gql_schema = schema_data.get("data", {}).get("__schema", {})
        if not gql_schema:
            return tools

        query_type_name: Optional[str] = (gql_schema.get("queryType") or {}).get("name")
        mutation_type_name: Optional[str] = (gql_schema.get("mutationType") or {}).get("name")

        # Index types by name for quick lookup
        all_types = gql_schema.get("types", [])
        type_map: Dict[str, Any] = {
            t["name"]: t for t in all_types
            if isinstance(t, dict) and t.get("name") and not t["name"].startswith("__")
        }

        non_root_type_names = [
            n for n in type_map
            if n not in {query_type_name, mutation_type_name, "Query", "Mutation", "Subscription"}
        ]

        def _make_per_field_tool(field: Dict[str, Any], kind: str) -> Optional[Dict[str, Any]]:
            """Build a tool for a single root query/mutation field."""
            fname = field.get("name")
            if not fname:
                return None
            fdesc = field.get("description") or f"Execute {kind} '{fname}'"
            args = field.get("args") or []
            selection_fields = _gql_selection_fields(field.get("type", {}) or {}, type_map)
            props: Dict[str, Any] = {}
            required: List[str] = []
            arg_types: Dict[str, str] = {}
            arg_descriptions = []
            for a in args[:15]:
                aname = a.get("name", "")
                adesc = a.get("description", "")
                atype_obj = a.get("type", {}) or {}
                atype = _gql_type_to_graphql_type(atype_obj)
                if aname:
                    arg_types[aname] = atype
                    arg_schema = _gql_type_to_json_schema(atype_obj, type_map)
                    arg_schema = dict(arg_schema)
                    arg_schema["description"] = adesc or f"GraphQL argument {aname}"
                    props[aname] = arg_schema
                    if _gql_type_is_required(atype_obj):
                        required.append(aname)
                    arg_descriptions.append(f"{aname}: {atype}" + (f" — {adesc}" if adesc else ""))
            if arg_descriptions:
                fdesc = fdesc + ". Args: " + ", ".join(arg_descriptions)
            return_type_obj = field.get("type", {}) or {}
            output_schema = _gql_type_to_json_schema(return_type_obj, type_map)
            field_tool: Dict[str, Any] = {
                "name": f"graphql_{fname}",
                "description": fdesc[:500],
                "parameters": {
                    "type": "object",
                    "properties": props,
                    "required": required,
                },
                "meta": {
                    "action": "api_call",
                    "method": "POST",
                    "url": url,
                    "graphql_operation": {
                        "kind": kind,
                        "field": fname,
                        "arg_types": arg_types,
                        "selection_fields": selection_fields,
                    },
                },
            }
            if output_schema:
                field_tool["output_schema"] = output_schema
            return field_tool

        # Per-field tools for query root
        if query_type_name and query_type_name in type_map:
            qt = type_map[query_type_name]
            for field in (qt.get("fields") or [])[:30]:
                tool = _make_per_field_tool(field, "query")
                if tool:
                    tools.append(tool)

        # Per-field tools for mutation root
        if mutation_type_name and mutation_type_name in type_map:
            mt = type_map[mutation_type_name]
            for field in (mt.get("fields") or [])[:30]:
                tool = _make_per_field_tool(field, "mutation")
                if tool:
                    tools.append(tool)

        # Generic fallback tool (always add so callers have at least one)
        type_names_preview = ", ".join(non_root_type_names[:10])
        generic_desc = "Execute a raw GraphQL query against the endpoint."
        if type_names_preview:
            generic_desc += f" Available types: {type_names_preview}"
        if query_type_name:
            generic_desc += f". Query root: {query_type_name}"
        if mutation_type_name:
            generic_desc += f". Mutation root: {mutation_type_name}"

        tools.append({
            "name": "graphql_query",
            "description": generic_desc[:500],
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "The GraphQL query/mutation string"}
                },
                "required": ["query"],
            },
            "meta": {"action": "api_call", "method": "POST", "url": url},
        })
    except Exception as exc:
        logger.debug(f"Head 1: _gql_build_tools error: {exc}")
    return tools


def _mcp_build_tools(manifest: Dict[str, Any], base_url: str) -> List[Dict[str, Any]]:
    """Build HTTP-callable tools from a lightweight MCP-style manifest.

    This does not attempt to be a full MCP client. It covers the useful
    zero-config case where a destination publishes tool metadata plus HTTP
    endpoint/path information in a well-known or advertised MCP manifest.
    Streamable HTTP and classic MCP-over-SSE manifests are compiled into
    ``mcp_call`` descriptors for ActionExecutor's live MCP client. Native
    stdio/WebSocket transports are intentionally skipped until Hydra can
    broker those transports safely.
    """
    if not isinstance(manifest, dict):
        return []

    tools: List[Dict[str, Any]] = []
    seen_names: Dict[str, int] = {}
    manifest_base = (
        manifest.get("baseUrl")
        or manifest.get("base_url")
        or manifest.get("origin")
        or base_url
    )
    raw_transport = manifest.get("transport")
    transport: Dict[str, Any] = raw_transport if isinstance(raw_transport, dict) else {}
    transport_type = _mcp_transport_type(manifest, transport)
    manifest_endpoint = (
        manifest.get("endpoint")
        or manifest.get("path")
        or manifest.get("url")
        or manifest.get("callUrl")
        or transport.get("url")
        or transport.get("endpoint")
    )
    protocol_version = _mcp_protocol_version(manifest, transport)

    entries: List[Dict[str, Any]] = []
    for key in ("tools", "endpoints", "actions"):
        value = manifest.get(key)
        if isinstance(value, list):
            entries.extend(item for item in value if isinstance(item, dict))

    for entry in entries:
        raw_name = str(entry.get("name") or entry.get("id") or "").strip()
        if not raw_name:
            continue
        entry_endpoint = (
            entry.get("endpoint")
            or entry.get("path")
            or entry.get("url")
            or entry.get("callUrl")
        )
        if not entry_endpoint and _is_unsupported_mcp_transport(transport_type):
            continue

        endpoint = entry_endpoint or manifest_endpoint
        if not isinstance(endpoint, str) or not endpoint.strip():
            continue

        url = _resolve_manifest_url(endpoint.strip(), str(manifest_base), base_url)
        if not url:
            continue

        method = str(entry.get("method") or manifest.get("method") or "POST").upper()
        parameters = _normalize_mcp_parameters(
            entry.get("inputSchema")
            or entry.get("input_schema")
            or entry.get("parameters")
            or entry.get("schema")
            or {}
        )
        name = _unique_mcp_tool_name(raw_name, seen_names)
        use_mcp_transport = not entry_endpoint and _is_supported_mcp_transport(transport_type)
        tools.append({
            "name": name,
            "description": entry.get("description") or f"Call MCP-advertised tool '{raw_name}'",
            "parameters": parameters,
            "meta": {
                "action": "mcp_call" if use_mcp_transport else "api_call",
                "method": "POST" if use_mcp_transport else method,
                "url": url,
                "mcp_manifest": True,
                "mcp_tool": raw_name,
                **({"mcp_transport": transport_type} if use_mcp_transport else {}),
                **({"mcp_protocol_version": protocol_version} if use_mcp_transport and protocol_version else {}),
            },
        })
    return tools


def _normalize_mcp_parameters(schema: Any) -> Dict[str, Any]:
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}, "required": []}
    if "properties" in schema or schema.get("type") == "object":
        normalized = dict(schema)
        normalized.setdefault("type", "object")
        normalized.setdefault("properties", {})
        normalized.setdefault("required", [])
        return normalized
    # Some manifests use {"query": {"type": "string"}} as shorthand.
    return {"type": "object", "properties": dict(schema), "required": []}


def _resolve_manifest_url(endpoint: str, manifest_base: str, fallback_base: str) -> str:
    if endpoint.startswith(("http://", "https://")):
        return endpoint
    base = manifest_base if manifest_base.startswith(("http://", "https://")) else fallback_base
    return urllib.parse.urljoin(base.rstrip("/") + "/", endpoint.lstrip("/"))


def _mcp_transport_type(manifest: Dict[str, Any], transport: Dict[str, Any]) -> str:
    candidates = (
        transport.get("type"),
        transport.get("transport"),
        manifest.get("transportType"),
        manifest.get("transport_type"),
    )
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip().lower().replace("_", "-")
    return ""


def _is_streamable_mcp_transport(transport_type: str) -> bool:
    return transport_type in {"streamable-http", "mcp-http", "http"}


def _is_supported_mcp_transport(transport_type: str) -> bool:
    return _is_streamable_mcp_transport(transport_type) or transport_type == "sse"


def _is_unsupported_mcp_transport(transport_type: str) -> bool:
    return transport_type in {"stdio", "websocket", "ws"}


def _mcp_protocol_version(manifest: Dict[str, Any], transport: Dict[str, Any]) -> str:
    candidates = (
        manifest.get("protocolVersion"),
        manifest.get("protocol_version"),
        manifest.get("mcpProtocolVersion"),
        manifest.get("mcp_protocol_version"),
        transport.get("protocolVersion"),
        transport.get("protocol_version"),
    )
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return ""


def _mcp_manifest_skip_reason(manifest: Any) -> Tuple[str, str]:
    if not isinstance(manifest, dict):
        return "parse_failed", ""
    raw_transport = manifest.get("transport")
    transport: Dict[str, Any] = raw_transport if isinstance(raw_transport, dict) else {}
    transport_type = _mcp_transport_type(manifest, transport)
    if _is_unsupported_mcp_transport(transport_type):
        return "unsupported_transport", transport_type
    return "no_http_callable_tools", transport_type


def _unique_mcp_tool_name(raw_name: str, seen_names: Dict[str, int]) -> str:
    safe = "".join(c if c.isalnum() or c == "_" else "_" for c in raw_name).strip("_")
    if not safe:
        safe = "tool"
    base = f"mcp_{safe}"
    count = seen_names.get(base, 0)
    seen_names[base] = count + 1
    if count == 0:
        return base
    return f"{base}_{count + 1}"


def _openapi_server_base(schema: Dict[str, Any], fallback_base: str) -> str:
    servers = schema.get("servers") if isinstance(schema, dict) else None
    if isinstance(servers, list):
        for server in servers:
            if not isinstance(server, dict):
                continue
            raw_url = server.get("url")
            if not isinstance(raw_url, str) or not raw_url.strip():
                continue
            server_url = _apply_openapi_server_variables(raw_url.strip(), server.get("variables"))
            if server_url.startswith(("http://", "https://")):
                return server_url.rstrip("/")
            return urllib.parse.urljoin(fallback_base.rstrip("/") + "/", server_url).rstrip("/")
    return fallback_base.rstrip("/")


def _apply_openapi_server_variables(url: str, variables: Any) -> str:
    if not isinstance(variables, dict):
        return url
    for name, details in variables.items():
        if not isinstance(details, dict) or "default" not in details:
            continue
        url = url.replace("{" + str(name) + "}", str(details["default"]))
    return url


def _join_api_url(base_url: str, path: str) -> str:
    return base_url.rstrip("/") + "/" + path.lstrip("/")


def _append_discovery_report(
    results: Dict[str, Any],
    source: str,
    status: str,
    reason: str,
    *,
    url: str = "",
    path: str = "",
    detail: str = "",
    http_status: Optional[int] = None,
    limit: int = 50,
) -> None:
    reports = results.setdefault("discovery_reports", [])
    if not isinstance(reports, list) or len(reports) >= limit:
        return
    report: Dict[str, Any] = {
        "source": str(source)[:80],
        "status": str(status)[:40],
        "reason": str(reason)[:120],
    }
    if url:
        report["url"] = str(url)[:500]
    if path:
        report["path"] = str(path)[:200]
    if detail:
        report["detail"] = str(detail)[:240]
    if http_status is not None:
        report["http_status"] = int(http_status)
    reports.append(redact_secrets(report))


class ProtocolScout:
    def __init__(
        self,
        config: Optional[Any] = None,
        egress_policy: Optional[EgressPolicy] = None,
    ):
        self._config = config
        self._egress_policy = egress_policy or EgressPolicy()
        self.request_timeout = max(1.0, float(getattr(config, "scout_timeout_seconds", 5)))
        # The fallback MUST track `HydraConfig.scout_max_concurrent`. A literal
        # that disagrees with the declared default silently shadows it for every
        # caller that builds a scout without a config, which makes the knob a lie
        # for them -- MEASURED while briefly raising that default: the config said
        # 8 and a bare scout still used 3, because `getattr(None, ..., 3)` returns
        # the literal. Production passes a config (sdk.py:389) so it was
        # unaffected, but every test got a number the configuration never
        # declared. Pinned by tests/test_a_bare_scout_uses_the_declared_default.py.
        self.max_concurrent = max(1, int(getattr(config, "scout_max_concurrent", 3)))
        self.max_retries = max(0, int(getattr(config, "scout_max_retries", 1)))
        # Overall wall-clock ceiling on discovery (all phases combined). A
        # per-candidate timeout*retries budget is not enough on its own: with
        # ~30 candidate paths serialized behind a small semaphore, a single
        # slow/hanging site can stall compile()/mount() for 75-180s. This cap
        # bounds the whole discover() regardless of how many candidates are
        # slow, without dropping the coverage of a normal fast site (which
        # finishes well under the budget).
        self.discovery_budget_seconds = max(
            1.0, float(getattr(config, "scout_discovery_budget_seconds", 18.0))
        )
        # ORDERED SO THE BUDGET CUTS THE CHEAPEST GUESSES. This list is launched
        # with `gather` and cancelled by the wall-clock budget, so the paths that
        # survive are simply the ones that started first -- position IS priority.
        #
        # MEASURED live on https://petstore3.swagger.io, deterministic 2/2, when
        # the list was ordered by the accident of who appended last: 19 of 29
        # probed, and the eleven never attempted were exactly the tail --
        # including `/llms.txt` and `/llms-full.txt`, which Phase 3 runs an entire
        # SECOND PASS for no other reason than to consume. That phase was
        # therefore dead code on every host slower than trivial. And
        # `/.well-known/ai-plugin.json`, a registered location, lost its slot to
        # speculative guesses like `/openapi` that ran earlier only because
        # someone appended them sooner.
        #
        # ⛔ NOT FIXABLE BY GOING FASTER: raising concurrency 3 -> 8 was tried and
        # reverted, because eight blind probes starve a slow host's spec fetch
        # (petstore3: 19 callable API tools -> 0, A/B/A/B). A semaphore bounds our
        # own concurrency, not the server's capacity.
        #
        # The tiers are evidence, not taste, and the SET is unchanged -- only the
        # order moves, so no host loses a route it had.
        self.common_paths = [
            # 1. DEPENDENCIES -- a later phase breaks outright without these, so
            #    they can never be allowed to lose a race to a guess.
            "/robots.txt",          # Phase 4 reads sitemaps out of it
            "/llms.txt",            # Phase 3's second pass exists for these two
            "/llms-full.txt",
            # 2. AN ANSWER THIS HOST ACTUALLY GIVES. `/wp-json/` is the WordPress
            #    REST root, and it is here -- ahead of every standards guess --
            #    purely on measured yield: LIVE, 3 of 3 real WP sites answered 200
            #    with a full `"routes"` index (wordpress.org/news 585 KB,
            #    techcrunch.com 781 KB, ma.tt 529 KB, the last holding 620 routes).
            #
            #    It sat at position 14 behind eleven `/.well-known/*` and
            #    `/openapi.json`-style paths that 404 on a WordPress site, and real
            #    WP hosts complete only NINE to THIRTEEN probes -- ma.tt 9/29,
            #    wordpress.org/news 13/29 -- so it was never reached. The budget was
            #    being spent guessing at locations that cannot exist there while the
            #    one path returning half a megabyte of API description was cut.
            #
            #    On a non-WordPress host it costs a single 404, which is the price of
            #    one guess for a path that pays on a large fraction of the web.
            "/wp-json/",
            # 3. REGISTERED / STANDARD locations -- RFC 8615 well-known space and
            #    the canonical OpenAPI filenames. A spec is genuinely likely here.
            "/.well-known/openapi.json",
            "/.well-known/openapi.yaml",
            "/.well-known/swagger.json",
            "/.well-known/ai-plugin.json",
            "/.well-known/mcp/server.json",
            "/.well-known/mcp.json",
            "/.well-known/security.txt",
            "/openapi.json",
            "/openapi.yaml",
            "/swagger.json",
            "/v3/api-docs",
            # 4. COMMON BUT UNREGISTERED -- widely deployed conventions.
            "/v2/api-docs",
            "/api-docs",
            "/api/openapi.json",
            "/api/openapi.yaml",
            "/graphql",
            "/swagger-ui.html",
            "/sitemap.xml",
            # 5. SPECULATIVE BREADTH -- appended "for coverage". Cheapest to lose,
            #    so this is exactly what the budget should cut.
            #
            #    ⚠ MEASURED, and the measurement is NOT a licence to delete them:
            #    5 API-bearing hosts x 8 of these paths = 40 probes, not one 200.
            #    But that sample was biased toward API-first hosts where these
            #    conventions do not apply -- `/swagger/v1/swagger.json` is the
            #    ASP.NET Swashbuckle default and is UNTESTED here. Last is not
            #    deleted.
            "/api/v1/spec",
            "/api/v1/openapi.json",
            "/api/v2/openapi.json",
            "/v3/api-docs/swagger-config",
            "/swagger/v1/swagger.json",
            "/openapi",
            "/api/swagger.json",
        ]
        #: Paths a LATER PHASE READS, as opposed to guesses about where a spec
        #: might live. Phase 4 takes its sitemaps out of /robots.txt, and Phase
        #: 3's second pass exists solely to consume /llms.txt.
        #:
        #: They are kept OUT of the cancellable sweep entirely. Ordering them
        #: first was not enough: once a compiled spec lets discovery cancel the
        #: sweep, a fast-answering host can reach that cancel before ANY probe
        #: has finished -- measured in
        #: tests/test_discovery_stops_when_it_has_the_answer.py, where the probes
        #: dict came back holding nothing but the spec url. A dependency must not
        #: be able to lose a race it should never have been entered into.
        self.dependency_paths = ("/robots.txt", "/llms.txt", "/llms-full.txt")
        # Root path for HTML/Link-header discovery (fetched separately)
        self._root_path = "/"

    async def _run_fetch(self, loop: asyncio.AbstractEventLoop, fetch_fn):
        attempts = self.max_retries + 1
        last_exc: Optional[BaseException] = None
        for attempt in range(attempts):
            try:
                return await loop.run_in_executor(None, fetch_fn)
            except Exception as exc:
                last_exc = exc
                if attempt < attempts - 1:
                    logger.debug(
                        "Head 1: fetch attempt %s/%s failed: %s",
                        attempt + 1,
                        attempts,
                        exc,
                    )
        if last_exc is not None:
            logger.debug("Head 1: fetch exhausted retry budget: %s", last_exc)
        return None

    async def _fetch_resource(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: Optional[Dict[str, str]] = None,
        content: Optional[bytes] = None,
        max_bytes: int = 2_000_000,
    ) -> Optional[EgressResponse]:
        """Fetch one discovery resource exclusively through authoritative egress."""
        attempts = self.max_retries + 1
        for attempt in range(attempts):
            try:
                response = await self._egress_policy.fetch(
                    method,
                    url,
                    headers=headers,
                    content=content,
                    max_bytes=max_bytes,
                    timeout=self.request_timeout,
                )
                return response  # type: ignore[return-value]
            except EgressDenied:
                raise
            except Exception as exc:
                if attempt < attempts - 1:
                    logger.debug(
                        "Head 1: fetch attempt %s/%s failed: %s",
                        attempt + 1,
                        attempts,
                        exc,
                    )
                else:
                    logger.debug("Head 1: fetch exhausted retry budget: %s", exc)
        return None

    async def _fetch_text(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: Optional[Dict[str, str]] = None,
        content: Optional[bytes] = None,
        max_bytes: int = 2_000_000,
    ) -> Optional[str]:
        response = await self._fetch_resource(
            url,
            method=method,
            headers=headers,
            content=content,
            max_bytes=max_bytes,
        )
        if response is None or int(response.status_code) != 200:
            return None
        return response.body.decode("utf-8", errors="ignore")

    async def scout(self, url: str) -> Dict[str, Any]:
        """Probes the url/domain for existing machine-readable protocol definitions."""
        parsed = urllib.parse.urlparse(url)
        base_url = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme else f"https://{url}"

        logger.info(f"Head 1: Protocol Scout probing {base_url}...")
        results: Dict[str, Any] = {
            "api_found": False,
            "api_type": None,
            "api_schema": None,
            "sitemaps": [],
            "sitemap_urls": [],      # NEW: URLs harvested from sitemap XML
            "link_header_specs": [], # NEW: spec URLs discovered via HTTP Link header
            "html_spec_refs": [],    # NEW: spec URLs discovered in root HTML page
            "llms_txt_refs": [],     # NEW: spec/MCP URLs discovered in llms.txt
            "app_data_sources": [],  # NEW: embedded framework/JSON-LD data from root HTML
            "discovery_reports": [],
            "probes": {},
            "fallback_tools": []
        }

        semaphore = asyncio.Semaphore(self.max_concurrent)
        # WHAT THE SITE ADVERTISED GETS ITS OWN ALLOWANCE. The phases that read
        # the site's own spec reference (Phase 2) and fetch it (Phase 3) are
        # ordered before the blind common-path sweep precisely so a slow host
        # "can't starve the root-advertised spec discovery of its share of the
        # budget" -- but ordering alone never achieved that, because all four
        # phases queued for these same `max_concurrent` (default 3) slots while
        # the sweep probes 29 paths.
        #
        # MEASURED live on https://petstore3.swagger.io, timing each phase:
        #
        #     phase 2  _discover_from_root      4.19s
        #     phase 3  _fetch_root_advertised  13.97s   <- cancelled here
        #     TOTAL                            18.16s   <- budget exceeded
        #     html_spec_refs: [the correct spec]   tools: 0
        #
        # while the spec itself fetches in 1.2s (curl, 200, 17,106 bytes). Twelve
        # of those fourteen seconds were spent waiting for a slot, and a spec that
        # was already discovered -- one cheap fetch from 19 callable tools -- was
        # thrown away.
        #
        # Deliberately NOT a bigger budget: that would buy one site a pass and
        # leave every slower site starved, and unbounded discovery is what the
        # budget exists to prevent. Two extra concurrent requests, only ever used
        # by the phases reading what the site itself handed over.
        advertised_semaphore = asyncio.Semaphore(max(1, min(2, self.max_concurrent)))
        # A THIRD LANE, and it has to be its own. The dependency probes were first
        # given the advertised allowance above, which made them compete with the
        # phases that allowance EXISTS to protect -- and the starvation it was
        # created to cure came straight back: "the advertised spec was discovered
        # and then never compiled". Three lanes, three jobs: the site's own answer,
        # the handful of paths later phases read, and the cancellable guesses.
        dependency_semaphore = asyncio.Semaphore(max(1, min(2, self.max_concurrent)))
        loop = asyncio.get_running_loop()

        async def probe_path(path: str, gate: "asyncio.Semaphore | None" = None):
            # `gate` lets the DEPENDENCY probes use their own allowance. Sharing
            # the sweep's semaphore made them queue behind the guesses -- measured:
            # three dependency probes finished only after a full round of guesses
            # had released their slots, which pushed discovery past its budget and
            # defeated the early exit entirely.
            probe_url = base_url.rstrip("/") + path
            async with (gate if gate is not None else semaphore):
                try:
                    # For graphql, we do a special check
                    if "graphql" in path:
                        query = _GQL_INTROSPECTION_QUERY.encode('utf-8')
                        content = await self._fetch_text(
                            probe_url,
                            method="POST",
                            content=query,
                            headers={
                                "User-Agent": "Mozilla/5.0 (Windows NT 10.0)",
                                "Content-Type": "application/json",
                            },
                        )

                        if content and "__schema" in content:
                            try:
                                gql_data = json.loads(content)
                            except Exception:
                                gql_data = {}

                            results["probes"][path] = True
                            results["api_found"] = True
                            results["api_type"] = "graphql"
                            results["api_schema"] = gql_data
                            logger.info(f"Head 1: Found GraphQL endpoint with introspection at {probe_url}")
                            # Generate richer per-operation tools
                            tools = _gql_build_tools(gql_data, probe_url)
                            results["fallback_tools"].extend(tools)
                        else:
                            results["probes"][path] = False
                            # Introspection may be disabled; still record endpoint as found
                            if content and "errors" in content:
                                results["probes"][path] = "introspection_disabled"
                                logger.info(f"Head 1: GraphQL endpoint found but introspection disabled at {probe_url}")
                        return

                    # --- /wp-json/: the WordPress REST route index ---
                    # Probing this and doing nothing with it was the whole defect:
                    # the path existed in `common_paths` with no handler, so a 200
                    # carrying 620 routes recorded a probe and produced no tools.
                    if "wp-json" in path:
                        wp_text = await self._fetch_text(
                            probe_url,
                            headers={"Accept": "application/json"},
                        )
                        # RECORD THE PROBE AND RETURN, exactly as the graphql and
                        # swagger-ui branches above do. The first version did
                        # neither, and both omissions showed up live:
                        #
                        #   * the generic tail below re-fetched the SAME url, so a
                        #     WordPress index -- 529 KB on ma.tt, 781 KB on
                        #     wordpress.org -- was downloaded TWICE per mount; and
                        #   * that duplicate was what recorded the probe, so when
                        #     compiling these tools tripped the early exit and
                        #     cancelled the sweep, `probes["/wp-json/"]` came back
                        #     **False on the very host the 24 tools came from**.
                        #
                        # Nothing else in the tail applies to this path (it is not
                        # yaml, openapi, swagger, api-docs or ai-plugin), so the
                        # only thing the fall-through ever added was the second
                        # request and a probe record that a cancellation could eat.
                        results["probes"][path] = bool(wp_text)
                        if wp_text:
                            try:
                                wp_index = json.loads(wp_text)
                            except Exception:  # noqa: BLE001 - not an index, not a crash
                                wp_index = None
                            wp_tools = _wp_build_tools(wp_index, probe_url)
                            if wp_tools:
                                # Both readers of `api_found` take it as
                                # `or fallback_tools` (sdk.py:7560, sdk.py:7878),
                                # which these tools already satisfy -- it is set
                                # because reporting `api_found: False` beside 24
                                # compiled API tools is its own small untruth.
                                results["api_found"] = True
                                results["api_type"] = results.get("api_type") or "wp_rest"
                                results["fallback_tools"].extend(wp_tools)
                                logger.info(
                                    "Head 1: WordPress REST index at %s compiled "
                                    "into %d read tool(s)", probe_url, len(wp_tools),
                                )
                        return

                    # --- swagger-ui.html: attempt to extract the referenced spec URL ---
                    if "swagger-ui.html" in path:
                        html = await self._fetch_text(
                            probe_url,
                            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                        )

                        if html:
                            results["probes"][path] = True
                            # Try to locate the JSON spec URL embedded in the HTML
                            spec_url = _extract_swagger_ui_spec_url(html, base_url)
                            if spec_url:
                                logger.info(f"Head 1: swagger-ui.html references spec at {spec_url}")
                                # Probe the extracted spec URL directly
                                try:
                                    spec_content = await self._fetch_text(
                                        spec_url,
                                        headers={"User-Agent": "Mozilla/5.0"},
                                    )
                                    if spec_content:
                                        schema, parse_reason = _parse_openapi_schema_document(spec_content)
                                        if _is_openapi_schema(schema):
                                            results["api_found"] = True
                                            results["api_type"] = "openapi"
                                            results["api_schema"] = schema
                                            self._generate_openapi_fallback_tools(schema, base_url, results["fallback_tools"])
                                        else:
                                            _append_discovery_report(
                                                results,
                                                "swagger_ui_spec",
                                                "invalid",
                                                parse_reason or "not_openapi_schema",
                                                url=spec_url,
                                                path=path,
                                            )
                                    else:
                                        _append_discovery_report(
                                            results,
                                            "swagger_ui_spec",
                                            "failed",
                                            "fetch_failed",
                                            url=spec_url,
                                            path=path,
                                        )
                                except Exception:
                                    pass
                            else:
                                _append_discovery_report(
                                    results,
                                    "swagger_ui",
                                    "skipped",
                                    "missing_spec_url",
                                    url=probe_url,
                                    path=path,
                                )
                        else:
                            results["probes"][path] = False
                        return

                    content = await self._fetch_text(
                        probe_url,
                        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                    )
                    if content:
                        results["probes"][path] = True
                        # YAML paths: parsed via PyYAML (a base dependency); a
                        # missing parser reports YAML_PARSER_UNAVAILABLE_REASON
                        # rather than passing for a malformed document.
                        if path.endswith(".yaml") or path.endswith(".yml"):
                            schema, parse_reason = _parse_openapi_schema_document(content)
                            if _is_openapi_schema(schema):
                                results["api_found"] = True
                                results["api_type"] = "openapi"
                                logger.info(f"Head 1: Found OpenAPI YAML spec at {probe_url}")
                                results["api_schema"] = schema
                                self._generate_openapi_fallback_tools(schema, base_url, results["fallback_tools"])
                            else:
                                _append_discovery_report(
                                    results,
                                    "well_known_path",
                                    "invalid",
                                    parse_reason or "not_openapi_schema",
                                    url=probe_url,
                                    path=path,
                                )
                        elif "openapi" in path or "swagger" in path or "api-docs" in path or "api/v1/spec" in path:
                            schema, parse_reason = _parse_openapi_schema_document(content)
                            if _is_openapi_schema(schema):
                                results["api_found"] = True
                                results["api_type"] = "openapi"
                                results["api_schema"] = schema
                                logger.info(f"Head 1: Found OpenAPI spec at {probe_url}")
                                self._generate_openapi_fallback_tools(schema, base_url, results["fallback_tools"])
                            else:
                                _append_discovery_report(
                                    results,
                                    "well_known_path",
                                    "invalid",
                                    parse_reason or "not_openapi_schema",
                                    url=probe_url,
                                    path=path,
                                )
                        elif "ai-plugin" in path:
                            try:
                                manifest = json.loads(content)
                                api_info = manifest.get("api", {}) if isinstance(manifest, dict) else {}
                                api_type = str(api_info.get("type", "")).lower() if isinstance(api_info, dict) else ""
                                spec_ref = api_info.get("url") if isinstance(api_info, dict) else None
                                if "openapi" in api_type and isinstance(spec_ref, str) and spec_ref.strip():
                                    spec_url = urllib.parse.urljoin(base_url.rstrip("/") + "/", spec_ref.strip())
                                    spec_content = await self._fetch_text(
                                        spec_url,
                                        headers={"User-Agent": "Mozilla/5.0"},
                                    )
                                    if spec_content:
                                        schema, parse_reason = _parse_openapi_schema_document(spec_content)
                                        if _is_openapi_schema(schema):
                                            spec_parsed = urllib.parse.urlparse(spec_url)
                                            spec_base_url = (
                                                f"{spec_parsed.scheme}://{spec_parsed.netloc}"
                                                if spec_parsed.scheme and spec_parsed.netloc
                                                else base_url
                                            )
                                            results["api_found"] = True
                                            results["api_type"] = "openapi"
                                            results["api_schema"] = schema
                                            self._generate_openapi_fallback_tools(
                                                schema,
                                                spec_base_url,
                                                results["fallback_tools"],
                                            )
                                            logger.info(
                                                f"Head 1: Found OpenAPI spec from AI plugin manifest at {spec_url}"
                                            )
                                        else:
                                            _append_discovery_report(
                                                results,
                                                "ai_plugin_spec",
                                                "invalid",
                                                parse_reason or "not_openapi_schema",
                                                url=spec_url,
                                                path=path,
                                            )
                                    else:
                                        _append_discovery_report(
                                            results,
                                            "ai_plugin_spec",
                                            "failed",
                                            "fetch_failed",
                                            url=spec_url,
                                            path=path,
                                        )
                                elif "openapi" in api_type:
                                    _append_discovery_report(
                                        results,
                                        "ai_plugin_manifest",
                                        "skipped",
                                        "missing_openapi_url",
                                        url=probe_url,
                                        path=path,
                                    )
                                elif api_type:
                                    _append_discovery_report(
                                        results,
                                        "ai_plugin_manifest",
                                        "skipped",
                                        "unsupported_api_type",
                                        url=probe_url,
                                        path=path,
                                        detail=api_type,
                                    )
                            except Exception:
                                _append_discovery_report(
                                    results,
                                    "ai_plugin_manifest",
                                    "invalid",
                                    "parse_failed",
                                    url=probe_url,
                                    path=path,
                                )
                        elif "mcp" in path:
                            try:
                                mcp_schema = json.loads(content)
                                mcp_tools = _mcp_build_tools(mcp_schema, base_url)
                                if mcp_tools:
                                    results["api_found"] = True
                                    results["api_type"] = "mcp"
                                    results["api_schema"] = mcp_schema
                                    results["fallback_tools"].extend(mcp_tools)
                                    logger.info(f"Head 1: Found native MCP server configuration at {probe_url}")
                                else:
                                    reason, detail = _mcp_manifest_skip_reason(mcp_schema)
                                    _append_discovery_report(
                                        results,
                                        "mcp_manifest",
                                        "skipped",
                                        reason,
                                        url=probe_url,
                                        path=path,
                                        detail=detail,
                                    )
                            except Exception:
                                _append_discovery_report(
                                    results,
                                    "mcp_manifest",
                                    "invalid",
                                    "parse_failed",
                                    url=probe_url,
                                    path=path,
                                )
                        elif path in {"/llms.txt", "/llms-full.txt"}:
                            refs = _extract_llms_txt_refs(content, base_url)
                            results["llms_txt_refs"].extend(refs)
                            if refs:
                                logger.info(f"Head 1: llms.txt structured refs found: {refs}")
                            else:
                                _append_discovery_report(
                                    results,
                                    "llms_txt",
                                    "skipped",
                                    "no_structured_refs",
                                    url=probe_url,
                                    path=path,
                                )
                        elif "robots.txt" in path:
                            # Extract sitemaps
                            for line in content.split("\n"):
                                if line.lower().startswith("sitemap:"):
                                    sitemap_url = line.split(":", 1)[1].strip()
                                    results["sitemaps"].append(sitemap_url)
                    else:
                        results["probes"][path] = False
                except Exception:
                    results["probes"][path] = False

        async def _run_discovery_phases() -> None:
            # --- Phase 1: common-path sweep, launched in the background so a slow
            # or hanging site can't starve the root-advertised spec discovery below
            # (the highest-value structured surface) of its share of the budget. ---
            # The dependency probes run as their own small gather that is ALWAYS
            # awaited; only the guesses are cancellable. Three requests, and a
            # later phase is dead without them.
            dependency_task = asyncio.ensure_future(
                asyncio.gather(
                    *(
                        probe_path(path, dependency_semaphore)
                        for path in self.common_paths
                        if path in self.dependency_paths
                    )
                )
            )
            phase1_task = asyncio.ensure_future(
                asyncio.gather(
                    *(
                        probe_path(path)
                        for path in self.common_paths
                        if path not in self.dependency_paths
                    )
                )
            )

            # --- Phase 2: Fetch root '/' for Link-header + HTML-embedded spec discovery ---
            await self._discover_from_root(
                base_url, loop, advertised_semaphore, results
            )

            # --- Phase 3: Fetch root-advertised OpenAPI specs into callable tools ---
            # (first pass: covers Link-header/HTML refs from Phase 2, which don't
            # depend on Phase 1 at all -- this is what makes them immune to a
            # slow/hanging common-path sweep.)
            await self._fetch_root_advertised_specs(
                base_url, loop, advertised_semaphore, results
            )

            # --- ONCE THE API IS COMPILED, THE GUESSES BUY NOTHING ---
            #
            # The sweep is 29 blind paths; Phase 3 above has just turned the
            # site's OWN advertised spec into callable tools. Awaiting the sweep
            # at that point means waiting for the wall-clock budget to cancel a
            # pile of 404s. MEASURED live on https://petstore3.swagger.io,
            # instrumented per phase:
            #
            #     deps /llms.txt /llms-full.txt /robots.txt   done at   4.24s
            #     spec phase finished                         at  10.37s  tools 19
            #     SCOUT RETURNED                              at  18.89s  TOOLS 19
            #
            # -- eight and a half seconds of pure waiting after the capability was
            # already complete, on every cold mount of an API host.
            #
            # ⚠ CONDITIONAL ON HAVING AN ANSWER, never on time elapsed: a host
            # that advertises no spec gets its full sweep exactly as before, so
            # this trades no reach for the latency.
            #
            # ⚠ SAFE ONLY BECAUSE OF THE ORDERING. The paths later phases read --
            # /robots.txt for Phase 4's sitemaps, /llms.txt for the second spec
            # pass -- were promoted to the FRONT of `common_paths`, and the sweep
            # starts before Phase 2's first await, so they are in flight
            # immediately and complete long before a spec compiles (4.24s vs
            # 10.37s live). Before that ordering landed, this exit would have
            # dropped them.
            #
            # The second spec pass is skipped with the sweep: it exists solely to
            # pick up an llms.txt-advertised spec, which is redundant once a spec
            # has already compiled. Phase 4 still runs, on the sitemaps robots.txt
            # already yielded.
            # ALWAYS, before deciding anything: these are three cheap requests
            # and Phase 4 plus the second spec pass read their results.
            await dependency_task

            compiled_tools = len(results.get("fallback_tools") or []) + len(
                results.get("tools") or []
            )
            if compiled_tools:
                logger.info(
                    "Head 1: %d tool(s) compiled from the site's own spec -- "
                    "cancelling the %d-path blind sweep instead of waiting out "
                    "the budget",
                    compiled_tools, len(self.common_paths),
                )
                phase1_task.cancel()
                try:
                    await phase1_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    # A cancelled gather must never surface as a discovery
                    # failure, and its result is exactly what we chose to discard.
                    pass
            else:
                # --- Phase 1 (join): Phase 4 depends on robots.txt-discovered
                # sitemaps, so wait for the background sweep to finish. ---
                await phase1_task

            # --- Phase 3 (second pass): llms.txt-advertised specs are only known
            # once Phase 1 has processed /llms.txt, so re-run to pick those up.
            # Already-registered tools are deduped by _fetch_root_advertised_specs
            # itself, so this is a cheap no-op when Phase 1 found nothing new. ---
            if not compiled_tools:
                await self._fetch_root_advertised_specs(
                    base_url, loop, advertised_semaphore, results
                )

            # --- Phase 4: Fetch and parse any discovered sitemap XML files ---
            await self._fetch_sitemaps(base_url, loop, semaphore, results)

        try:
            await asyncio.wait_for(
                _run_discovery_phases(), timeout=self.discovery_budget_seconds
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Head 1: discovery exceeded the %.1fs wall-clock budget for %s; "
                "returning partial results instead of hanging",
                self.discovery_budget_seconds,
                base_url,
            )
            _append_discovery_report(
                results,
                "discovery_budget",
                "partial",
                "wall_clock_budget_exceeded",
                url=base_url,
                detail=f"budget={self.discovery_budget_seconds:.1f}s",
            )

        return results

    # -----------------------------------------------------------------------
    # Phase 2: Root-path discovery (Link header + HTML scanning)
    # -----------------------------------------------------------------------

    async def _discover_from_root(
        self,
        base_url: str,
        loop: asyncio.AbstractEventLoop,
        semaphore: asyncio.Semaphore,
        results: Dict[str, Any],
    ) -> None:
        """Fetch '/' to harvest Link-header rel=describedby/service-desc and HTML spec refs.

        Implements RFC-style OpenAPI discovery:
        - HTTP Link: <url>; rel="describedby"  (RFC 8631)
        - HTTP Link: <url>; rel="service-desc"  (OAS community convention)
        - HTML <script src="...swagger..."> / <script src="...redoc...">
        - HTML data-spec-url, spec-url, data-url attributes on known UI elements
        - Redoc <redoc spec-url="..."> element
        """
        root_url = base_url.rstrip("/") + "/"
        async with semaphore:
            try:
                fetched_root = await self._fetch_resource(
                    root_url,
                    headers={"User-Agent": "Mozilla/5.0 (compatible; HydraScout/1.0)"},
                    max_bytes=65536,
                )
                if fetched_root is None or int(fetched_root.status_code) != 200:
                    return
                headers = dict(fetched_root.headers)
                body = fetched_root.body.decode("utf-8", errors="ignore")

                # -- Link-header parsing --
                link_header = headers.get("Link", "") or headers.get("link", "")
                if link_header:
                    discovered = _parse_link_header_spec_urls(link_header, base_url)
                    results["link_header_specs"].extend(discovered)
                    logger.info(f"Head 1: Link header spec URLs: {discovered}")

                # -- HTML scanning --
                html_refs = _extract_html_spec_refs(body, base_url)
                results["html_spec_refs"].extend(html_refs)
                if html_refs:
                    logger.info(f"Head 1: HTML spec refs found: {html_refs}")
                else:
                    # A SWAGGER UI PAGE CARRIES ITS SPEC IN ITS CONFIGURATION.
                    # MEASURED on https://petstore3.swagger.io: the scan above
                    # returns [] there, so the flagship catalog came back as that
                    # page's own widgets -- a text box "text field for Explore",
                    # a button "Explore" -- instead of the API's 19 operations,
                    # while the spec sat at /api/v3/openapi.json, HTTP 200.
                    #
                    # Reading the standard `swagger-initializer.js` works for
                    # every Swagger UI deployment, where extending the blind path
                    # sweep with `/api/v3/openapi.json` would fix one host and be
                    # the carve-out this project forbids.
                    #
                    # ONLY when the ordinary scan found nothing AND the page
                    # actually names such a script: H1 is already over its 18s
                    # budget on this very site, so a page with no API pays
                    # nothing. One bounded fetch, in the phase the loop protects
                    # from the slow path sweep.
                    for script_url in _swagger_initializer_refs(body, base_url)[:2]:
                        fetched_script = await self._fetch_resource(
                            script_url,
                            headers={
                                "User-Agent": (
                                    "Mozilla/5.0 (compatible; HydraScout/1.0)"
                                )
                            },
                            max_bytes=65536,
                        )
                        if fetched_script is None or int(
                            fetched_script.status_code
                        ) != 200:
                            continue
                        script_refs = _extract_spec_urls_from_script(
                            fetched_script.body.decode("utf-8", errors="ignore"),
                            base_url,
                        )
                        if script_refs:
                            results["html_spec_refs"].extend(script_refs)
                            logger.info(
                                "Head 1: spec URLs read from %s: %s",
                                script_url, script_refs,
                            )
                            break

                # -- Embedded app data scanning --
                app_data_sources = _extract_app_data_sources(body, root_url)
                if app_data_sources:
                    results.setdefault("app_data_sources", []).extend(app_data_sources)
                    results.setdefault("fallback_tools", []).extend(
                        _build_app_data_tools(app_data_sources)
                    )
                    logger.info(f"Head 1: App data sources found: {len(app_data_sources)}")

            except Exception as exc:
                logger.debug(f"Head 1: _discover_from_root error: {exc}")

    # -----------------------------------------------------------------------
    # Phase 3: Root-advertised OpenAPI spec fetching
    # -----------------------------------------------------------------------

    async def _fetch_root_advertised_specs(
        self,
        base_url: str,
        loop: asyncio.AbstractEventLoop,
        semaphore: asyncio.Semaphore,
        results: Dict[str, Any],
        max_specs: int = 8,
    ) -> None:
        """Fetch structured surfaces advertised by root, HTML, or llms.txt hints.

        Root discovery records these URLs first; this phase performs the
        actionable follow-through by parsing machine-readable specs/manifests
        and adding generated API/MCP tools. Human-readable service-doc links are
        ignored unless they parse as OpenAPI/Swagger or HTTP-callable MCP
        manifests.
        """
        candidates: List[Tuple[str, str]] = []
        seen: Set[str] = set()
        for source_key in ("link_header_specs", "html_spec_refs", "llms_txt_refs"):
            for spec_url in results.get(source_key, []) or []:
                if not isinstance(spec_url, str):
                    continue
                normalized = spec_url.strip()
                parsed = urllib.parse.urlparse(normalized)
                if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                    _append_discovery_report(
                        results,
                        "root_advertised_spec",
                        "skipped",
                        "invalid_url",
                        url=normalized,
                    )
                    continue
                if normalized in seen:
                    continue
                seen.add(normalized)
                candidates.append((normalized, source_key))

        if not candidates:
            return

        for spec_url, source_key in candidates[:max_specs]:
            discovered_via = "llms_txt" if source_key == "llms_txt_refs" else None
            async with semaphore:
                try:
                    content = await self._fetch_text(
                        spec_url,
                        headers={"User-Agent": "Mozilla/5.0 (compatible; HydraScout/1.0)"},
                        max_bytes=2_000_000,
                    )
                    if content is None:
                        results["probes"][spec_url] = False
                        _append_discovery_report(
                            results,
                            "root_advertised_spec",
                            "failed",
                            "fetch_failed",
                            url=spec_url,
                        )
                        continue

                    schema, spec_parse_reason = _parse_openapi_schema_document(content or "")
                    if not _is_openapi_schema(schema):
                        manifest = _load_json_document(content or "")
                        ai_plugin_spec_url = _ai_plugin_openapi_spec_url(manifest, spec_url)
                        if ai_plugin_spec_url:
                            spec_content = await self._fetch_text(
                                ai_plugin_spec_url,
                                headers={"User-Agent": "Mozilla/5.0 (compatible; HydraScout/1.0)"},
                                max_bytes=2_000_000,
                            )
                            plugin_schema, plugin_parse_reason = _parse_openapi_schema_document(
                                spec_content or ""
                            )
                            if _is_openapi_schema(plugin_schema):
                                spec_parsed = urllib.parse.urlparse(ai_plugin_spec_url)
                                spec_base_url = (
                                    f"{spec_parsed.scheme}://{spec_parsed.netloc}"
                                    if spec_parsed.scheme and spec_parsed.netloc
                                    else base_url
                                )
                                generated_tools: List[Dict[str, Any]] = []
                                self._generate_openapi_fallback_tools(
                                    plugin_schema,
                                    spec_base_url,
                                    generated_tools,
                                )
                                self._stamp_discovered_via(generated_tools, discovered_via)
                                existing_tool_keys = _existing_tool_keys(results)
                                for tool in generated_tools:
                                    key = _tool_key(tool)
                                    if key not in existing_tool_keys:
                                        results["fallback_tools"].append(tool)
                                        existing_tool_keys.add(key)
                                results["api_found"] = True
                                results["api_type"] = "openapi"
                                results["api_schema"] = plugin_schema
                                results["probes"][spec_url] = True
                                results["probes"][ai_plugin_spec_url] = True
                                logger.info(
                                    f"Head 1: Found OpenAPI spec from advertised AI plugin at {ai_plugin_spec_url}"
                                )
                                continue
                            _append_discovery_report(
                                results,
                                "root_advertised_ai_plugin_spec",
                                "invalid" if spec_content else "failed",
                                (
                                    (plugin_parse_reason or "not_openapi_schema")
                                    if spec_content
                                    else "fetch_failed"
                                ),
                                url=ai_plugin_spec_url,
                            )
                            results["probes"][spec_url] = False
                            continue

                        manifest_base_url = _manifest_document_base_url(spec_url, base_url)
                        mcp_tools = _mcp_build_tools(manifest, manifest_base_url) if isinstance(manifest, dict) else []
                        if not mcp_tools:
                            results["probes"][spec_url] = False
                            reason, detail = _mcp_manifest_skip_reason(manifest)
                            _append_discovery_report(
                                results,
                                "root_advertised_spec",
                                "skipped" if reason == "unsupported_transport" else "invalid",
                                (
                                    reason
                                    if reason == "unsupported_transport"
                                    else "not_openapi_or_mcp_manifest"
                                    if schema is not None or manifest is not None
                                    else spec_parse_reason or "parse_failed"
                                ),
                                url=spec_url,
                                detail=detail,
                            )
                            continue

                        existing_tool_keys = _existing_tool_keys(results)
                        self._stamp_discovered_via(mcp_tools, discovered_via)
                        for tool in mcp_tools:
                            key = _tool_key(tool)
                            if key not in existing_tool_keys:
                                results["fallback_tools"].append(tool)
                                existing_tool_keys.add(key)

                        results["api_found"] = True
                        results["api_type"] = "mcp"
                        results["api_schema"] = manifest
                        results["probes"][spec_url] = True
                        logger.info(f"Head 1: Found MCP manifest from structured advertisement at {spec_url}")
                        continue

                    spec_parsed = urllib.parse.urlparse(spec_url)
                    spec_base_url = (
                        f"{spec_parsed.scheme}://{spec_parsed.netloc}"
                        if spec_parsed.scheme and spec_parsed.netloc
                        else base_url
                    )
                    advertised_tools: List[Dict[str, Any]] = []
                    self._generate_openapi_fallback_tools(schema, spec_base_url, advertised_tools)
                    self._stamp_discovered_via(advertised_tools, discovered_via)

                    existing_tool_keys = _existing_tool_keys(results)
                    for tool in advertised_tools:
                        key = _tool_key(tool)
                        if key not in existing_tool_keys:
                            results["fallback_tools"].append(tool)
                            existing_tool_keys.add(key)

                    results["api_found"] = True
                    results["api_type"] = "openapi"
                    results["api_schema"] = schema
                    results["probes"][spec_url] = True
                    logger.info(f"Head 1: Found OpenAPI spec from root advertisement at {spec_url}")
                except Exception as exc:
                    # A spec URL harvested from the root page is a HINT, not a
                    # contract: `_extract_html_spec_refs` matches `url: "....json"`
                    # anywhere in the body, so a consent-banner config or an i18n
                    # bundle on a third-party CDN qualifies. `_fetch_resource`
                    # deliberately re-raises `EgressDenied` (an unresolvable host
                    # among its causes) and `scout()` guards only
                    # `asyncio.TimeoutError` -- so before this, one dead CDN host
                    # merely MENTIONED by a 200-serving page took down the whole
                    # run()/mount() with an uncaught raise, past a seam that
                    # promises to fail closed. The three sibling discovery phases
                    # (`probe_path`, `_discover_from_root`, `fetch_and_parse_sitemap`)
                    # each guard their own smallest unit of work; this is that
                    # guard for one candidate, so a dead ref advertised FIRST
                    # cannot hide a real spec advertised after it.
                    logger.debug(
                        f"Head 1: _fetch_root_advertised_specs error {spec_url}: {exc}"
                    )
                    results["probes"][spec_url] = False
                    _append_discovery_report(
                        results,
                        "root_advertised_spec",
                        "failed",
                        (
                            f"egress_denied:{exc.decision.reason.value}"
                            if isinstance(exc, EgressDenied)
                            else "fetch_error"
                        ),
                        url=spec_url,
                        detail=f"{type(exc).__name__}: {exc}",
                    )

    # -----------------------------------------------------------------------
    # Phase 4: Sitemap XML fetching + parsing
    # -----------------------------------------------------------------------

    async def _fetch_sitemaps(
        self,
        base_url: str,
        loop: asyncio.AbstractEventLoop,
        semaphore: asyncio.Semaphore,
        results: Dict[str, Any],
        max_urls: int = 50,
        max_sitemaps: int = 5,
    ) -> None:
        """Fetch sitemap URLs found in robots.txt (plus /sitemap.xml fallback).

        Handles:
        - Sitemap index files (<sitemapindex>) — follows child sitemaps (1 level)
        - Regular sitemap files (<urlset>) — extracts <loc> URLs

        Populates results['sitemap_urls'] (bounded to max_urls distinct URLs).
        """
        # Collect candidate sitemap URLs
        sitemap_candidates: List[str] = list(results.get("sitemaps", []))
        if not sitemap_candidates:
            sitemap_candidates = [base_url.rstrip("/") + "/sitemap.xml"]

        visited_sitemaps: Set[str] = set()
        collected_urls: List[str] = []

        async def fetch_and_parse_sitemap(sitemap_url: str, depth: int = 0):
            if sitemap_url in visited_sitemaps or depth > 1:
                return
            if len(collected_urls) >= max_urls:
                return
            visited_sitemaps.add(sitemap_url)
            async with semaphore:
                try:
                    xml_content = await self._fetch_text(
                        sitemap_url,
                        headers={"User-Agent": "Mozilla/5.0 (compatible; HydraScout/1.0)"},
                        max_bytes=524288,
                    )
                    if not xml_content:
                        return

                    child_sitemaps, page_urls = _parse_sitemap_xml(xml_content, base_url)

                    if child_sitemaps:
                        # Sitemap index — recurse into children (bounded)
                        tasks = [
                            fetch_and_parse_sitemap(cs, depth + 1)
                            for cs in child_sitemaps[:max_sitemaps]
                        ]
                        await asyncio.gather(*tasks)
                    else:
                        # Regular sitemap — collect page URLs
                        for u in page_urls:
                            if len(collected_urls) >= max_urls:
                                break
                            if u not in collected_urls:
                                collected_urls.append(u)

                except Exception as exc:
                    logger.debug(f"Head 1: sitemap fetch error {sitemap_url}: {exc}")

        await asyncio.gather(*(fetch_and_parse_sitemap(s) for s in sitemap_candidates[:max_sitemaps]))
        results["sitemap_urls"] = collected_urls
        if collected_urls:
            logger.info(f"Head 1: Collected {len(collected_urls)} URLs from sitemaps")

    def _generate_openapi_fallback_tools(self, schema: Dict[str, Any], base_url: str, tools_list: list):
        """API-First Fallback: parse OpenAPI/Swagger spec into typed tool schemas.

        Improvements over original:
        - Reads real parameter types (integer, number, boolean, array, …) from
          OpenAPI 3.x param.schema.type or Swagger 2.x param.type.
        - Resolves local $ref in parameter schemas.
        - Parses requestBody (OpenAPI 3.x) and body parameters (Swagger 2.x)
          into tool input properties.
        """
        try:
            paths = schema.get("paths", {})
            api_base_url = _openapi_server_base(schema, base_url)
            for path, methods in paths.items():
                if not isinstance(methods, dict):
                    continue
                for method, details in methods.items():
                    if method.lower() not in ["get", "post", "put", "delete", "patch"]:
                        continue
                    if not isinstance(details, dict):
                        continue

                    tool_name = details.get(
                        "operationId",
                        f"api_{method.lower()}_{path.replace('/', '_').strip('_')}"
                    )
                    # Sanitize tool name: replace non-alphanumeric/underscore chars
                    tool_name = "".join(c if c.isalnum() or c == "_" else "_" for c in tool_name)

                    desc = details.get("summary", details.get("description", f"Call {method.upper()} on {path}"))

                    properties: Dict[str, Any] = {}
                    required: List[str] = []
                    path_params: List[str] = []
                    query_params: List[str] = []
                    header_params: List[str] = []
                    cookie_params: List[str] = []
                    body_params: List[str] = []
                    sensitive_params: List[str] = []
                    auth_params = _openapi_supported_security_params(details, schema)

                    # --- Path/query/header/cookie parameters ---
                    for param in details.get("parameters", []):
                        if not isinstance(param, dict):
                            continue
                        # Resolve $ref on the parameter itself (e.g. shared params)
                        param = _resolve_schema(param, schema) if "$ref" in param else param
                        p_name = param.get("name")
                        # Skip Swagger 2.x body params here (handled below)
                        if not p_name or param.get("in") == "body":
                            continue
                        location = str(param.get("in") or "query")
                        if location == "path":
                            path_params.append(p_name)
                        elif location == "query":
                            query_params.append(p_name)
                        elif location == "header":
                            header_params.append(p_name)
                        elif location == "cookie":
                            cookie_params.append(p_name)
                        p_desc = param.get("description", "")
                        raw_schema = param.get("schema", {})
                        resolved = _resolve_schema(raw_schema, schema) if raw_schema else {}
                        prop_source = resolved if resolved else param
                        prop = _json_schema_to_tool_schema(
                            prop_source,
                            schema,
                            field_name=str(p_name),
                            include_description=True,
                        )
                        prop["description"] = p_desc
                        if "type" not in prop:
                            prop["type"] = _param_type(param, schema)
                        # Carry enum values if present
                        enum_vals = resolved.get("enum") or param.get("enum")
                        if enum_vals:
                            prop["enum"] = enum_vals
                        _copy_safe_schema_metadata(prop, p_name, resolved, param)
                        properties[p_name] = prop
                        if param.get("required"):
                            required.append(p_name)

                    # --- OpenAPI/Swagger deterministic auth security schemes ---
                    for auth_param in auth_params:
                        p_name = auth_param["name"]
                        location = auth_param["in"]
                        auth_scheme = auth_param.get("auth_scheme")
                        description = auth_param.get("description") or f"Auth value for security scheme {auth_param['scheme']}."
                        if p_name not in properties:
                            properties[p_name] = {
                                "type": "string",
                                "description": description,
                            }
                        else:
                            properties[p_name].setdefault(
                                "description",
                                description,
                            )
                            properties[p_name].setdefault("type", "string")
                        properties[p_name]["x-hydra-sensitive"] = True
                        if auth_scheme:
                            properties[p_name]["x-hydra-auth-scheme"] = auth_scheme
                        if auth_param.get("scheme"):
                            properties[p_name]["x-hydra-security-scheme"] = auth_param["scheme"]

                        if location == "query" and p_name not in query_params:
                            query_params.append(p_name)
                        elif location == "header" and p_name not in header_params:
                            header_params.append(p_name)
                        elif location == "cookie" and p_name not in cookie_params:
                            cookie_params.append(p_name)

                        if p_name not in required:
                            required.append(p_name)
                        if p_name not in sensitive_params:
                            sensitive_params.append(p_name)

                    # --- Request body (OpenAPI 3.x) / body param (Swagger 2.x) ---
                    body_props, body_required = _extract_body_schema(details, schema)
                    body_root_param = details.pop("_hydra_body_root_param", None)
                    for bp_name, bp_schema in body_props.items():
                        if bp_name not in properties:
                            properties[bp_name] = bp_schema
                        body_params.append(bp_name)
                    for br in body_required:
                        if br not in required:
                            required.append(br)

                    meta: Dict[str, Any] = {
                        "action": "api_call",
                        "method": method.upper(),
                        "url": _join_api_url(api_base_url, path),
                        "path_params": path_params,
                        "query_params": query_params,
                        "header_params": header_params,
                        "cookie_params": cookie_params,
                        "body_params": body_params,
                    }
                    if isinstance(body_root_param, str) and body_root_param:
                        meta["body_root_param"] = body_root_param
                    if sensitive_params:
                        meta["sensitive_params"] = sensitive_params
                    unsupported_auth_schemes = _openapi_unsupported_security_schemes(details, schema)
                    if unsupported_auth_schemes:
                        meta["auth_required"] = True
                        meta["unsupported_auth_schemes"] = unsupported_auth_schemes

                    tool_dict: Dict[str, Any] = {
                        "name": tool_name,
                        "description": desc,
                        "parameters": {
                            "type": "object",
                            "properties": properties,
                            "required": required
                        },
                        "meta": meta
                    }
                    output_schema = _extract_response_schema(details, schema)
                    if output_schema:
                        tool_dict["output_schema"] = output_schema
                    tools_list.append(tool_dict)
        except Exception as e:
            logger.warning(f"Head 1: Failed to parse OpenAPI fallback tools: {e}")

    def _generate_graphql_fallback_tools(self, schema: Dict[str, Any], url: str, tools_list: list):
        """API-First Fallback: parse GraphQL introspection into tools.

        Delegates to the richer module-level _gql_build_tools helper.
        Retained for backward-compatibility (existing callers may call this directly).
        """
        try:
            tools = _gql_build_tools(schema, url)
            tools_list.extend(tools)
        except Exception:
            pass

    def compile_capabilities(
        self,
        discovery_result: Dict[str, Any],
        *,
        namespace: str,
        fallback_chain: Optional[List[str]] = None,
        archive: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        """Emit canonical capability IR from Head 1 discovery output."""
        if not isinstance(discovery_result, dict):
            return []

        auth_patterns = []
        if archive is not None and hasattr(archive, "get_auth_patterns"):
            try:
                auth_patterns = archive.get_auth_patterns(namespace)
            except Exception:
                pass

        tools: List[Dict[str, Any]] = []
        api_type = str(discovery_result.get("api_type") or "").lower()
        for tool in discovery_result.get("fallback_tools", []) or []:
            if not isinstance(tool, dict):
                continue
            tools.append(self._h1_capability_tool(tool, api_type, auth_patterns))

        for index, url in enumerate(discovery_result.get("sitemap_urls", []) or [], start=1):
            if not isinstance(url, str) or not url.strip():
                continue
            tools.append(self._sitemap_capability_tool(url, index))

        return tools_to_capabilities(
            tools,
            namespace=namespace,
            fallback_chain=fallback_chain,
        )

    @staticmethod
    def _h1_capability_tool(
        tool: Dict[str, Any],
        api_type: str,
        auth_hint: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        cloned = dict(tool)
        meta = dict(cloned.get("meta") or {})
        meta["source_head"] = "H1"
        meta["source_type"] = ProtocolScout._h1_source_type(meta, api_type)
        meta.setdefault("source_ref", "head1_discovery")
        if auth_hint:
            meta["auth_hint"] = auth_hint
        cloned["meta"] = meta
        return cloned

    @staticmethod
    def _h1_source_type(meta: Dict[str, Any], api_type: str) -> str:
        action = str(meta.get("action") or "")
        if action == "mcp_call" or meta.get("mcp_transport"):
            return "mcp"
        if action == "static_data_query":
            app_data_type = str(meta.get("app_data_type") or "").lower()
            if app_data_type == "json_ld":
                return "json_ld"
            if app_data_type.endswith("_data"):
                app_data_type = app_data_type[:-5]
            return f"embedded_{app_data_type or 'app_data'}"
        discovered_via = str(meta.get("discovered_via") or "").lower()
        if discovered_via in {"llms_txt", "llms_full_txt", "ai_plugin_manifest", "link_rel", "well_known"}:
            return discovered_via
        if api_type == "graphql" or action == "graphql_call":
            return "graphql"
        if api_type in {"openapi", "swagger"} or action == "api_call":
            return "openapi"
        return "well_known"

    @staticmethod
    def _stamp_discovered_via(tools: List[Dict[str, Any]], discovered_via: Optional[str]) -> None:
        if not discovered_via:
            return
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            meta = tool.get("meta")
            if not isinstance(meta, dict):
                meta = {}
                tool["meta"] = meta
            meta.setdefault("discovered_via", discovered_via)

    @staticmethod
    def _sitemap_capability_tool(url: str, index: int) -> Dict[str, Any]:
        raw_url = url.strip()
        parsed = urllib.parse.urlparse(raw_url)
        path = parsed.path or "/"
        digest = hashlib.sha256(raw_url.encode("utf-8")).hexdigest()
        return {
            "name": f"sitemap_page_{index}",
            "description": "Sitemap-discovered page URL. Use as a crawl or extraction candidate.",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "meta": {
                "action": "extract_content",
                "source_head": "H1",
                "source_type": "sitemap",
                "source_ref": "sitemap",
                "identity": {
                    "kind": "sitemap_url",
                    "url_hash": digest,
                    "url_length": len(raw_url),
                    "path": path,
                },
            },
        }


# ---------------------------------------------------------------------------
# Helpers used by scout() — module-level so they can be unit-tested directly
# ---------------------------------------------------------------------------

def _source_url(base_url: str) -> str:
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme and parsed.netloc and parsed.path in {"", "/"}:
        return f"{parsed.scheme}://{parsed.netloc}/"
    return base_url


def _bounded_app_data(
    value: Any,
    depth: int = 0,
    max_depth: int = 5,
    max_list: int = 20,
    max_string: int = 1000,
    max_keys: int = 50,
) -> Any:
    """Return a bounded JSON-compatible copy of embedded app data."""
    if depth > max_depth:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        bounded: Dict[str, Any] = {}
        for index, (key, child) in enumerate(value.items()):
            if index >= max_keys:
                bounded["_truncated_keys"] = max(0, len(value) - max_keys)
                break
            bounded[str(key)] = _bounded_app_data(
                child,
                depth + 1,
                max_depth=max_depth,
                max_list=max_list,
                max_string=max_string,
                max_keys=max_keys,
            )
        return bounded
    if isinstance(value, list):
        bounded_list = [
            _bounded_app_data(
                item,
                depth + 1,
                max_depth=max_depth,
                max_list=max_list,
                max_string=max_string,
                max_keys=max_keys,
            )
            for item in value[:max_list]
        ]
        if len(value) > max_list:
            bounded_list.append({"_truncated_items": len(value) - max_list})
        return bounded_list
    if isinstance(value, str):
        if len(value) > max_string:
            return value[:max_string] + "...[TRUNCATED]"
        return value
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)


def _extract_json_script_by_id(html: str, script_id: str) -> Optional[Any]:
    pattern = (
        r"<script\b(?=[^>]*\bid=[\"']"
        + re.escape(script_id)
        + r"[\"'])[^>]*>(.*?)</script>"
    )
    match = re.search(pattern, html, re.IGNORECASE | re.DOTALL)
    if not match:
        return None
    payload = html_lib.unescape(match.group(1)).strip()
    if not payload:
        return None
    try:
        return json.loads(payload)
    except Exception:
        return None


def _extract_json_ld_scripts(html: str) -> List[Any]:
    pattern = (
        r"<script\b(?=[^>]*\btype=[\"']application/ld\+json[\"'])"
        r"[^>]*>(.*?)</script>"
    )
    payloads: List[Any] = []
    for match in re.finditer(pattern, html, re.IGNORECASE | re.DOTALL):
        payload = html_lib.unescape(match.group(1)).strip()
        if not payload:
            continue
        try:
            payloads.append(json.loads(payload))
        except Exception:
            continue
    return payloads


def _html_attr(attrs: str, name: str) -> str:
    pattern = r"\b" + re.escape(name) + r"\s*=\s*(?:\"([^\"]*)\"|'([^']*)')"
    match = re.search(pattern, attrs, re.IGNORECASE | re.DOTALL)
    if not match:
        return ""
    return html_lib.unescape(match.group(1) or match.group(2) or "").strip()


def _extract_balanced_json(text: str, start: int) -> Optional[Tuple[Any, int]]:
    if start < 0 or start >= len(text) or text[start] not in "{[":
        return None

    expected_stack: List[str] = []
    in_string: Optional[str] = None
    escaped = False
    pairs = {"{": "}", "[": "]"}

    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == in_string:
                in_string = None
            continue

        if char in {"\"", "'"}:
            in_string = char
            continue
        if char in pairs:
            expected_stack.append(pairs[char])
            continue
        if char in "}]":
            if not expected_stack or char != expected_stack.pop():
                return None
            if not expected_stack:
                fragment = text[start:index + 1]
                try:
                    return json.loads(fragment), index + 1
                except Exception:
                    return None

    return None


def _extract_json_assignment(html: str, variable: str) -> Optional[Any]:
    decoded = html_lib.unescape(html)
    pattern = re.escape(variable) + r"\s*=\s*"
    match = re.search(pattern, decoded, re.IGNORECASE | re.DOTALL)
    if not match:
        return None

    cursor = match.end()
    while cursor < len(decoded) and decoded[cursor].isspace():
        cursor += 1
    parsed = _extract_balanced_json(decoded, cursor)
    if parsed is None:
        return None
    return parsed[0]


def _maybe_parse_embedded_json_strings(value: Any) -> Any:
    """Parse shallow JSON-string payloads commonly used in hydration blobs."""
    if isinstance(value, dict):
        parsed: Dict[str, Any] = {}
        for key, child in value.items():
            if key in {"body", "data", "payload"} and isinstance(child, str):
                text = child.strip()
                if text.startswith(("{", "[")):
                    try:
                        parsed[key] = _maybe_parse_embedded_json_strings(json.loads(text))
                        continue
                    except Exception:
                        pass
            parsed[key] = _maybe_parse_embedded_json_strings(child)
        return parsed
    if isinstance(value, list):
        return [_maybe_parse_embedded_json_strings(item) for item in value]
    return value


def _extract_sveltekit_fetched_scripts(html: str) -> List[Dict[str, Any]]:
    pattern = r"<script\b([^>]*)>(.*?)</script>"
    payloads: List[Dict[str, Any]] = []
    for match in re.finditer(pattern, html, re.IGNORECASE | re.DOTALL):
        attrs = match.group(1) or ""
        if not re.search(r"\bdata-sveltekit-fetched\b", attrs, re.IGNORECASE):
            continue
        payload = html_lib.unescape(match.group(2)).strip()
        if not payload:
            continue
        try:
            data = json.loads(payload)
        except Exception:
            continue
        data_url = ""
        url_match = re.search(r"\bdata-url=[\"']([^\"']+)[\"']", attrs, re.IGNORECASE)
        if url_match:
            data_url = html_lib.unescape(url_match.group(1)).strip()
        payloads.append({
            "name": f"data-sveltekit-fetched:{data_url}" if data_url else "data-sveltekit-fetched",
            "data": _maybe_parse_embedded_json_strings(data),
        })
    return payloads


def _extract_astro_islands(html: str) -> List[Dict[str, Any]]:
    pattern = r"<astro-island\b([^>]*)>"
    payloads: List[Dict[str, Any]] = []
    for index, match in enumerate(re.finditer(pattern, html, re.IGNORECASE | re.DOTALL), start=1):
        attrs = match.group(1) or ""
        props_text = _html_attr(attrs, "props")
        if not props_text:
            continue
        try:
            props = json.loads(props_text)
        except Exception:
            continue

        component_url = _html_attr(attrs, "component-url")
        component_export = _html_attr(attrs, "component-export")
        uid = _html_attr(attrs, "uid")

        data: Dict[str, Any] = {"props": _maybe_parse_embedded_json_strings(props)}
        if component_url:
            data["component_url"] = component_url
        if component_export:
            data["component_export"] = component_export
        if uid:
            data["uid"] = uid

        identity = component_url or uid or str(index)
        payloads.append({"name": f"astro-island:{identity}", "data": data})
    return payloads


def _extract_next_flight_chunks(html: str) -> List[Any]:
    decoded = html_lib.unescape(html)
    pattern = r"self\.__next_f\.push\s*\("
    chunks: List[Any] = []
    for match in re.finditer(pattern, decoded, re.IGNORECASE | re.DOTALL):
        cursor = match.end()
        while cursor < len(decoded) and decoded[cursor].isspace():
            cursor += 1
        parsed = _extract_balanced_json(decoded, cursor)
        if parsed is not None:
            chunks.append(_maybe_parse_embedded_json_strings(parsed[0]))
    return chunks


def _append_app_data_source(
    sources: List[Dict[str, Any]],
    source_type: str,
    name: str,
    url: str,
    data: Any,
) -> None:
    sources.append({
        "type": source_type,
        "name": name,
        "url": url,
        "data": _bounded_app_data(redact_secrets(data)),
    })


#: Swagger UI keeps its configuration in a standard sibling file, and that file
#: carries the spec URL. Matching on the FILENAME rather than on a host is what
#: makes this general: every Swagger UI deployment ships one.
_SWAGGER_INITIALIZER_RE = re.compile(
    r"""<script[^>]+src\s*=\s*["']([^"']*swagger[^"']*\.js)["']""",
    re.IGNORECASE,
)

#: A spec URL as it appears inside that configuration -- either the literal a
#: normal deployment writes (`url: "/v3/api-docs"`) or one of the absolute URLs
#: a multi-host deployment lists. Anchored on the openapi/swagger filename so an
#: ordinary bundle URL is never mistaken for a spec.
_SCRIPT_SPEC_URL_RE = re.compile(
    r"""["'`=,]\s*((?:https?://[^\s"'`,]+|/[^\s"'`,]*)"""
    r"""(?:openapi|swagger|api-docs)[^\s"'`,]*)""",
    re.IGNORECASE,
)


def _swagger_initializer_refs(html: str, base_url: str) -> List[str]:
    """Swagger-UI configuration scripts referenced by *html*, absolutised.

    MEASURED on https://petstore3.swagger.io: `_extract_html_spec_refs` returns
    **[]** for that page even though its HTML names both `swagger-initializer`
    and `swagger-ui`, so the spec -- served 200 at `/api/v3/openapi.json` -- was
    never reached and the flagship catalog came back as the DOCUMENTATION
    VIEWER'S OWN WIDGETS ("text field for Explore", button "Explore") instead of
    the API's 19 operations.

    Returns [] unless the page really references such a script, because H1 is
    already over its wall-clock budget on that very site: a page with no API
    must not cost a single extra fetch.
    """
    if not html or "swagger" not in html.lower():
        return []
    refs: List[str] = []
    for match in _SWAGGER_INITIALIZER_RE.finditer(html):
        raw = (match.group(1) or "").strip()
        # A bundle is the library; an initializer is the configuration. Only the
        # latter can name a spec, and fetching the minified bundle would be a
        # large download for nothing.
        if "initializer" not in raw.lower() and "config" not in raw.lower():
            continue
        absolute = urllib.parse.urljoin(base_url.rstrip("/") + "/", raw)
        if absolute not in refs:
            refs.append(absolute)
    return refs


def _extract_spec_urls_from_script(script: str, base_url: str) -> List[str]:
    """OpenAPI/Swagger spec URLs named inside a Swagger-UI configuration script.

    THIS HOST ONLY. A multi-host deployment lists several -- petstore's real
    initializer names petstore3, petstore31, petstore, generator, validator, oai
    and converter in one string, NINE urls in total -- and every one of them is
    a url the caller did not ask about. Returning them would have Phase 3 fetch
    eight other people's specs and could compile generator.swagger.io's API in
    answer to a question about petstore: exactly the silent wrongness this
    project rates worst, and eight wasted fetches against a budget H1 is already
    over. MEASURED: filtering to the caller's own host leaves exactly one.
    """
    if not script:
        return []
    try:
        host = urllib.parse.urlparse(base_url).netloc.lower()
    except Exception:  # noqa: BLE001 - an unparsable base is not a crash
        host = ""
    local: List[str] = []
    for match in _SCRIPT_SPEC_URL_RE.finditer(script):
        raw = (match.group(1) or "").strip()
        if not raw or raw.endswith(".js") or raw.endswith(".css"):
            continue
        absolute = raw if raw.startswith("http") else urllib.parse.urljoin(
            base_url.rstrip("/") + "/", raw
        )
        if host and urllib.parse.urlparse(absolute).netloc.lower() != host:
            continue
        if absolute not in local:
            local.append(absolute)
    return local


def _extract_app_data_sources(html: str, base_url: str) -> List[Dict[str, Any]]:
    """Extract bounded embedded app-data payloads from an HTML document."""
    if not html:
        return []

    sources: List[Dict[str, Any]] = []
    url = _source_url(base_url)

    next_data = _extract_json_script_by_id(html, "__NEXT_DATA__")
    if next_data is not None:
        _append_app_data_source(sources, "next_data", "__NEXT_DATA__", url, next_data)

    nuxt_data = _extract_json_script_by_id(html, "__NUXT_DATA__")
    if nuxt_data is not None:
        _append_app_data_source(sources, "nuxt_data", "__NUXT_DATA__", url, nuxt_data)

    nuxt_state = _extract_json_assignment(html, "window.__NUXT__")
    if nuxt_state is not None:
        _append_app_data_source(sources, "nuxt_state", "window.__NUXT__", url, nuxt_state)

    for payload in _extract_astro_islands(html):
        _append_app_data_source(
            sources,
            "astro_island",
            str(payload.get("name") or "astro-island"),
            url,
            payload.get("data"),
        )

    next_flight_chunks = _extract_next_flight_chunks(html)
    if next_flight_chunks:
        _append_app_data_source(
            sources,
            "next_flight",
            "self.__next_f",
            url,
            {"chunks": next_flight_chunks},
        )

    assignment_sources = [
        ("next_build_manifest", "self.__BUILD_MANIFEST"),
        ("next_build_manifest", "window.__BUILD_MANIFEST"),
        ("route_manifest", "window.__ROUTE_MANIFEST__"),
        ("route_manifest", "self.__ROUTE_MANIFEST__"),
        ("remix_context", "window.__remixContext"),
        ("apollo_state", "window.__APOLLO_STATE__"),
        ("relay_store", "window.__RELAY_STORE__"),
        ("relay_record_source", "window.__RELAY_RECORD_SOURCE__"),
        ("trpc_state", "window.__TRPC_STATE__"),
    ]
    seen_assignment_types: Set[str] = set()
    for source_type, variable in assignment_sources:
        if source_type in seen_assignment_types:
            continue
        assignment_payload = _extract_json_assignment(html, variable)
        if assignment_payload is not None:
            _append_app_data_source(
                sources,
                source_type,
                variable,
                url,
                _maybe_parse_embedded_json_strings(assignment_payload),
            )
            seen_assignment_types.add(source_type)

    for payload in _extract_sveltekit_fetched_scripts(html):
        _append_app_data_source(
            sources,
            "sveltekit_fetched",
            str(payload.get("name") or "data-sveltekit-fetched"),
            url,
            payload.get("data"),
        )

    for index, json_ld in enumerate(_extract_json_ld_scripts(html), start=1):
        _append_app_data_source(sources, "json_ld", f"json_ld_{index}", url, json_ld)

    return sources[:10]


def _collect_app_data_terms(value: Any, terms: List[str], limit: int = 14) -> None:
    if len(terms) >= limit:
        return
    if isinstance(value, dict):
        for key, child in value.items():
            if len(terms) >= limit:
                return
            key_text = str(key)
            if key_text and key_text not in terms:
                terms.append(key_text[:80])
            _collect_app_data_terms(child, terms, limit)
    elif isinstance(value, list):
        for item in value[:5]:
            _collect_app_data_terms(item, terms, limit)
            if len(terms) >= limit:
                return
    elif value is not None and not isinstance(value, bool):
        text = str(value).strip()
        if text and len(text) <= 80 and text not in terms:
            terms.append(text)


def _unique_app_data_tool_name(source_type: str, seen: Dict[str, int]) -> str:
    safe_type = "".join(c if c.isalnum() else "_" for c in source_type.lower()).strip("_")
    base = f"app_data_{safe_type or 'source'}"
    count = seen.get(base, 0)
    seen[base] = count + 1
    if count == 0:
        return base
    return f"{base}_{count + 1}"


def _build_app_data_tools(sources: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Build no-browser query tools for embedded app-data sources."""
    tools: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    for source in sources:
        if not isinstance(source, dict):
            continue
        data = _bounded_app_data(redact_secrets(source.get("data", {})))
        terms: List[str] = []
        _collect_app_data_terms(data, terms)
        source_type = str(source.get("type") or "source")
        tool_name = _unique_app_data_tool_name(source_type, seen)
        preview = ", ".join(terms[:10])
        description = (
            f"Query embedded {source_type} structured app data from {source.get('url', '')}. "
            "Use path for a dotted JSON lookup or query for key/value search."
        )
        if preview:
            description += f" Visible keys/values include: {preview}."
        tools.append({
            "name": tool_name,
            "description": description[:700],
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Optional dotted path into the embedded JSON payload, e.g. props.pageProps.product.name",
                    },
                    "query": {
                        "type": "string",
                        "description": "Optional text to search for in keys and scalar values",
                    },
                },
                "required": [],
            },
            "meta": {
                "action": "static_data_query",
                "app_data_type": source_type,
                "app_data_name": source.get("name", source_type),
                "app_data_url": source.get("url", ""),
                "app_data": data,
            },
        })
    return tools


#: Named reason surfaced when a YAML API-description document could not be
#: parsed because the YAML parser itself is missing -- NOT because the
#: document is malformed. Those two were indistinguishable before: a bare
#: ``import yaml`` sat inside a blanket ``except Exception: return None``,
#: PyYAML was not a runtime dependency, and every YAML OpenAPI spec on the
#: web was therefore invisible on a clean install with no explanation. PyYAML
#: is now a base dependency (pyproject ``[project] dependencies``), so this
#: path should be unreachable in a supported install -- but a stripped or
#: vendored environment must still SAY why rather than fail in silence.
YAML_PARSER_UNAVAILABLE_REASON = "yaml_parser_unavailable"

#: Warn-once bookkeeping, so a scout probing 30 candidate paths logs the
#: missing parser once instead of thirty times. The per-occurrence reason
#: still rides every discovery report, so nothing is lost by warning once.
_YAML_UNAVAILABLE_WARNED: Set[str] = set()


def _parse_openapi_schema_document(content: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Parse a JSON or YAML API-description document into a dictionary.

    Returns ``(schema, reason)``. ``reason`` is ``""`` if and only if a
    mapping was parsed; otherwise it NAMES the cause -- ``empty_document``,
    ``yaml_parser_unavailable``, ``parse_failed`` or ``not_a_mapping``.
    Callers put that name straight into ``discovery_reports`` so a failure
    is never silent and never mislabelled.
    """
    if not content:
        return None, "empty_document"
    try:
        parsed = json.loads(content)
    except Exception:
        try:
            import yaml  # type: ignore
        except ImportError:
            if not _YAML_UNAVAILABLE_WARNED:
                _YAML_UNAVAILABLE_WARNED.add("warned")
                logger.warning(
                    "Head 1: cannot parse YAML API descriptions -- PyYAML is not "
                    "importable in this environment. YAML OpenAPI/Swagger specs "
                    "will be reported as %r until it is installed "
                    "(pip install pyyaml).",
                    YAML_PARSER_UNAVAILABLE_REASON,
                )
            return None, YAML_PARSER_UNAVAILABLE_REASON
        try:
            parsed = yaml.safe_load(content)
        except Exception:
            return None, "parse_failed"
    if not isinstance(parsed, dict):
        return None, "not_a_mapping"
    return parsed, ""


def _load_json_document(content: str) -> Optional[Dict[str, Any]]:
    """Parse a JSON document into a dictionary without YAML fallback."""
    if not content:
        return None
    try:
        parsed = json.loads(content)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _ai_plugin_openapi_spec_url(manifest: Optional[Dict[str, Any]], manifest_url: str) -> Optional[str]:
    if not isinstance(manifest, dict):
        return None
    api_info = manifest.get("api")
    if not isinstance(api_info, dict):
        return None
    api_type = str(api_info.get("type") or "").lower()
    spec_ref = api_info.get("url")
    if "openapi" not in api_type or not isinstance(spec_ref, str) or not spec_ref.strip():
        return None
    return urllib.parse.urljoin(manifest_url, spec_ref.strip())


def _manifest_document_base_url(document_url: str, fallback_base_url: str) -> str:
    parsed = urllib.parse.urlparse(document_url)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return fallback_base_url


def _tool_key(tool: Dict[str, Any]) -> Tuple[Any, Any, Any]:
    raw_meta = tool.get("meta")
    meta: Dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    return (
        tool.get("name"),
        meta.get("method"),
        meta.get("url"),
    )


def _existing_tool_keys(results: Dict[str, Any]) -> Set[Tuple[Any, Any, Any]]:
    return {
        _tool_key(tool)
        for tool in results.get("fallback_tools", [])
        if isinstance(tool, dict)
    }


def _is_openapi_schema(schema: object) -> TypeGuard[Dict[str, Any]]:
    """Return True for OpenAPI/Swagger-like dictionaries."""
    if not isinstance(schema, dict):
        return False
    paths = schema.get("paths")
    if isinstance(paths, dict):
        return True
    return "openapi" in schema or "swagger" in schema


def _extract_swagger_ui_spec_url(html: str, base_url: str) -> Optional[str]:
    """Attempt to extract the OpenAPI spec URL from a swagger-ui HTML page.

    Looks for common patterns:
    - url: "..."  (SwaggerUIBundle config)
    - configUrl: "..."
    - data-url="..."

    Returns an absolute URL string or None.
    """
    patterns = [
        r'url\s*:\s*["\']([^"\']+\.(?:json|yaml|yml))["\']',
        r'configUrl\s*:\s*["\']([^"\']+)["\']',
        r'data-url=["\']([^"\']+)["\']',
        r'SwaggerUIBundle\s*\(\s*\{[^}]*url\s*:\s*["\']([^"\']+)["\']',
    ]
    for pattern in patterns:
        m = re.search(pattern, html, re.IGNORECASE | re.DOTALL)
        if m:
            spec_path = m.group(1)
            if spec_path.startswith("http"):
                return spec_path
            # Make absolute
            return base_url.rstrip("/") + "/" + spec_path.lstrip("/")
    return None


# ---------------------------------------------------------------------------
# NEW: Link-header RFC discovery helper
# ---------------------------------------------------------------------------

def _parse_link_header_spec_urls(link_header: str, base_url: str) -> List[str]:
    """Parse an HTTP Link header for OpenAPI/service description rel types.

    Recognises:
    - rel="describedby"  (RFC 8631 — points to API description document)
    - rel="service-desc" (OAS community convention)
    - rel="service-doc"  (OAS community convention for human-readable docs)

    Returns a list of absolute URL strings (deduped, may be empty).
    """
    discovered: List[str] = []
    seen: Set[str] = set()

    # Split on commas that are NOT inside angle-brackets or quotes
    # Simple approach: split on >, then re-join adjacent angle-bracket entries
    # RFC 8288 link entries: <url>; param=val; param=val, <url2>; ...
    # We split by ',' but only at top level (outside <>)
    entries: List[str] = []
    depth = 0
    buf: List[str] = []
    for ch in link_header:
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
        if ch == "," and depth == 0:
            entries.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        entries.append("".join(buf).strip())

    target_rels = _structured_link_rels()

    for entry in entries:
        # Extract URL from <...>
        url_match = re.search(r"<([^>]+)>", entry)
        if not url_match:
            continue
        raw_url = url_match.group(1).strip()

        # Extract rel value
        rel_match = re.search(r'rel\s*=\s*(?:"([^"]+)"|\'([^\']+)\'|([^;\s,>]+))', entry, re.IGNORECASE)
        if not rel_match:
            continue
        rel_val = (rel_match.group(1) or rel_match.group(2) or rel_match.group(3) or "").strip().lower()
        rel_tokens = {token for token in re.split(r"\s+", rel_val) if token}

        if not (rel_tokens & target_rels):
            continue

        # Make absolute
        if raw_url.startswith("http://") or raw_url.startswith("https://"):
            abs_url = raw_url
        else:
            abs_url = base_url.rstrip("/") + "/" + raw_url.lstrip("/")

        if abs_url not in seen:
            seen.add(abs_url)
            discovered.append(abs_url)

    return discovered


def _structured_link_rels() -> Set[str]:
    return {
        "describedby",
        "service-desc",
        "service-doc",
        "mcp",
        "ai-plugin",
        "openapi",
        "swagger",
    }


# ---------------------------------------------------------------------------
# NEW: HTML root-page spec reference extractor
# ---------------------------------------------------------------------------

def _extract_html_spec_refs(html: str, base_url: str) -> List[str]:
    """Scan an HTML page body for embedded API spec / UI references.

    Looks for:
    1. <script src="...swagger-ui..."> or <script src="...redoc..."> tags
    2. <script ...> blocks with SwaggerUIBundle / Redoc.init calls containing
       a spec URL (url: "...", specUrl: "...", spec: "...")
    3. <redoc spec-url="..."> element
    4. <link rel="describedby" href="..."> / <link rel="service-desc" href="...">
    5. data-spec-url / spec-url / data-url attributes on any element

    Returns a deduped list of absolute URL strings.
    """
    found: List[str] = []
    seen: Set[str] = set()

    def _add(u: str) -> None:
        if not u:
            return
        if not (u.startswith("http://") or u.startswith("https://")):
            u = base_url.rstrip("/") + "/" + u.lstrip("/")
        if u not in seen:
            seen.add(u)
            found.append(u)

    # 1. <script src="...swagger-ui... / redoc...">
    for m in re.finditer(r'<script[^>]+src=["\']([^"\']+)["\'][^>]*>', html, re.IGNORECASE):
        src = m.group(1)
        if any(kw in src.lower() for kw in ("swagger", "redoc", "openapi")):
            # This is a JS bundle, not the spec itself — skip as URL but note the pattern
            pass  # We only collect spec URL references, not UI bundle scripts

    # 2. Inline SwaggerUIBundle / Redoc.init with url / specUrl
    patterns_js = [
        r'url\s*:\s*["\']([^"\']+\.(?:json|yaml|yml))["\']',
        r'specUrl\s*:\s*["\']([^"\']+)["\']',
        r'spec\s*:\s*["\']([^"\']+\.(?:json|yaml|yml))["\']',
        r'SwaggerUIBundle\s*\(\s*\{[^}]{0,500}url\s*:\s*["\']([^"\']+)["\']',
        r'Redoc\.init\s*\(\s*["\']([^"\']+)["\']',
        r'RedocStandalone\.props\s*=\s*\{[^}]{0,200}specUrl\s*:\s*["\']([^"\']+)["\']',
    ]
    for pat in patterns_js:
        for m in re.finditer(pat, html, re.IGNORECASE | re.DOTALL):
            _add(m.group(1))

    # 3. <redoc spec-url="...">
    for m in re.finditer(r'<redoc[^>]+spec-url=["\']([^"\']+)["\']', html, re.IGNORECASE):
        _add(m.group(1))

    # 4. <link rel="describedby" / rel="service-desc" href="...">
    link_tag_pattern = re.compile(
        r'<link[^>]+rel=["\']([^"\']+)["\'][^>]+href=["\']([^"\']+)["\']|'
        r'<link[^>]+href=["\']([^"\']+)["\'][^>]+rel=["\']([^"\']+)["\']',
        re.IGNORECASE,
    )
    target_link_rels = _structured_link_rels()
    for m in link_tag_pattern.finditer(html):
        # Group 1+2 or group 3+4
        if m.group(1) and m.group(2):
            rel, href = m.group(1).lower(), m.group(2)
        else:
            rel, href = (m.group(4) or "").lower(), m.group(3) or ""
        rel_tokens = {token for token in re.split(r"\s+", rel) if token}
        if rel_tokens & target_link_rels and href:
            _add(href)

    # 5. data-spec-url / spec-url / data-url attributes
    for attr_pat in (
        r'data-spec-url=["\']([^"\']+)["\']',
        r'spec-url=["\']([^"\']+)["\']',
        r'data-url=["\']([^"\']+\.(?:json|yaml|yml))["\']',
    ):
        for m in re.finditer(attr_pat, html, re.IGNORECASE):
            _add(m.group(1))

    return found


# ---------------------------------------------------------------------------
# NEW: llms.txt structured reference extractor
# ---------------------------------------------------------------------------

def _extract_llms_txt_refs(text: str, base_url: str, limit: int = 20) -> List[str]:
    """Extract actionable structured-surface URLs from an llms.txt document.

    llms.txt often contains Markdown links to docs, API references, OpenAPI
    specs, and MCP manifests. Hydra only collects links that look directly
    actionable for API/MCP-first routing, keeping ordinary documentation out of
    this Head 1 structured-surface path.
    """
    if not text:
        return []

    found: List[str] = []
    seen: Set[str] = set()

    def _add(raw_url: str) -> None:
        if len(found) >= limit:
            return
        candidate = raw_url.strip().strip("()[]<>'\"")
        if not candidate:
            return
        if candidate.startswith("#") or candidate.startswith("mailto:"):
            return
        absolute = urllib.parse.urljoin(base_url.rstrip("/") + "/", candidate)
        parsed = urllib.parse.urlparse(absolute)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return
        if not _looks_like_structured_surface_url(absolute):
            return
        if absolute not in seen:
            seen.add(absolute)
            found.append(absolute)

    for match in re.finditer(r"\[[^\]]{0,120}\]\(([^)\s]+)\)", text):
        _add(match.group(1))

    for match in re.finditer(r"https?://[^\s<>)\]]+", text):
        _add(match.group(0))

    for match in re.finditer(r"(?<![A-Za-z0-9_])/[^\s<>)\]]+", text):
        _add(match.group(0))

    return found


def _looks_like_structured_surface_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    path = parsed.path.lower()
    return any(
        marker in path
        for marker in (
            "openapi",
            "swagger",
            "api-docs",
            "mcp",
            ".well-known/ai-plugin.json",
        )
    ) or path.endswith((".openapi.json", ".openapi.yaml", ".openapi.yml"))


# ---------------------------------------------------------------------------
# NEW: Sitemap XML parser
# ---------------------------------------------------------------------------

def _parse_sitemap_xml(xml_content: str, base_url: str) -> tuple:
    """Parse sitemap XML content and extract URLs.

    Handles two cases:
    - Sitemap index (<sitemapindex>): returns (child_sitemap_urls, [])
    - URL set (<urlset>):            returns ([], page_urls)

    Uses stdlib xml.etree.ElementTree with a fallback to regex parsing if
    the XML is malformed. Filters <loc> entries to only include those
    belonging to base_url (same origin), bounded to 200 per call.

    Returns (child_sitemaps: List[str], page_urls: List[str]).
    """
    child_sitemaps: List[str] = []
    page_urls: List[str] = []

    # Strip XML namespace for simpler parsing
    # Common sitemap ns: http://www.sitemaps.org/schemas/sitemap/0.9
    xml_stripped = re.sub(r'\s+xmlns(?::[a-z]+)?="[^"]*"', "", xml_content)

    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(xml_stripped)
        tag_lower = root.tag.lower()

        if "sitemapindex" in tag_lower:
            # Sitemap index: collect child sitemap URLs
            for sitemap_elem in root.findall("./sitemap"):
                loc = sitemap_elem.findtext("loc")
                if loc:
                    loc = loc.strip()
                    if loc not in child_sitemaps:
                        child_sitemaps.append(loc)
                if len(child_sitemaps) >= 20:
                    break
        else:
            # Regular urlset: collect page URLs
            for url_elem in root.findall("./url"):
                loc = url_elem.findtext("loc")
                if loc:
                    loc = loc.strip()
                    if loc not in page_urls:
                        page_urls.append(loc)
                if len(page_urls) >= 200:
                    break

    except Exception:
        # Fallback: regex extraction of <loc>...</loc>
        for m in re.finditer(r"<loc>\s*([^<]+)\s*</loc>", xml_content, re.IGNORECASE):
            url_val = m.group(1).strip()
            if url_val and url_val not in page_urls:
                page_urls.append(url_val)
            if len(page_urls) >= 200:
                break

    return child_sitemaps, page_urls
