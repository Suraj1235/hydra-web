"""Task 7 (H1): GraphQL return shapes must surface as ``output_schema``.

Before this change, ``_gql_type_to_json_schema`` only expanded
``INPUT_OBJECT`` kinds into nested object schemas (needed for GraphQL
*argument* types); ``OBJECT``/``INTERFACE``/``UNION`` kinds -- which is what
a query/mutation field's *return* type actually is -- fell through to the
generic ``{"type": "string"}`` fallback, and ``_make_per_field_tool`` never
attached the computed shape to the emitted tool at all (it only used it,
via ``_gql_selection_fields``, to pick which scalar leaf fields a caller
could select).

These tests pin:
- ``_gql_type_to_json_schema`` now expands OBJECT/INTERFACE return types the
  same way it already expanded INPUT_OBJECT argument types (reusing the
  ``fields`` vs ``inputFields`` introspection keys correctly).
- Each per-field ``graphql_<field>`` tool carries the field's return shape as
  a top-level ``output_schema``.
- List and nested-object return types are represented correctly (``array``
  wrapping, nested ``properties``).
- The generic raw ``graphql_query`` fallback tool (arbitrary query string,
  no fixed return shape) does not claim an ``output_schema``.
- The captured schema survives straight into ``ExecutableCapability`` (via
  ``executable_from_legacy_tool``, the actual production path for freshly
  discovered tools -- see ``sdk.py``'s ``_install_session_registry``) as a
  valid Draft 2020-12 JSON Schema, and into the ``compile_capabilities()``
  public capability dict used for dedup/route-planning.
"""

from __future__ import annotations

from jsonschema import Draft202012Validator

from hydra_aci.capabilities import thaw_json
from hydra_aci.heads.head1_scout import ProtocolScout, _gql_build_tools, _gql_type_to_json_schema
from hydra_aci.runtime.bindings import executable_from_legacy_tool


GQL_INTROSPECTION_WITH_OBJECT_RETURNS = {
    "data": {
        "__schema": {
            "queryType": {"name": "Query"},
            "mutationType": None,
            "types": [
                {
                    "name": "Query",
                    "kind": "OBJECT",
                    "fields": [
                        {
                            "name": "getUser",
                            "description": "Fetch a user by ID",
                            "type": {"name": "User", "kind": "OBJECT", "ofType": None},
                            "args": [
                                {
                                    "name": "id",
                                    "description": "User ID",
                                    "type": {"name": "ID", "kind": "NON_NULL", "ofType": {"name": "ID", "kind": "SCALAR"}},
                                }
                            ],
                        },
                        {
                            "name": "listUsers",
                            "description": "List all users",
                            "type": {
                                "name": None,
                                "kind": "LIST",
                                "ofType": {"name": "User", "kind": "OBJECT", "ofType": None},
                            },
                            "args": [],
                        },
                        {
                            "name": "ping",
                            "description": "Health check",
                            "type": {"name": "String", "kind": "SCALAR", "ofType": None},
                            "args": [],
                        },
                    ],
                },
                {
                    "name": "User",
                    "kind": "OBJECT",
                    "description": "A user object",
                    "fields": [
                        {
                            "name": "id",
                            "description": "User ID",
                            "type": {"name": "ID", "kind": "NON_NULL", "ofType": {"name": "ID", "kind": "SCALAR"}},
                            "args": [],
                        },
                        {
                            "name": "name",
                            "description": "User name",
                            "type": {"name": "String", "kind": "SCALAR", "ofType": None},
                            "args": [],
                        },
                        {
                            "name": "friend",
                            "description": "A friend of this user (self-referential)",
                            "type": {"name": "User", "kind": "OBJECT", "ofType": None},
                            "args": [],
                        },
                    ],
                },
            ],
        }
    }
}


def _tool_by_name(tools: list, name: str) -> dict:
    return next(tool for tool in tools if tool["name"] == name)


