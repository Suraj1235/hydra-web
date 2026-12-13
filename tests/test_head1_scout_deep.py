"""Deep unit tests for Head 1 (Protocol Scout) helpers.

All tests are pure-Python, no network access required.
They exercise the OpenAPI/Swagger parsing helpers and GraphQL tool generation
using inline spec fixtures.
"""
from hydra_aci.heads.head1_scout import (
    ProtocolScout,
    _resolve_ref,
    _param_type,
    _parse_json_schema_properties,
    _extract_body_schema,
    _gql_build_tools,
    _mcp_build_tools,
    _extract_app_data_sources,
    _build_app_data_tools,
    _extract_swagger_ui_spec_url,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

OPENAPI3_SPEC = {
    "openapi": "3.0.0",
    "info": {"title": "Test API", "version": "1.0.0"},
    "components": {
        "schemas": {
            "Pet": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "name": {"type": "string"},
                    "alive": {"type": "boolean"},
                },
                "required": ["id", "name"],
            },
            "PetRef": {"$ref": "#/components/schemas/Pet"},
        }
    },
    "paths": {
        "/pets": {
            "get": {
                "operationId": "listPets",
                "summary": "List all pets",
                "parameters": [
                    {
                        "name": "limit",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "integer"},
                        "description": "Max results",
                    },
                    {
                        "name": "active",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "boolean"},
                        "description": "Filter by active",
                    },
                ],
            },
            "post": {
                "operationId": "createPet",
                "summary": "Create a pet",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/Pet"}
                        }
                    },
                },
            },
        },
        "/pets/{petId}": {
            "get": {
                "operationId": "getPet",
                "summary": "Get a pet by ID",
                "parameters": [
                    {
                        "name": "petId",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "integer"},
                        "description": "Pet ID",
                    }
                ],
            }
        },
    },
}

SWAGGER2_SPEC = {
    "swagger": "2.0",
    "info": {"title": "Swagger Test", "version": "1.0"},
    "definitions": {
        "Order": {
            "type": "object",
            "properties": {
                "quantity": {"type": "integer"},
                "item": {"type": "string"},
                "price": {"type": "number"},
            },
            "required": ["quantity", "item"],
        }
    },
    "paths": {
        "/orders": {
            "post": {
                "operationId": "createOrder",
                "summary": "Place an order",
                "parameters": [
                    {
                        "name": "body",
                        "in": "body",
                        "required": True,
                        "schema": {"$ref": "#/definitions/Order"},
                    }
                ],
            }
        },
        "/items": {
            "get": {
                "operationId": "listItems",
                "summary": "List items",
                "parameters": [
                    {
                        "name": "page",
                        "in": "query",
                        "type": "integer",
                        "description": "Page number",
                    },
                    {
                        "name": "filter",
                        "in": "query",
                        "type": "string",
                        "description": "Filter string",
                    },
                ],
            }
        },
    },
}

GQL_INTROSPECTION_RESPONSE = {
    "data": {
        "__schema": {
            "queryType": {"name": "Query"},
            "mutationType": {"name": "Mutation"},
            "types": [
                {
                    "name": "Query",
                    "kind": "OBJECT",
                    "description": "Root query",
                    "fields": [
                        {
                            "name": "getUser",
                            "description": "Fetch a user by ID",
                            "type": {"name": "User", "kind": "OBJECT", "ofType": None},
                            "args": [
                                {
                                    "name": "id",
                                    "description": "User ID",
                                    "type": {"name": "ID", "kind": "SCALAR", "ofType": None},
                                }
                            ],
                        },
                        {
                            "name": "listProducts",
                            "description": "List products",
                            "args": [],
                        },
                    ],
                },
                {
                    "name": "Mutation",
                    "kind": "OBJECT",
                    "description": "Root mutation",
                    "fields": [
                        {
                            "name": "createUser",
                            "description": "Create a new user",
                            "type": {"name": "User", "kind": "OBJECT", "ofType": None},
                            "args": [
                                {
                                    "name": "name",
                                    "description": "User name",
                                    "type": {"name": "String", "kind": "SCALAR", "ofType": None},
                                }
                            ],
                        }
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
                            "type": {"name": "ID", "kind": "SCALAR", "ofType": None},
                            "args": [],
                        },
                        {
                            "name": "name",
                            "description": "User name",
                            "type": {"name": "String", "kind": "SCALAR", "ofType": None},
                            "args": [],
                        },
                        {
                            "name": "email",
                            "description": "User email",
                            "type": {"name": "String", "kind": "SCALAR", "ofType": None},
                            "args": [],
                        },
                    ],
                },
                {
                    "name": "__Type",
                    "kind": "OBJECT",
                    "description": "Introspection type",
                    "fields": [],
                },
            ],
        }
    }
}


# ---------------------------------------------------------------------------
# Embedded app data extraction tests
# ---------------------------------------------------------------------------

