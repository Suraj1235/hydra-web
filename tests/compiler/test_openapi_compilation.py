"""Task 7 (H1): OpenAPI response bodies must surface as ``output_schema``.

Before this change, ``ProtocolScout._generate_openapi_fallback_tools`` parsed
only the *request* side of an operation (path/query/header/cookie params plus
requestBody) and never looked at ``responses`` at all -- every OpenAPI-derived
capability compiled with ``output_schema=None`` even when the spec fully
documented its 2xx JSON response body. The canonical contract already
supports ``CapabilityDescriptor.output_schema`` end-to-end (Wave 0); H1 just
didn't fill it.

These tests pin:
- 2xx JSON response schemas (OpenAPI 3.x ``content.application/json.schema``
  and Swagger 2.x ``schema``) are resolved (including local ``$ref``, both on
  the response object and on the body schema) and attached as the tool
  dict's top-level ``output_schema``.
- ``200`` is preferred over other 2xx codes when both are documented.
- Operations without a documented JSON success body (e.g. 204 No Content)
  emit no ``output_schema`` key at all, rather than a vacuous one.
- The captured schema survives straight into ``ExecutableCapability`` (via
  ``executable_from_legacy_tool``, the actual production path for freshly
  discovered tools -- see ``sdk.py``'s ``_install_session_registry``) as a
  valid Draft 2020-12 JSON Schema, and into the ``compile_capabilities()``
  public capability dict used for dedup/route-planning.
"""

from __future__ import annotations

from jsonschema import Draft202012Validator

from hydra_aci.capabilities import thaw_json
from hydra_aci.heads.head1_scout import ProtocolScout, _extract_response_schema
from hydra_aci.runtime.bindings import executable_from_legacy_tool


OPENAPI_SPEC_WITH_RESPONSES = {
    "openapi": "3.0.0",
    "info": {"title": "Widgets API", "version": "1.0.0"},
    "components": {
        "schemas": {
            "Widget": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "name": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["id", "name"],
            },
        },
        "responses": {
            "NotFound": {
                "description": "Not found",
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"error": {"type": "string"}},
                        }
                    }
                },
            },
        },
    },
    "paths": {
        "/widgets/{widgetId}": {
            "get": {
                "operationId": "getWidget",
                "summary": "Get a widget",
                "parameters": [
                    {
                        "name": "widgetId",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "integer"},
                    },
                ],
                "responses": {
                    "200": {
                        "description": "OK",
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/Widget"}}
                        },
                    },
                    "404": {"$ref": "#/components/responses/NotFound"},
                },
            },
        },
        "/widgets": {
            "post": {
                "operationId": "createWidget",
                "summary": "Create a widget",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {"schema": {"$ref": "#/components/schemas/Widget"}}
                    },
                },
                "responses": {
                    "201": {
                        "description": "Created",
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/Widget"}}
                        },
                    },
                },
            },
        },
        "/widgets/ping": {
            "get": {
                "operationId": "pingWidgets",
                "summary": "Health check with no JSON body",
                "responses": {
                    "204": {"description": "No content"},
                },
            }
        },
        "/widgets/order": {
            "get": {
                "operationId": "widgetOrderPriority",
                "summary": "Operation with 201 documented but no 200",
                "responses": {
                    "201": {
                        "description": "Created (unusual for GET, exercises ordering)",
                        "content": {
                            "application/json": {"schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}}}
                        },
                    },
                },
            }
        },
    },
}


SWAGGER2_SPEC_WITH_RESPONSES = {
    "swagger": "2.0",
    "info": {"title": "Legacy Orders", "version": "1.0"},
    "definitions": {
        "Order": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "item": {"type": "string"},
            },
            "required": ["id"],
        }
    },
    "paths": {
        "/orders/{orderId}": {
            "get": {
                "operationId": "getOrder",
                "parameters": [
                    {"name": "orderId", "in": "path", "required": True, "type": "integer"},
                ],
                "responses": {
                    "200": {"description": "OK", "schema": {"$ref": "#/definitions/Order"}},
                },
            }
        }
    },
}


def _tool_by_operation_id(tools: list, operation_id: str) -> dict:
    return next(tool for tool in tools if tool["name"] == operation_id)