class TestGqlTypeToJsonSchemaReturnShapes:
    def test_object_kind_expands_into_nested_properties(self) -> None:
        gql_schema = GQL_INTROSPECTION_WITH_OBJECT_RETURNS["data"]["__schema"]
        type_map = {t["name"]: t for t in gql_schema["types"]}
        user_type_ref = {"name": "User", "kind": "OBJECT", "ofType": None}

        schema = _gql_type_to_json_schema(user_type_ref, type_map)

        assert schema["type"] == "object"
        assert schema["properties"]["id"]["type"] == "string"
        assert schema["properties"]["name"]["type"] == "string"
        Draft202012Validator.check_schema(schema)

    def test_self_referential_object_terminates_via_seen_guard(self) -> None:
        gql_schema = GQL_INTROSPECTION_WITH_OBJECT_RETURNS["data"]["__schema"]
        type_map = {t["name"]: t for t in gql_schema["types"]}
        user_type_ref = {"name": "User", "kind": "OBJECT", "ofType": None}

        # Must not raise (no infinite recursion) despite User.friend -> User.
        schema = _gql_type_to_json_schema(user_type_ref, type_map)

        friend_schema = schema["properties"]["friend"]
        assert friend_schema["type"] == "object"
        Draft202012Validator.check_schema(schema)

    def test_list_of_objects_wraps_object_schema_in_array(self) -> None:
        gql_schema = GQL_INTROSPECTION_WITH_OBJECT_RETURNS["data"]["__schema"]
        type_map = {t["name"]: t for t in gql_schema["types"]}
        list_type_ref = {
            "name": None,
            "kind": "LIST",
            "ofType": {"name": "User", "kind": "OBJECT", "ofType": None},
        }

        schema = _gql_type_to_json_schema(list_type_ref, type_map)

        assert schema["type"] == "array"
        assert schema["items"]["type"] == "object"
        assert schema["items"]["properties"]["name"]["type"] == "string"

    def test_argument_input_object_expansion_is_unaffected(self) -> None:
        # Existing INPUT_OBJECT behavior (used for GraphQL arguments) must be
        # untouched by extending the same function for OBJECT/INTERFACE/UNION.
        type_map = {
            "UserFilter": {
                "name": "UserFilter",
                "kind": "INPUT_OBJECT",
                "inputFields": [
                    {"name": "active", "type": {"name": "Boolean", "kind": "SCALAR"}},
                ],
            }
        }
        input_ref = {"name": "UserFilter", "kind": "INPUT_OBJECT", "ofType": None}

        schema = _gql_type_to_json_schema(input_ref, type_map)

        assert schema == {
            "type": "object",
            "properties": {"active": {"type": "boolean"}},
            "required": [],
        }


class TestGqlBuildToolsOutputSchema:
    def test_per_field_tool_carries_output_schema_for_object_return(self) -> None:
        tools = _gql_build_tools(GQL_INTROSPECTION_WITH_OBJECT_RETURNS, "https://api.example.com/graphql")

        get_user = _tool_by_name(tools, "graphql_getUser")
        assert "output_schema" in get_user
        assert get_user["output_schema"]["type"] == "object"
        assert get_user["output_schema"]["properties"]["name"]["type"] == "string"
        Draft202012Validator.check_schema(get_user["output_schema"])

    def test_per_field_tool_carries_output_schema_for_list_return(self) -> None:
        tools = _gql_build_tools(GQL_INTROSPECTION_WITH_OBJECT_RETURNS, "https://api.example.com/graphql")

        list_users = _tool_by_name(tools, "graphql_listUsers")
        assert list_users["output_schema"]["type"] == "array"
        assert list_users["output_schema"]["items"]["type"] == "object"

    def test_per_field_tool_carries_output_schema_for_scalar_return(self) -> None:
        tools = _gql_build_tools(GQL_INTROSPECTION_WITH_OBJECT_RETURNS, "https://api.example.com/graphql")

        ping = _tool_by_name(tools, "graphql_ping")
        assert ping["output_schema"] == {"type": "string"}

    def test_generic_raw_query_tool_has_no_output_schema(self) -> None:
        tools = _gql_build_tools(GQL_INTROSPECTION_WITH_OBJECT_RETURNS, "https://api.example.com/graphql")

        generic = _tool_by_name(tools, "graphql_query")
        assert "output_schema" not in generic


class TestGraphqlOutputSchemaRoundTrip:
    def test_raw_tool_output_schema_survives_into_the_executable_descriptor(self) -> None:
        # This is the actual production path (sdk.py's `_install_session_registry`):
        # the raw tool dicts H1 emits (`session["_registry_seed_tools"]`) are fed
        # straight into `executable_from_legacy_tool`, matched by name -- the
        # redaction-safe `compile_capabilities()` dict (tested below) is only a
        # public summary used for dedup/route-planning, not re-executed from.
        scout = ProtocolScout()
        tools: list = []
        scout._generate_graphql_fallback_tools(
            GQL_INTROSPECTION_WITH_OBJECT_RETURNS, "https://api.example.com/graphql", tools
        )
        get_user_tool = _tool_by_name(tools, "graphql_getUser")

        entry = executable_from_legacy_tool(
            get_user_tool, namespace="api.example.com", origin="https://api.example.com"
        )

        assert entry.descriptor.output_schema is not None
        materialized = thaw_json(entry.descriptor.output_schema)
        Draft202012Validator.check_schema(materialized)
        assert materialized["properties"]["name"]["type"] == "string"

    def test_output_schema_survives_into_the_compiled_public_capability_dict(self) -> None:
        scout = ProtocolScout()
        tools: list = []
        scout._generate_graphql_fallback_tools(
            GQL_INTROSPECTION_WITH_OBJECT_RETURNS, "https://api.example.com/graphql", tools
        )

        capabilities = scout.compile_capabilities(
            {"api_type": "graphql", "fallback_tools": tools},
            namespace="api.example.com",
        )

        get_user = next(cap for cap in capabilities if cap["tool_name"] == "graphql_getUser")
        assert get_user["output_schema"]["properties"]["name"]["type"] == "string"
        Draft202012Validator.check_schema(get_user["output_schema"])