class TestAppDataExtraction:
    def test_extracts_next_data_payload(self):
        html = """
        <html><body>
        <script id="__NEXT_DATA__" type="application/json">
        {"props":{"pageProps":{"product":{"name":"Hydra Stand","price":42}}},"buildId":"b123","page":"/products/hydra-stand"}
        </script>
        </body></html>
        """

        sources = _extract_app_data_sources(html, "https://shop.example.com")

        assert len(sources) == 1
        source = sources[0]
        assert source["type"] == "next_data"
        assert source["name"] == "__NEXT_DATA__"
        assert source["url"] == "https://shop.example.com/"
        assert source["data"]["props"]["pageProps"]["product"]["name"] == "Hydra Stand"

    def test_extracts_json_ld_payloads(self):
        html = """
        <script type="application/ld+json">
        {"@context":"https://schema.org","@type":"Product","name":"Widget","offers":{"price":"9.99"}}
        </script>
        """

        sources = _extract_app_data_sources(html, "https://shop.example.com/item")

        assert len(sources) == 1
        assert sources[0]["type"] == "json_ld"
        assert sources[0]["data"]["@type"] == "Product"
        assert sources[0]["data"]["offers"]["price"] == "9.99"

    def test_extracts_remix_context_assignment(self):
        html = """
        <script>
        window.__remixContext = {
          "state": {
            "loaderData": {
              "routes/product": {
                "product": {"name": "Hydra Shell", "price": 59},
                "access_token": "secret-token"
              }
            }
          }
        };
        </script>
        """

        sources = _extract_app_data_sources(html, "https://shop.example.com/products/shell")

        remix = next(source for source in sources if source["type"] == "remix_context")
        assert remix["name"] == "window.__remixContext"
        assert remix["url"] == "https://shop.example.com/products/shell"
        assert remix["data"]["state"]["loaderData"]["routes/product"]["product"]["name"] == "Hydra Shell"
        assert remix["data"]["state"]["loaderData"]["routes/product"]["access_token"] == "[REDACTED]"

    def test_extracts_client_cache_assignments(self):
        html = """
        <script>
        window.__APOLLO_STATE__ = {"ROOT_QUERY":{"product":{"name":"Hydra Lens"}}};
        </script>
        <script>
        window.__RELAY_STORE__ = {"client:root":{"viewer":{"name":"Ada"}}};
        </script>
        <script>
        window.__TRPC_STATE__ = {"queries":[{"key":"products","state":{"data":[{"name":"Hydra Pack"}]}}]};
        </script>
        """

        sources = _extract_app_data_sources(html, "https://app.example.com")
        by_type = {source["type"]: source for source in sources}

        assert by_type["apollo_state"]["data"]["ROOT_QUERY"]["product"]["name"] == "Hydra Lens"
        assert by_type["relay_store"]["data"]["client:root"]["viewer"]["name"] == "Ada"
        assert by_type["trpc_state"]["data"]["queries"][0]["key"] == "products"

    def test_extracts_sveltekit_fetched_json_script(self):
        html = """
        <script type="application/json" data-sveltekit-fetched data-url="/api/products/42">
        {"status":200,"body":{"product":{"name":"Hydra Prism","price":88}}}
        </script>
        """

        sources = _extract_app_data_sources(html, "https://kit.example.com/products/42")

        source = next(source for source in sources if source["type"] == "sveltekit_fetched")
        assert source["name"] == "data-sveltekit-fetched:/api/products/42"
        assert source["url"] == "https://kit.example.com/products/42"
        assert source["data"]["body"]["product"]["name"] == "Hydra Prism"

    def test_extracts_astro_island_props(self):
        html = """
        <astro-island
          uid="a1"
          component-url="/src/components/ProductCard.astro"
          component-export="default"
          props="{&quot;product&quot;:{&quot;name&quot;:&quot;Hydra Orbit&quot;,&quot;api_key&quot;:&quot;secret&quot;}}">
        </astro-island>
        """

        sources = _extract_app_data_sources(html, "https://astro.example.com/products/orbit")

        source = next(source for source in sources if source["type"] == "astro_island")
        assert source["name"] == "astro-island:/src/components/ProductCard.astro"
        assert source["data"]["component_url"] == "/src/components/ProductCard.astro"
        assert source["data"]["props"]["product"]["name"] == "Hydra Orbit"
        assert source["data"]["props"]["product"]["api_key"] == "[REDACTED]"

    def test_extracts_next_flight_chunks(self):
        html = """
        <script>self.__next_f.push([1,"product:{\\"name\\":\\"Hydra Flight\\"}"])</script>
        <script>self.__next_f.push([2,"price:77"])</script>
        """

        sources = _extract_app_data_sources(html, "https://next.example.com/products/flight")

        source = next(source for source in sources if source["type"] == "next_flight")
        assert source["name"] == "self.__next_f"
        assert len(source["data"]["chunks"]) == 2
        assert "Hydra Flight" in source["data"]["chunks"][0][1]

    def test_extracts_route_and_build_manifests(self):
        html = """
        <script>
        self.__BUILD_MANIFEST = {"/products/[id]":["static/chunks/product.js"],"sortedPages":["/","/products/[id]"]};
        self.__BUILD_MANIFEST_CB && self.__BUILD_MANIFEST_CB();
        </script>
        <script>
        window.__ROUTE_MANIFEST__ = {"routes":[{"path":"/docs","title":"Hydra Docs"}]};
        </script>
        """

        sources = _extract_app_data_sources(html, "https://docs.example.com")
        by_type = {source["type"]: source for source in sources}

        assert by_type["next_build_manifest"]["data"]["sortedPages"] == ["/", "/products/[id]"]
        assert by_type["route_manifest"]["data"]["routes"][0]["title"] == "Hydra Docs"

    def test_builds_static_data_tools_with_redacted_payload(self):
        sources = [{
            "type": "next_data",
            "name": "__NEXT_DATA__",
            "url": "https://shop.example.com/",
            "data": {
                "props": {"pageProps": {"product": {"name": "Hydra Stand"}}},
                "api_key": "sk-secret",
            },
        }]

        tools = _build_app_data_tools(sources)

        assert len(tools) == 1
        tool = tools[0]
        assert tool["name"] == "app_data_next_data"
        assert tool["meta"]["action"] == "static_data_query"
        assert tool["parameters"]["properties"]["path"]["type"] == "string"
        assert tool["meta"]["app_data"]["api_key"] == "[REDACTED]"
        assert "Hydra Stand" in tool["description"]


# ---------------------------------------------------------------------------
# _resolve_ref tests
# ---------------------------------------------------------------------------

class TestResolveRef:
    def test_resolves_openapi3_component(self):
        result = _resolve_ref("#/components/schemas/Pet", OPENAPI3_SPEC)
        assert result["type"] == "object"
        assert "id" in result["properties"]

    def test_resolves_swagger2_definition(self):
        result = _resolve_ref("#/definitions/Order", SWAGGER2_SPEC)
        assert result["type"] == "object"
        assert "quantity" in result["properties"]

    def test_returns_empty_for_missing_ref(self):
        result = _resolve_ref("#/components/schemas/NonExistent", OPENAPI3_SPEC)
        assert result == {}

    def test_returns_empty_for_external_ref(self):
        result = _resolve_ref("https://example.com/schema.json", OPENAPI3_SPEC)
        assert result == {}

    def test_chained_ref(self):
        # PetRef -> Pet
        result = _resolve_ref("#/components/schemas/PetRef", OPENAPI3_SPEC)
        # Should resolve through the chain to Pet
        assert "id" in result.get("properties", {})

    def test_loop_guard(self):
        # Deep path that doesn't exist; should return {} without exception
        deep_spec = {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": {"i": {"j": {"k": "leaf"}}}}}}}}}}}
        result = _resolve_ref("#/a/b/c/d/e/f/g/h/i/j/k", deep_spec)
        # More than 10 parts - should return empty
        assert result == {}


# ---------------------------------------------------------------------------
# MCP manifest tool generation tests
# ---------------------------------------------------------------------------

class TestMCPBuildTools:
    def test_builds_http_tools_from_manifest_tool_entries(self):
        manifest = {
            "name": "Example MCP",
            "tools": [
                {
                    "name": "search_docs",
                    "description": "Search documentation",
                    "method": "POST",
                    "path": "/mcp/tools/search",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "Search query"},
                            "limit": {"type": "integer"},
                        },
                        "required": ["query"],
                    },
                }
            ],
        }

        tools = _mcp_build_tools(manifest, "https://example.com")

        assert len(tools) == 1
        tool = tools[0]
        assert tool["name"] == "mcp_search_docs"
        assert tool["description"] == "Search documentation"
        assert tool["parameters"]["properties"]["query"]["type"] == "string"
        assert tool["parameters"]["required"] == ["query"]
        assert tool["meta"]["action"] == "api_call"
        assert tool["meta"]["method"] == "POST"
        assert tool["meta"]["url"] == "https://example.com/mcp/tools/search"
        assert tool["meta"]["mcp_tool"] == "search_docs"

    def test_manifest_level_endpoint_used_when_tool_has_no_path(self):
        manifest = {
            "endpoint": "/mcp/call",
            "tools": [
                {
                    "name": "summarize",
                    "parameters": {
                        "type": "object",
                        "properties": {"url": {"type": "string"}},
                        "required": ["url"],
                    },
                }
            ],
        }

        tools = _mcp_build_tools(manifest, "https://example.com")

        assert len(tools) == 1
        assert tools[0]["meta"]["url"] == "https://example.com/mcp/call"
        assert tools[0]["meta"]["method"] == "POST"

    def test_endpoint_entries_are_supported(self):
        manifest = {
            "baseUrl": "https://api.example.com",
            "endpoints": [
                {
                    "name": "list_users",
                    "method": "GET",
                    "path": "/users",
                    "input_schema": {
                        "type": "object",
                        "properties": {"active": {"type": "boolean"}},
                    },
                }
            ],
        }

        tools = _mcp_build_tools(manifest, "https://example.com")

        assert len(tools) == 1
        assert tools[0]["name"] == "mcp_list_users"
        assert tools[0]["meta"]["method"] == "GET"
        assert tools[0]["meta"]["url"] == "https://api.example.com/users"

    def test_skips_entries_without_callable_endpoint(self):
        manifest = {"tools": [{"name": "local_stdio_only"}]}

        tools = _mcp_build_tools(manifest, "https://example.com")

        assert tools == []

    def test_streamable_http_transport_builds_mcp_call_tools(self):
        manifest = {
            "transport": {"type": "streamable-http", "url": "/mcp"},
            "tools": [
                {
                    "name": "search_docs",
                    "description": "Search remote MCP docs",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                }
            ],
        }

        tools = _mcp_build_tools(manifest, "https://example.com")

        assert len(tools) == 1
        tool = tools[0]
        assert tool["name"] == "mcp_search_docs"
        assert tool["meta"]["action"] == "mcp_call"
        assert tool["meta"]["method"] == "POST"
        assert tool["meta"]["url"] == "https://example.com/mcp"
        assert tool["meta"]["mcp_transport"] == "streamable-http"
        assert tool["meta"]["mcp_tool"] == "search_docs"

    def test_sse_transport_builds_mcp_call_tools(self):
        manifest = {
            "transport": {"type": "sse", "url": "/events"},
            "tools": [
                {
                    "name": "search_docs",
                    "description": "Search remote MCP docs over SSE",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                }
            ],
        }

        tools = _mcp_build_tools(manifest, "https://example.com")

        assert len(tools) == 1
        tool = tools[0]
        assert tool["name"] == "mcp_search_docs"
        assert tool["meta"]["action"] == "mcp_call"
        assert tool["meta"]["method"] == "POST"
        assert tool["meta"]["url"] == "https://example.com/events"
        assert tool["meta"]["mcp_transport"] == "sse"
        assert tool["meta"]["mcp_tool"] == "search_docs"