class TestExtractResponseSchema:
    def test_resolves_ref_d_200_response_body(self) -> None:
        operation = OPENAPI_SPEC_WITH_RESPONSES["paths"]["/widgets/{widgetId}"]["get"]

        schema = _extract_response_schema(operation, OPENAPI_SPEC_WITH_RESPONSES)

        assert schema["type"] == "object"
        assert schema["properties"]["id"]["type"] == "integer"
        assert schema["properties"]["name"]["type"] == "string"
        assert schema["properties"]["tags"]["type"] == "array"
        assert schema["properties"]["tags"]["items"]["type"] == "string"
        assert set(schema["required"]) == {"id", "name"}

    def test_prefers_200_over_other_2xx_codes(self) -> None:
        operation = {
            "responses": {
                "201": {"description": "n/a", "content": {"application/json": {"schema": {"type": "string"}}}},
                "200": {"description": "n/a", "content": {"application/json": {"schema": {"type": "integer"}}}},
            }
        }

        schema = _extract_response_schema(operation, {})

        assert schema == {"type": "integer"}

    def test_falls_back_to_first_ascending_2xx_when_200_absent(self) -> None:
        operation = OPENAPI_SPEC_WITH_RESPONSES["paths"]["/widgets/order"]["get"]

        schema = _extract_response_schema(operation, OPENAPI_SPEC_WITH_RESPONSES)

        assert schema == {
            "type": "object",
            "properties": {"ok": {"type": "boolean", "description": ""}},
        }

    def test_no_json_body_yields_none(self) -> None:
        operation = OPENAPI_SPEC_WITH_RESPONSES["paths"]["/widgets/ping"]["get"]

        assert _extract_response_schema(operation, OPENAPI_SPEC_WITH_RESPONSES) is None

    def test_no_responses_at_all_yields_none(self) -> None:
        assert _extract_response_schema({}, {}) is None

    def test_swagger2_schema_field_is_supported(self) -> None:
        operation = SWAGGER2_SPEC_WITH_RESPONSES["paths"]["/orders/{orderId}"]["get"]

        schema = _extract_response_schema(operation, SWAGGER2_SPEC_WITH_RESPONSES)

        assert schema["type"] == "object"
        assert schema["properties"]["id"]["type"] == "integer"
        assert schema["properties"]["item"]["type"] == "string"
        assert schema["required"] == ["id"]


class TestGenerateOpenapiFallbackToolsOutputSchema:
    def test_tool_dict_carries_top_level_output_schema(self) -> None:
        scout = ProtocolScout()
        tools: list = []

        scout._generate_openapi_fallback_tools(OPENAPI_SPEC_WITH_RESPONSES, "https://api.example.com", tools)

        get_widget = _tool_by_operation_id(tools, "getWidget")
        assert "output_schema" in get_widget
        assert get_widget["output_schema"]["properties"]["name"]["type"] == "string"
        Draft202012Validator.check_schema(get_widget["output_schema"])

    def test_operation_without_json_response_has_no_output_schema_key(self) -> None:
        scout = ProtocolScout()
        tools: list = []

        scout._generate_openapi_fallback_tools(OPENAPI_SPEC_WITH_RESPONSES, "https://api.example.com", tools)

        ping = _tool_by_operation_id(tools, "pingWidgets")
        assert "output_schema" not in ping

    def test_post_operation_with_requestbody_still_gets_response_output_schema(self) -> None:
        scout = ProtocolScout()
        tools: list = []

        scout._generate_openapi_fallback_tools(OPENAPI_SPEC_WITH_RESPONSES, "https://api.example.com", tools)

        create_widget = _tool_by_operation_id(tools, "createWidget")
        # Request-side parsing (requestBody -> parameters) must be unaffected.
        assert "name" in create_widget["parameters"]["properties"]
        # And the response side is now also captured.
        assert create_widget["output_schema"]["properties"]["id"]["type"] == "integer"


class TestOpenapiOutputSchemaRoundTrip:
    def test_raw_tool_output_schema_survives_into_the_executable_descriptor(self) -> None:
        # This is the actual production path (sdk.py's `_install_session_registry`):
        # the raw tool dicts H1 emits (`session["_registry_seed_tools"]`) are fed
        # straight into `executable_from_legacy_tool`, matched by name -- the
        # redaction-safe `compile_capabilities()` dict (tested below) is only a
        # public summary used for dedup/route-planning, not re-executed from.
        scout = ProtocolScout()
        tools: list = []
        scout._generate_openapi_fallback_tools(OPENAPI_SPEC_WITH_RESPONSES, "https://api.example.com", tools)
        get_widget_tool = _tool_by_operation_id(tools, "getWidget")

        entry = executable_from_legacy_tool(
            get_widget_tool, namespace="api.example.com", origin="https://api.example.com"
        )

        assert entry.descriptor.output_schema is not None
        materialized = thaw_json(entry.descriptor.output_schema)
        Draft202012Validator.check_schema(materialized)
        assert materialized["properties"]["name"]["type"] == "string"

    def test_output_schema_survives_into_the_compiled_public_capability_dict(self) -> None:
        scout = ProtocolScout()
        tools: list = []
        scout._generate_openapi_fallback_tools(OPENAPI_SPEC_WITH_RESPONSES, "https://api.example.com", tools)

        capabilities = scout.compile_capabilities(
            {"api_type": "openapi", "fallback_tools": tools},
            namespace="api.example.com",
        )

        get_widget = next(cap for cap in capabilities if cap["tool_name"] == "getWidget")
        assert get_widget["output_schema"]["properties"]["name"]["type"] == "string"
        Draft202012Validator.check_schema(get_widget["output_schema"])

    def test_operation_with_no_output_schema_compiles_with_none(self) -> None:
        scout = ProtocolScout()
        tools: list = []
        scout._generate_openapi_fallback_tools(OPENAPI_SPEC_WITH_RESPONSES, "https://api.example.com", tools)

        capabilities = scout.compile_capabilities(
            {"api_type": "openapi", "fallback_tools": tools},
            namespace="api.example.com",
        )

        ping = next(cap for cap in capabilities if cap["tool_name"] == "pingWidgets")
        assert ping["output_schema"] is None