# ---------------------------------------------------------------------------
# _param_type tests
# ---------------------------------------------------------------------------

class TestParamType:
    def test_openapi3_integer_schema(self):
        param = {"name": "limit", "in": "query", "schema": {"type": "integer"}}
        assert _param_type(param, {}) == "integer"

    def test_openapi3_boolean_schema(self):
        param = {"name": "active", "in": "query", "schema": {"type": "boolean"}}
        assert _param_type(param, {}) == "boolean"

    def test_swagger2_number_type(self):
        param = {"name": "price", "in": "query", "type": "number"}
        assert _param_type(param, {}) == "number"

    def test_swagger2_string_type(self):
        param = {"name": "name", "in": "query", "type": "string"}
        assert _param_type(param, {}) == "string"

    def test_default_to_string_when_missing(self):
        param = {"name": "x", "in": "query"}
        assert _param_type(param, {}) == "string"

    def test_openapi3_ref_resolution(self):
        spec = {
            "components": {
                "schemas": {
                    "IntType": {"type": "integer"}
                }
            }
        }
        param = {"name": "count", "in": "query", "schema": {"$ref": "#/components/schemas/IntType"}}
        assert _param_type(param, spec) == "integer"

    def test_unknown_type_falls_back_to_string(self):
        param = {"name": "blob", "in": "query", "schema": {"type": "binary"}}
        assert _param_type(param, {}) == "string"


# ---------------------------------------------------------------------------
# _parse_json_schema_properties tests
# ---------------------------------------------------------------------------

class TestParseJsonSchemaProperties:
    def test_simple_properties(self):
        schema = {
            "type": "object",
            "properties": {
                "count": {"type": "integer", "description": "Item count"},
                "label": {"type": "string", "description": "Label text"},
            }
        }
        result = _parse_json_schema_properties(schema, {})
        assert result["count"]["type"] == "integer"
        assert result["label"]["type"] == "string"
        assert result["count"]["description"] == "Item count"

    def test_ref_resolution_in_properties(self):
        spec = {
            "components": {
                "schemas": {
                    "Flag": {"type": "boolean", "description": "A flag"}
                }
            }
        }
        schema = {
            "type": "object",
            "properties": {
                "enabled": {"$ref": "#/components/schemas/Flag"}
            }
        }
        result = _parse_json_schema_properties(schema, spec)
        assert result["enabled"]["type"] == "boolean"

    def test_enum_propagated(self):
        schema = {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["active", "inactive"],
                    "description": "Status",
                }
            }
        }
        result = _parse_json_schema_properties(schema, {})
        assert result["status"]["enum"] == ["active", "inactive"]

    def test_nested_object_schema_preserved(self):
        schema = {
            "type": "object",
            "properties": {
                "customer": {
                    "type": "object",
                    "description": "Customer payload",
                    "properties": {
                        "email": {"type": "string", "description": "Email address"},
                        "age": {"type": "integer", "description": "Customer age"},
                    },
                    "required": ["email"],
                }
            },
            "required": ["customer"],
        }

        result = _parse_json_schema_properties(schema, {})

        assert result["customer"] == {
            "type": "object",
            "description": "Customer payload",
            "properties": {
                "email": {"type": "string", "description": "Email address"},
                "age": {"type": "integer", "description": "Customer age"},
            },
            "required": ["email"],
        }

    def test_array_item_schema_preserved(self):
        schema = {
            "type": "object",
            "properties": {
                "line_items": {
                    "type": "array",
                    "description": "Order line items",
                    "items": {
                        "type": "object",
                        "properties": {
                            "sku": {"type": "string"},
                            "quantity": {"type": "integer", "default": 1},
                        },
                        "required": ["sku"],
                    },
                }
            },
        }

        result = _parse_json_schema_properties(schema, {})

        assert result["line_items"] == {
            "type": "array",
            "description": "Order line items",
            "items": {
                "type": "object",
                "properties": {
                    "sku": {"type": "string", "description": ""},
                    "quantity": {"type": "integer", "description": "", "default": 1},
                },
                "required": ["sku"],
            },
        }

    def test_property_composition_schema_preserved(self):
        schema = {
            "type": "object",
            "properties": {
                "customer": {
                    "allOf": [
                        {
                            "type": "object",
                            "properties": {"email": {"type": "string"}},
                            "required": ["email"],
                        },
                        {
                            "type": "object",
                            "properties": {
                                "tier": {
                                    "type": "string",
                                    "enum": ["free", "pro"],
                                }
                            },
                            "required": ["tier"],
                        },
                    ]
                },
                "lookup": {
                    "oneOf": [
                        {
                            "type": "object",
                            "properties": {"email": {"type": "string"}},
                            "required": ["email"],
                        },
                        {
                            "type": "object",
                            "properties": {"order_id": {"type": "integer"}},
                            "required": ["order_id"],
                        },
                    ]
                },
            },
        }

        result = _parse_json_schema_properties(schema, {})

        assert result["customer"]["allOf"][0]["properties"]["email"] == {
            "type": "string",
            "description": "",
        }
        assert result["customer"]["allOf"][1]["properties"]["tier"]["enum"] == ["free", "pro"]
        assert result["lookup"]["oneOf"][0]["required"] == ["email"]
        assert result["lookup"]["oneOf"][1]["properties"]["order_id"]["type"] == "integer"

    def test_depth_limit(self):
        # More than 3 levels deep shouldn't crash
        schema = {
            "type": "object",
            "properties": {
                "nested": {
                    "type": "object",
                    "properties": {
                        "deep": {
                            "type": "object",
                            "properties": {
                                "deeper": {
                                    "type": "object",
                                    "properties": {
                                        "x": {"type": "string"}
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
        result = _parse_json_schema_properties(schema, {})
        # Top-level only: 'nested' key should be present (but as object type)
        assert "nested" in result
        assert result["nested"]["type"] == "object"


# ---------------------------------------------------------------------------
# _extract_body_schema tests
# ---------------------------------------------------------------------------

class TestExtractBodySchema:
    def test_openapi3_request_body(self):
        operation = OPENAPI3_SPEC["paths"]["/pets"]["post"]
        props, required = _extract_body_schema(operation, OPENAPI3_SPEC)
        assert "id" in props
        assert "name" in props
        assert "alive" in props
        assert props["id"]["type"] == "integer"
        assert props["alive"]["type"] == "boolean"
        assert "id" in required
        assert "name" in required

    def test_swagger2_body_param(self):
        operation = SWAGGER2_SPEC["paths"]["/orders"]["post"]
        props, required = _extract_body_schema(operation, SWAGGER2_SPEC)
        assert "quantity" in props
        assert "item" in props
        assert "price" in props
        assert props["quantity"]["type"] == "integer"
        assert props["price"]["type"] == "number"
        assert "quantity" in required
        assert "item" in required

    def test_no_body_returns_empty(self):
        operation = OPENAPI3_SPEC["paths"]["/pets"]["get"]
        props, required = _extract_body_schema(operation, OPENAPI3_SPEC)
        assert props == {}
        assert required == []

    def test_openapi3_allof_request_body_root_is_merged(self):
        operation = {
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {
                            "allOf": [
                                {
                                    "type": "object",
                                    "properties": {"email": {"type": "string"}},
                                    "required": ["email"],
                                },
                                {
                                    "type": "object",
                                    "properties": {
                                        "tier": {
                                            "type": "string",
                                            "enum": ["free", "pro"],
                                        }
                                    },
                                    "required": ["tier"],
                                },
                            ]
                        }
                    }
                }
            }
        }

        props, required = _extract_body_schema(operation, {})

        assert props["email"]["type"] == "string"
        assert props["tier"]["enum"] == ["free", "pro"]
        assert required == ["email", "tier"]

    def test_openapi3_oneof_request_body_root_becomes_synthetic_body_param(self):
        operation = {
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {
                            "oneOf": [
                                {
                                    "type": "object",
                                    "properties": {"email": {"type": "string"}},
                                    "required": ["email"],
                                },
                                {
                                    "type": "object",
                                    "properties": {"order_id": {"type": "integer"}},
                                    "required": ["order_id"],
                                },
                            ]
                        }
                    }
                }
            }
        }

        props, required = _extract_body_schema(operation, {})

        assert required == ["body"]
        assert props["body"]["oneOf"][0]["properties"]["email"] == {
            "type": "string",
            "description": "",
        }
        assert props["body"]["oneOf"][1]["properties"]["order_id"]["type"] == "integer"


# ---------------------------------------------------------------------------
# _generate_openapi_fallback_tools tests (via ProtocolScout)
# ---------------------------------------------------------------------------

class TestGenerateOpenAPIFallbackTools:
    def setup_method(self):
        self.scout = ProtocolScout()

    def test_openapi3_tools_generated(self):
        tools = []
        self.scout._generate_openapi_fallback_tools(OPENAPI3_SPEC, "https://api.example.com", tools)
        names = [t["name"] for t in tools]
        assert "listPets" in names
        assert "createPet" in names
        assert "getPet" in names

    def test_openapi3_parameter_types(self):
        tools = []
        self.scout._generate_openapi_fallback_tools(OPENAPI3_SPEC, "https://api.example.com", tools)
        list_pets = next(t for t in tools if t["name"] == "listPets")
        props = list_pets["parameters"]["properties"]
        assert props["limit"]["type"] == "integer"
        assert props["active"]["type"] == "boolean"

    def test_openapi_parameter_preserves_default_and_example_metadata(self):
        spec = {
            "openapi": "3.0.0",
            "paths": {
                "/items": {
                    "get": {
                        "operationId": "listItems",
                        "parameters": [
                            {
                                "name": "limit",
                                "in": "query",
                                "required": True,
                                "description": "Page size",
                                "schema": {
                                    "type": "integer",
                                    "default": 25,
                                    "example": 10,
                                },
                            },
                            {
                                "name": "status",
                                "in": "query",
                                "schema": {"type": "string"},
                                "example": "active",
                            },
                        ],
                    }
                }
            },
        }

        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://api.example.com", tools)
        list_items = next(t for t in tools if t["name"] == "listItems")
        props = list_items["parameters"]["properties"]

        assert props["limit"]["default"] == 25
        assert props["limit"]["example"] == 10
        assert props["status"]["example"] == "active"

    def test_openapi_api_key_security_header_becomes_required_header_param(self):
        spec = {
            "openapi": "3.0.0",
            "components": {
                "securitySchemes": {
                    "ApiKeyAuth": {
                        "type": "apiKey",
                        "in": "header",
                        "name": "X-API-Key",
                    }
                }
            },
            "security": [{"ApiKeyAuth": []}],
            "paths": {
                "/private/docs": {
                    "get": {
                        "operationId": "listPrivateDocs",
                        "summary": "List private docs",
                    }
                }
            },
        }

        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://api.example.com", tools)
        tool = next(t for t in tools if t["name"] == "listPrivateDocs")

        assert tool["parameters"]["properties"]["X-API-Key"]["type"] == "string"
        assert tool["parameters"]["properties"]["X-API-Key"]["x-hydra-sensitive"] is True
        assert tool["parameters"]["required"] == ["X-API-Key"]
        assert tool["meta"]["header_params"] == ["X-API-Key"]
        assert tool["meta"]["sensitive_params"] == ["X-API-Key"]

    def test_openapi_api_key_security_query_becomes_required_query_param(self):
        spec = {
            "openapi": "3.0.0",
            "components": {
                "securitySchemes": {
                    "QueryKey": {
                        "type": "apiKey",
                        "in": "query",
                        "name": "api_key",
                    }
                }
            },
            "paths": {
                "/search": {
                    "get": {
                        "operationId": "searchPrivateDocs",
                        "security": [{"QueryKey": []}],
                    }
                }
            },
        }

        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://api.example.com", tools)
        tool = next(t for t in tools if t["name"] == "searchPrivateDocs")

        assert tool["parameters"]["required"] == ["api_key"]
        assert tool["meta"]["query_params"] == ["api_key"]
        assert tool["meta"]["sensitive_params"] == ["api_key"]

    def test_openapi_api_key_security_cookie_becomes_required_cookie_param(self):
        spec = {
            "openapi": "3.0.0",
            "components": {
                "securitySchemes": {
                    "CookieKey": {
                        "type": "apiKey",
                        "in": "cookie",
                        "name": "session",
                    }
                }
            },
            "security": [{"CookieKey": []}],
            "paths": {
                "/me": {
                    "get": {
                        "operationId": "getCurrentUser",
                    }
                }
            },
        }

        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://api.example.com", tools)
        tool = next(t for t in tools if t["name"] == "getCurrentUser")

        assert tool["parameters"]["required"] == ["session"]
        assert tool["meta"]["cookie_params"] == ["session"]
        assert tool["meta"]["sensitive_params"] == ["session"]

    def test_openapi_empty_operation_security_disables_root_api_key(self):
        spec = {
            "openapi": "3.0.0",
            "components": {
                "securitySchemes": {
                    "ApiKeyAuth": {
                        "type": "apiKey",
                        "in": "header",
                        "name": "X-API-Key",
                    }
                }
            },
            "security": [{"ApiKeyAuth": []}],
            "paths": {
                "/public": {
                    "get": {
                        "operationId": "listPublicDocs",
                        "security": [],
                    }
                }
            },
        }

        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://api.example.com", tools)
        tool = next(t for t in tools if t["name"] == "listPublicDocs")

        assert "X-API-Key" not in tool["parameters"]["properties"]
        assert tool["parameters"]["required"] == []
        assert tool["meta"]["header_params"] == []
        assert "sensitive_params" not in tool["meta"]

    def test_swagger2_api_key_security_header_becomes_required_header_param(self):
        spec = {
            "swagger": "2.0",
            "securityDefinitions": {
                "ApiKeyAuth": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "X-API-Key",
                }
            },
            "security": [{"ApiKeyAuth": []}],
            "paths": {
                "/private/docs": {
                    "get": {
                        "operationId": "listPrivateDocs",
                    }
                }
            },
        }

        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://api.example.com", tools)
        tool = next(t for t in tools if t["name"] == "listPrivateDocs")

        assert tool["parameters"]["required"] == ["X-API-Key"]
        assert tool["meta"]["header_params"] == ["X-API-Key"]
        assert tool["meta"]["sensitive_params"] == ["X-API-Key"]

    def test_openapi_http_bearer_security_becomes_authorization_header(self):
        spec = {
            "openapi": "3.0.0",
            "components": {
                "securitySchemes": {
                    "BearerAuth": {
                        "type": "http",
                        "scheme": "bearer",
                        "bearerFormat": "JWT",
                    }
                }
            },
            "security": [{"BearerAuth": []}],
            "paths": {
                "/private/docs": {
                    "get": {
                        "operationId": "listPrivateDocs",
                    }
                }
            },
        }

        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://api.example.com", tools)
        tool = next(t for t in tools if t["name"] == "listPrivateDocs")
        auth_schema = tool["parameters"]["properties"]["Authorization"]

        assert auth_schema["type"] == "string"
        assert auth_schema["x-hydra-sensitive"] is True
        assert auth_schema["x-hydra-auth-scheme"] == "bearer"
        assert tool["parameters"]["required"] == ["Authorization"]
        assert tool["meta"]["header_params"] == ["Authorization"]
        assert tool["meta"]["sensitive_params"] == ["Authorization"]

    def test_openapi_http_basic_security_becomes_authorization_header(self):
        spec = {
            "openapi": "3.0.0",
            "components": {
                "securitySchemes": {
                    "BasicAuth": {
                        "type": "http",
                        "scheme": "basic",
                    }
                }
            },
            "security": [{"BasicAuth": []}],
            "paths": {
                "/me": {
                    "get": {
                        "operationId": "getCurrentUser",
                    }
                }
            },
        }

        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://api.example.com", tools)
        tool = next(t for t in tools if t["name"] == "getCurrentUser")
        auth_schema = tool["parameters"]["properties"]["Authorization"]

        assert auth_schema["x-hydra-auth-scheme"] == "basic"
        assert tool["parameters"]["required"] == ["Authorization"]
        assert tool["meta"]["header_params"] == ["Authorization"]
        assert tool["meta"]["sensitive_params"] == ["Authorization"]

    def test_swagger2_basic_security_becomes_authorization_header(self):
        spec = {
            "swagger": "2.0",
            "securityDefinitions": {
                "BasicAuth": {
                    "type": "basic",
                }
            },
            "security": [{"BasicAuth": []}],
            "paths": {
                "/me": {
                    "get": {
                        "operationId": "getCurrentUser",
                    }
                }
            },
        }

        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://api.example.com", tools)
        tool = next(t for t in tools if t["name"] == "getCurrentUser")

        assert tool["parameters"]["properties"]["Authorization"]["x-hydra-auth-scheme"] == "basic"
        assert tool["meta"]["header_params"] == ["Authorization"]
        assert tool["meta"]["sensitive_params"] == ["Authorization"]

    def test_openapi_uses_oauth_security_alternative_for_token_handoff(self):
        spec = {
            "openapi": "3.0.0",
            "components": {
                "securitySchemes": {
                    "OAuth": {
                        "type": "oauth2",
                        "flows": {},
                    },
                    "BearerAuth": {
                        "type": "http",
                        "scheme": "bearer",
                    },
                }
            },
            "security": [{"OAuth": []}, {"BearerAuth": []}],
            "paths": {
                "/private/docs": {
                    "get": {
                        "operationId": "listPrivateDocs",
                    }
                }
            },
        }

        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://api.example.com", tools)
        tool = next(t for t in tools if t["name"] == "listPrivateDocs")

        assert tool["parameters"]["properties"]["Authorization"]["x-hydra-auth-scheme"] == "oauth2"
        assert tool["parameters"]["properties"]["Authorization"]["x-hydra-security-scheme"] == "OAuth"
        assert tool["meta"]["header_params"] == ["Authorization"]

    def test_openapi_unsupported_security_does_not_create_auth_param(self):
        spec = {
            "openapi": "3.0.0",
            "components": {
                "securitySchemes": {
                    "ClientCert": {
                        "type": "mutualTLS",
                    }
                }
            },
            "security": [{"ClientCert": []}],
            "paths": {
                "/private/docs": {
                    "get": {
                        "operationId": "listPrivateDocs",
                    }
                }
            },
        }

        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://api.example.com", tools)
        tool = next(t for t in tools if t["name"] == "listPrivateDocs")

        assert "Authorization" not in tool["parameters"]["properties"]
        assert tool["parameters"]["required"] == []
        assert tool["meta"]["header_params"] == []
        assert tool["meta"]["auth_required"] is True
        assert tool["meta"]["unsupported_auth_schemes"] == ["ClientCert:mutualtls"]
        assert "sensitive_params" not in tool["meta"]

    def test_openapi3_request_body_included(self):
        tools = []
        self.scout._generate_openapi_fallback_tools(OPENAPI3_SPEC, "https://api.example.com", tools)
        create_pet = next(t for t in tools if t["name"] == "createPet")
        props = create_pet["parameters"]["properties"]
        assert "id" in props
        assert "name" in props
        assert props["id"]["type"] == "integer"
        required = create_pet["parameters"]["required"]
        assert "id" in required
        assert "name" in required

    def test_openapi_body_schema_preserves_default_and_example_metadata(self):
        spec = {
            "openapi": "3.0.0",
            "paths": {
                "/customers": {
                    "post": {
                        "operationId": "createCustomer",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "plan": {
                                                "type": "string",
                                                "description": "Billing plan",
                                                "default": "free",
                                                "example": "pro",
                                            }
                                        },
                                        "required": ["plan"],
                                    }
                                }
                            }
                        },
                    }
                }
            },
        }

        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://api.example.com", tools)
        create_customer = next(t for t in tools if t["name"] == "createCustomer")
        plan_schema = create_customer["parameters"]["properties"]["plan"]

        assert plan_schema == {
            "type": "string",
            "description": "Billing plan",
            "default": "free",
            "example": "pro",
        }

    def test_openapi3_path_param_type(self):
        tools = []
        self.scout._generate_openapi_fallback_tools(OPENAPI3_SPEC, "https://api.example.com", tools)
        get_pet = next(t for t in tools if t["name"] == "getPet")
        props = get_pet["parameters"]["properties"]
        assert props["petId"]["type"] == "integer"
        assert "petId" in get_pet["parameters"]["required"]

    def test_openapi_root_oneof_body_tool_unwraps_synthetic_body_param(self):
        spec = {
            "openapi": "3.0.0",
            "paths": {
                "/lookup": {
                    "post": {
                        "operationId": "lookupCustomer",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "oneOf": [
                                            {
                                                "type": "object",
                                                "properties": {"email": {"type": "string"}},
                                                "required": ["email"],
                                            },
                                            {
                                                "type": "object",
                                                "properties": {"order_id": {"type": "integer"}},
                                                "required": ["order_id"],
                                            },
                                        ]
                                    }
                                }
                            }
                        },
                    }
                }
            },
        }

        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://api.example.com", tools)
        lookup = next(t for t in tools if t["name"] == "lookupCustomer")

        assert lookup["parameters"]["required"] == ["body"]
        assert lookup["parameters"]["properties"]["body"]["oneOf"][0]["required"] == ["email"]
        assert lookup["meta"]["body_params"] == ["body"]
        assert lookup["meta"]["body_root_param"] == "body"

    def test_openapi_oauth2_security_generates_sensitive_authorization_param(self):
        spec = {
            "openapi": "3.0.0",
            "components": {
                "securitySchemes": {
                    "UserOAuth": {
                        "type": "oauth2",
                        "flows": {
                            "clientCredentials": {
                                "tokenUrl": "https://auth.example.com/token",
                                "scopes": {"docs:read": "Read docs"},
                            }
                        },
                    }
                }
            },
            "paths": {
                "/private/docs": {
                    "get": {
                        "operationId": "listPrivateDocs",
                        "security": [{"UserOAuth": ["docs:read"]}],
                    }
                }
            },
        }

        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://api.example.com", tools)
        tool = next(t for t in tools if t["name"] == "listPrivateDocs")

        authorization = tool["parameters"]["properties"]["Authorization"]
        assert authorization["x-hydra-sensitive"] is True
        assert authorization["x-hydra-auth-scheme"] == "oauth2"
        assert authorization["x-hydra-security-scheme"] == "UserOAuth"
        assert tool["parameters"]["required"] == ["Authorization"]
        assert tool["meta"]["header_params"] == ["Authorization"]
        assert tool["meta"]["sensitive_params"] == ["Authorization"]
        assert "unsupported_auth_schemes" not in tool["meta"]

    def test_swagger2_body_params_included(self):
        tools = []
        self.scout._generate_openapi_fallback_tools(SWAGGER2_SPEC, "https://api.example.com", tools)
        order_tool = next((t for t in tools if t["name"] == "createOrder"), None)
        assert order_tool is not None
        props = order_tool["parameters"]["properties"]
        assert "quantity" in props
        assert props["quantity"]["type"] == "integer"
        assert "price" in props
        assert props["price"]["type"] == "number"

    def test_swagger2_query_param_types(self):
        tools = []
        self.scout._generate_openapi_fallback_tools(SWAGGER2_SPEC, "https://api.example.com", tools)
        list_items = next(t for t in tools if t["name"] == "listItems")
        props = list_items["parameters"]["properties"]
        assert props["page"]["type"] == "integer"
        assert props["filter"]["type"] == "string"

    def test_meta_contains_method_and_url(self):
        tools = []
        self.scout._generate_openapi_fallback_tools(OPENAPI3_SPEC, "https://api.example.com", tools)
        list_pets = next(t for t in tools if t["name"] == "listPets")
        assert list_pets["meta"]["method"] == "GET"
        assert list_pets["meta"]["url"] == "https://api.example.com/pets"

    def test_openapi_server_absolute_url_is_used(self):
        spec = {
            "openapi": "3.0.0",
            "servers": [{"url": "https://api.example.com/v2"}],
            "paths": {
                "/items": {
                    "get": {
                        "operationId": "listItems",
                        "summary": "List items",
                    }
                }
            },
        }
        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://www.example.com", tools)

        list_items = next(t for t in tools if t["name"] == "listItems")
        assert list_items["meta"]["url"] == "https://api.example.com/v2/items"

    def test_openapi_server_relative_url_is_resolved_against_site_origin(self):
        spec = {
            "openapi": "3.0.0",
            "servers": [{"url": "/api/v1"}],
            "paths": {
                "/items": {
                    "get": {
                        "operationId": "listItems",
                        "summary": "List items",
                    }
                }
            },
        }
        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://www.example.com", tools)

        list_items = next(t for t in tools if t["name"] == "listItems")
        assert list_items["meta"]["url"] == "https://www.example.com/api/v1/items"

    def test_openapi_server_variables_use_defaults(self):
        spec = {
            "openapi": "3.0.0",
            "servers": [
                {
                    "url": "https://api.example.com/{version}",
                    "variables": {
                        "version": {
                            "default": "v3",
                            "enum": ["v1", "v2", "v3"],
                        }
                    },
                }
            ],
            "paths": {
                "/items": {
                    "get": {
                        "operationId": "listItems",
                        "summary": "List items",
                    }
                }
            },
        }
        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://www.example.com", tools)

        list_items = next(t for t in tools if t["name"] == "listItems")
        assert list_items["meta"]["url"] == "https://api.example.com/v3/items"

    def test_meta_contains_parameter_locations(self):
        tools = []
        self.scout._generate_openapi_fallback_tools(OPENAPI3_SPEC, "https://api.example.com", tools)

        list_pets = next(t for t in tools if t["name"] == "listPets")
        create_pet = next(t for t in tools if t["name"] == "createPet")
        get_pet = next(t for t in tools if t["name"] == "getPet")

        assert list_pets["meta"]["query_params"] == ["limit", "active"]
        assert create_pet["meta"]["body_params"] == ["id", "name", "alive"]
        assert get_pet["meta"]["path_params"] == ["petId"]

    def test_patch_method_included(self):
        spec = {
            "paths": {
                "/resource": {
                    "patch": {
                        "operationId": "updateResource",
                        "summary": "Partial update",
                        "parameters": [],
                    }
                }
            }
        }
        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://api.example.com", tools)
        names = [t["name"] for t in tools]
        assert "updateResource" in names

    def test_bad_spec_does_not_raise(self):
        # Empty spec
        tools = []
        self.scout._generate_openapi_fallback_tools({}, "https://api.example.com", tools)
        assert tools == []

    def test_none_values_in_paths_do_not_crash(self):
        spec = {"paths": {"/broken": None}}
        tools = []
        self.scout._generate_openapi_fallback_tools(spec, "https://api.example.com", tools)
        # Should silently skip


# ---------------------------------------------------------------------------
# _gql_build_tools tests
# ---------------------------------------------------------------------------

class TestGqlBuildTools:
    def test_generic_tool_always_present(self):
        tools = _gql_build_tools(GQL_INTROSPECTION_RESPONSE, "https://api.example.com/graphql")
        names = [t["name"] for t in tools]
        assert "graphql_query" in names

    def test_per_query_field_tools_generated(self):
        tools = _gql_build_tools(GQL_INTROSPECTION_RESPONSE, "https://api.example.com/graphql")
        names = [t["name"] for t in tools]
        assert "graphql_getUser" in names
        assert "graphql_listProducts" in names

    def test_per_mutation_field_tools_generated(self):
        tools = _gql_build_tools(GQL_INTROSPECTION_RESPONSE, "https://api.example.com/graphql")
        names = [t["name"] for t in tools]
        assert "graphql_createUser" in names

    def test_field_description_includes_args(self):
        tools = _gql_build_tools(GQL_INTROSPECTION_RESPONSE, "https://api.example.com/graphql")
        get_user = next(t for t in tools if t["name"] == "graphql_getUser")
        assert "id" in get_user["description"]

    def test_generic_tool_description_includes_type_names(self):
        tools = _gql_build_tools(GQL_INTROSPECTION_RESPONSE, "https://api.example.com/graphql")
        generic = next(t for t in tools if t["name"] == "graphql_query")
        assert "Query" in generic["description"]
        assert "Mutation" in generic["description"]

    def test_introspection_types_double_underscore_filtered(self):
        tools = _gql_build_tools(GQL_INTROSPECTION_RESPONSE, "https://api.example.com/graphql")
        generic = next(t for t in tools if t["name"] == "graphql_query")
        assert "__Type" not in generic["description"]

    def test_empty_response_does_not_crash(self):
        tools = _gql_build_tools({}, "https://api.example.com/graphql")
        assert tools == []

    def test_missing_data_key_does_not_crash(self):
        tools = _gql_build_tools({"data": {}}, "https://api.example.com/graphql")
        assert tools == []

    def test_generic_tool_has_required_query_param(self):
        tools = _gql_build_tools(GQL_INTROSPECTION_RESPONSE, "https://api.example.com/graphql")
        generic = next(t for t in tools if t["name"] == "graphql_query")
        assert "query" in generic["parameters"]["properties"]
        assert "query" in generic["parameters"]["required"]

    def test_per_field_tool_exposes_graphql_args(self):
        tools = _gql_build_tools(GQL_INTROSPECTION_RESPONSE, "https://api.example.com/graphql")
        get_user = next(t for t in tools if t["name"] == "graphql_getUser")
        props = get_user["parameters"]["properties"]

        assert "query" not in props
        assert props["id"]["type"] == "string"
        assert get_user["meta"]["graphql_operation"] == {
            "kind": "query",
            "field": "getUser",
            "arg_types": {"id": "ID"},
            "selection_fields": ["id", "name", "email"],
        }

    def test_per_field_tool_records_scalar_selection_fields(self):
        tools = _gql_build_tools(GQL_INTROSPECTION_RESPONSE, "https://api.example.com/graphql")
        create_user = next(t for t in tools if t["name"] == "graphql_createUser")

        assert create_user["meta"]["graphql_operation"]["selection_fields"] == ["id", "name", "email"]

    def test_per_field_tool_exposes_graphql_list_args_as_array_schema(self):
        schema = {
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
                                    "name": "usersByIds",
                                    "description": "Fetch users by IDs",
                                    "type": {"name": "User", "kind": "OBJECT", "ofType": None},
                                    "args": [
                                        {
                                            "name": "ids",
                                            "description": "User IDs",
                                            "type": {
                                                "name": None,
                                                "kind": "NON_NULL",
                                                "ofType": {
                                                    "name": None,
                                                    "kind": "LIST",
                                                    "ofType": {
                                                        "name": None,
                                                        "kind": "NON_NULL",
                                                        "ofType": {
                                                            "name": "ID",
                                                            "kind": "SCALAR",
                                                            "ofType": None,
                                                        },
                                                    },
                                                },
                                            },
                                        }
                                    ],
                                }
                            ],
                        },
                        {
                            "name": "User",
                            "kind": "OBJECT",
                            "fields": [
                                {
                                    "name": "id",
                                    "type": {"name": "ID", "kind": "SCALAR", "ofType": None},
                                    "args": [],
                                }
                            ],
                        },
                    ],
                }
            }
        }

        tools = _gql_build_tools(schema, "https://api.example.com/graphql")
        users_by_ids = next(t for t in tools if t["name"] == "graphql_usersByIds")
        ids_schema = users_by_ids["parameters"]["properties"]["ids"]

        assert users_by_ids["parameters"]["required"] == ["ids"]
        assert ids_schema == {
            "type": "array",
            "items": {"type": "string"},
            "description": "User IDs",
        }
        assert users_by_ids["meta"]["graphql_operation"]["arg_types"] == {
            "ids": "[ID!]!"
        }

    def test_per_field_tool_expands_graphql_input_object_arguments(self):
        schema = {
            "data": {
                "__schema": {
                    "queryType": None,
                    "mutationType": {"name": "Mutation"},
                    "types": [
                        {
                            "name": "Mutation",
                            "kind": "OBJECT",
                            "fields": [
                                {
                                    "name": "createUser",
                                    "description": "Create user",
                                    "type": {"name": "User", "kind": "OBJECT", "ofType": None},
                                    "args": [
                                        {
                                            "name": "input",
                                            "description": "Create user input",
                                            "type": {
                                                "name": None,
                                                "kind": "NON_NULL",
                                                "ofType": {
                                                    "name": "CreateUserInput",
                                                    "kind": "INPUT_OBJECT",
                                                    "ofType": None,
                                                },
                                            },
                                        }
                                    ],
                                }
                            ],
                        },
                        {
                            "name": "CreateUserInput",
                            "kind": "INPUT_OBJECT",
                            "inputFields": [
                                {
                                    "name": "email",
                                    "description": "Email address",
                                    "type": {
                                        "name": None,
                                        "kind": "NON_NULL",
                                        "ofType": {
                                            "name": "String",
                                            "kind": "SCALAR",
                                            "ofType": None,
                                        },
                                    },
                                },
                                {
                                    "name": "role",
                                    "description": "Account role",
                                    "type": {
                                        "name": "UserRole",
                                        "kind": "ENUM",
                                        "ofType": None,
                                    },
                                },
                            ],
                        },
                        {
                            "name": "UserRole",
                            "kind": "ENUM",
                            "enumValues": [
                                {"name": "ADMIN", "description": "Admin user"},
                                {"name": "MEMBER", "description": "Member user"},
                            ],
                        },
                        {
                            "name": "User",
                            "kind": "OBJECT",
                            "fields": [
                                {
                                    "name": "id",
                                    "type": {"name": "ID", "kind": "SCALAR", "ofType": None},
                                    "args": [],
                                }
                            ],
                        },
                    ],
                }
            }
        }

        tools = _gql_build_tools(schema, "https://api.example.com/graphql")
        create_user = next(t for t in tools if t["name"] == "graphql_createUser")
        input_schema = create_user["parameters"]["properties"]["input"]

        assert create_user["parameters"]["required"] == ["input"]
        assert input_schema == {
            "type": "object",
            "properties": {
                "email": {"type": "string", "description": "Email address"},
                "role": {
                    "type": "string",
                    "enum": ["ADMIN", "MEMBER"],
                    "description": "Account role",
                },
            },
            "required": ["email"],
            "description": "Create user input",
        }
        assert create_user["meta"]["graphql_operation"]["arg_types"] == {
            "input": "CreateUserInput!"
        }


# ---------------------------------------------------------------------------
# MCP manifest helper tests
# ---------------------------------------------------------------------------

class TestMCPManifestTools:
    def test_streamable_http_manifest_preserves_protocol_version(self):
        manifest = {
            "transport": {"type": "streamable_http", "url": "/mcp"},
            "protocolVersion": "2025-06-18",
            "tools": [
                {
                    "name": "search_docs",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                }
            ],
        }

        tools = _mcp_build_tools(manifest, "https://docs.example.com")

        assert len(tools) == 1
        meta = tools[0]["meta"]
        assert meta["action"] == "mcp_call"
        assert meta["method"] == "POST"
        assert meta["url"] == "https://docs.example.com/mcp"
        assert meta["mcp_transport"] == "streamable-http"
        assert meta["mcp_protocol_version"] == "2025-06-18"

    def test_sse_manifest_without_per_tool_http_endpoint_builds_mcp_call(self):
        manifest = {
            "transport": {"type": "sse", "url": "/events"},
            "tools": [
                {
                    "name": "search_docs",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                }
            ],
        }

        tools = _mcp_build_tools(manifest, "https://docs.example.com")

        assert len(tools) == 1
        meta = tools[0]["meta"]
        assert meta["action"] == "mcp_call"
        assert meta["method"] == "POST"
        assert meta["url"] == "https://docs.example.com/events"
        assert meta["mcp_transport"] == "sse"
        assert meta["mcp_tool"] == "search_docs"


# ---------------------------------------------------------------------------
# _extract_swagger_ui_spec_url tests
# ---------------------------------------------------------------------------

class TestExtractSwaggerUISpecUrl:
    def test_extracts_url_from_swaggeruibundle(self):
        html = """
        <html><body>
        <script>
        SwaggerUIBundle({
          url: "/v3/api-docs",
          dom_id: '#swagger-ui',
        })
        </script>
        </body></html>
        """
        result = _extract_swagger_ui_spec_url(html, "https://api.example.com")
        assert result == "https://api.example.com/v3/api-docs"

    def test_extracts_absolute_url(self):
        html = 'url: "https://cdn.example.com/openapi.json"'
        result = _extract_swagger_ui_spec_url(html, "https://api.example.com")
        assert result == "https://cdn.example.com/openapi.json"

    def test_extracts_data_url_attribute(self):
        html = '<div id="swagger-ui" data-url="/api/swagger.json"></div>'
        result = _extract_swagger_ui_spec_url(html, "https://api.example.com")
        assert result == "https://api.example.com/api/swagger.json"

    def test_returns_none_when_not_found(self):
        html = "<html><body><p>No swagger here</p></body></html>"
        result = _extract_swagger_ui_spec_url(html, "https://api.example.com")
        assert result is None


# ---------------------------------------------------------------------------
# ProtocolScout structural / backward-compatibility tests
# ---------------------------------------------------------------------------

class TestProtocolScoutStructure:
    def test_common_paths_contains_original_paths(self):
        scout = ProtocolScout()
        # Original paths must still be present
        assert "/openapi.json" in scout.common_paths
        assert "/swagger.json" in scout.common_paths
        assert "/robots.txt" in scout.common_paths
        assert "/graphql" in scout.common_paths
        assert "/swagger-ui.html" in scout.common_paths
        assert "/wp-json/" in scout.common_paths
        assert "/api/v1/spec" in scout.common_paths

    def test_common_paths_contains_new_paths(self):
        scout = ProtocolScout()
        assert "/v3/api-docs" in scout.common_paths
        assert "/v2/api-docs" in scout.common_paths
        assert "/api-docs" in scout.common_paths
        assert "/openapi.yaml" in scout.common_paths
        assert "/api/openapi.json" in scout.common_paths

    def test_generate_graphql_fallback_tools_backward_compat(self):
        """_generate_graphql_fallback_tools must still be callable on the instance."""
        scout = ProtocolScout()
        tools = []
        scout._generate_graphql_fallback_tools(GQL_INTROSPECTION_RESPONSE, "https://api.example.com/graphql", tools)
        names = [t["name"] for t in tools]
        assert "graphql_query" in names

    def test_generate_openapi_fallback_tools_backward_compat(self):
        scout = ProtocolScout()
        tools = []
        scout._generate_openapi_fallback_tools(OPENAPI3_SPEC, "https://api.example.com", tools)
        assert len(tools) > 0


# ---------------------------------------------------------------------------
# Native H1 capability IR emission
# ---------------------------------------------------------------------------

class TestProtocolScoutCapabilityIR:
    def test_h1_emits_canonical_ir_from_openapi_tools(self):
        scout = ProtocolScout()
        tools = []
        scout._generate_openapi_fallback_tools(OPENAPI3_SPEC, "https://api.example.com", tools)

        capabilities = scout.compile_capabilities(
            {"api_type": "openapi", "fallback_tools": tools},
            namespace="api.example.com",
        )

        list_pets = next(cap for cap in capabilities if cap["tool_name"] == "listPets")
        assert list_pets["source_type"] == "openapi"
        assert list_pets["meta"]["source_head"] == "H1"
        assert list_pets["side_effect"] == "read"
        assert list_pets["namespace"] == "api.example.com"

    def test_h1_emits_canonical_ir_from_graphql_tools(self):
        scout = ProtocolScout()
        tools = []
        scout._generate_graphql_fallback_tools(
            GQL_INTROSPECTION_RESPONSE,
            "https://api.example.com/graphql",
            tools,
        )

        capabilities = scout.compile_capabilities(
            {"api_type": "graphql", "fallback_tools": tools},
            namespace="api.example.com",
        )

        get_user = next(cap for cap in capabilities if cap["tool_name"] == "graphql_getUser")
        assert get_user["source_type"] == "graphql"
        assert get_user["meta"]["source_head"] == "H1"

    def test_h1_emits_canonical_ir_from_embedded_next_data(self):
        scout = ProtocolScout()
        source = {
            "type": "next_data",
            "name": "__NEXT_DATA__",
            "url": "https://shop.example/product",
            "data": {"props": {"pageProps": {"product": "Hydra Stand"}}},
        }
        tools = _build_app_data_tools([source])

        capabilities = scout.compile_capabilities(
            {"app_data_sources": [source], "fallback_tools": tools},
            namespace="shop.example",
        )

        app_data = next(cap for cap in capabilities if cap["tool_name"] == "app_data_next_data")
        assert app_data["source_type"] == "embedded_next"
        assert app_data["meta"]["source_head"] == "H1"

    def test_h1_emits_canonical_ir_from_json_ld(self):
        scout = ProtocolScout()
        source = {
            "type": "json_ld",
            "name": "json_ld_1",
            "url": "https://shop.example/product",
            "data": {"@type": "Product", "name": "Hydra Stand"},
        }
        tools = _build_app_data_tools([source])

        capabilities = scout.compile_capabilities(
            {"app_data_sources": [source], "fallback_tools": tools},
            namespace="shop.example",
        )

        json_ld = next(cap for cap in capabilities if cap["tool_name"] == "app_data_json_ld")
        assert json_ld["source_type"] == "json_ld"
        assert json_ld["meta"]["source_head"] == "H1"

    def test_h1_emits_canonical_ir_from_llms_txt(self):
        scout = ProtocolScout()
        tools = []
        scout._generate_openapi_fallback_tools(OPENAPI3_SPEC, "https://api.example.com", tools)
        for tool in tools:
            tool.setdefault("meta", {})["discovered_via"] = "llms_txt"

        capabilities = scout.compile_capabilities(
            {
                "api_type": "openapi",
                "llms_txt_refs": ["https://api.example.com/openapi.json"],
                "fallback_tools": tools,
            },
            namespace="api.example.com",
        )

        list_pets = next(cap for cap in capabilities if cap["tool_name"] == "listPets")
        assert list_pets["source_type"] == "llms_txt"
        assert list_pets["meta"]["source_head"] == "H1"

    def test_h1_emits_canonical_ir_from_sitemap_urls(self):
        scout = ProtocolScout()

        capabilities = scout.compile_capabilities(
            {"sitemap_urls": ["https://shop.example/products?token=secret-canary"]},
            namespace="shop.example",
        )

        sitemap = next(cap for cap in capabilities if cap["source_type"] == "sitemap")
        wire = str(sitemap)
        assert sitemap["meta"]["source_head"] == "H1"
        assert sitemap["side_effect"] == "read"
        assert "secret-canary" not in wire
        assert "products?token" not in wire

    def test_h1_capability_identity_is_deterministic(self):
        scout = ProtocolScout()
        tools = []
        scout._generate_openapi_fallback_tools(OPENAPI3_SPEC, "https://api.example.com", tools)
        result = {"api_type": "openapi", "fallback_tools": tools}

        first = scout.compile_capabilities(result, namespace="api.example.com")
        second = scout.compile_capabilities(result, namespace="api.example.com")

        assert [cap["id"] for cap in first] == [cap["id"] for cap in second]

    def test_h1_capability_metadata_redacts_url_and_sensitive_fields(self):
        scout = ProtocolScout()
        tools = [
            {
                "name": "secretSearch",
                "description": "Search private docs",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "Authorization": {"type": "string", "x-hydra-sensitive": True},
                        "query": {"type": "string"},
                    },
                    "required": ["Authorization"],
                },
                "meta": {
                    "action": "api_call",
                    "method": "GET",
                    "url": "https://api.example.com/search?token=secret-canary",
                    "header_params": ["Authorization"],
                    "sensitive_params": ["Authorization"],
                },
            }
        ]

        capabilities = scout.compile_capabilities(
            {"api_type": "openapi", "fallback_tools": tools},
            namespace="api.example.com",
        )

        wire = str(capabilities)
        assert "secret-canary" not in wire
        assert "search?token" not in wire
        assert capabilities[0]["redaction_policy"]["sensitive_input_fields"] == ["Authorization"]
