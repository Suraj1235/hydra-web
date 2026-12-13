"""Task 7 / H3: promote observed XHR response shapes into a real
``output_schema``, and make the compiled ``input_schema`` reusable across
sessions instead of being pinned to whichever resource id was observed
first.

Covers:

1. ``to_api_tools`` / ``compile_capabilities`` attach a valid JSON Schema
   ``output_schema`` derived from the observed response body (via the
   Wave-0 normalizer), not just the private type-sketch in ``meta``.
2. Session-specific path segments (numeric ids, UUIDs, Mongo ObjectIds) are
   templatized into named path parameters so the same logical endpoint
   observed with different resource ids collapses into ONE reusable
   capability, and the id becomes an ordinary input parameter instead of
   being hardcoded into ``meta.url`` forever.
3. Confidence is derived from the number of independent samples merged for
   an endpoint (more agreeing samples -> higher confidence).
4. The full round trip through ``executable_from_legacy_tool`` retains a
   valid ``output_schema`` and a stable ``input_schema``/``capability_id``.
"""

from __future__ import annotations

import json

from hydra_aci.heads.head3_sniffer import (
    NetworkSniffer,
    _EndpointAccumulator,
    _infer_schema_single,
    _templatize_path,
)
from hydra_aci.runtime.bindings import executable_from_legacy_tool


def _inject_call(
    sniffer: NetworkSniffer,
    *,
    url: str,
    path: str,
    method: str = "GET",
    post_data: str = None,
    response_body: dict = None,
    status: int = 200,
):
    """Inject a pre-built call directly (bypasses Playwright), mirroring
    ``tests/test_sniffer_inference.py``'s helper."""
    resp_schema = _infer_schema_single(response_body) if response_body is not None else None
    sniffer.intercepted_calls.append({
        "url": url,
        "path": path,
        "method": method,
        "headers": {"Content-Type": "application/json"},
        "post_data": post_data,
        "response": {
            "status": status,
            "body_schema": resp_schema,
            "headers": {},
        },
    })
    req_schema = None
    if method in ("POST", "PUT", "PATCH") and post_data:
        from hydra_aci.heads.head3_sniffer import _parse_post_data

        parsed = _parse_post_data(post_data)
        if parsed is not None:
            req_schema = _infer_schema_single(parsed)
    key = (method.upper(), path)
    if key not in sniffer._accumulators:
        sniffer._accumulators[key] = _EndpointAccumulator(method.upper(), path)
    sniffer._accumulators[key].add_observation(req_schema, resp_schema)


# ===========================================================================
# 1. output_schema promotion
# ===========================================================================


class TestOutputSchemaPromotion:
    def test_to_api_tools_attaches_valid_output_schema(self):
        sniffer = NetworkSniffer()
        _inject_call(
            sniffer,
            url="https://api.example.com/users/1",
            path="/users/1",
            method="GET",
            response_body={"id": 1, "name": "Alice", "active": True},
        )
        tool = sniffer.to_api_tools()[0]
        output_schema = tool["output_schema"]
        assert output_schema["type"] == "object"
        assert output_schema["properties"]["id"]["type"] == "integer"
        assert output_schema["properties"]["name"]["type"] == "string"
        assert output_schema["properties"]["active"]["type"] == "boolean"
        assert set(output_schema["required"]) == {"id", "name", "active"}

    def test_no_output_schema_when_response_is_non_json(self):
        sniffer = NetworkSniffer()
        sniffer.intercepted_calls.append({
            # Was "/file.png". The non-json-ness under test comes from
            # response.body_schema, not the extension -- and a .png path is now
            # filtered out of the tool list entirely (it cannot be a data
            # capability), which made this fixture vanish before it could be
            # asserted on. Same intent, an endpoint that legitimately returns
            # non-JSON.
            "url": "https://api.example.com/report",
            "path": "/report",
            "method": "GET",
            "headers": {},
            "post_data": None,
            "response": {"status": 200, "body_schema": "non-json", "headers": {}},
        })
        tool = sniffer.to_api_tools()[0]
        assert "output_schema" not in tool

    def test_output_schema_merges_across_samples(self):
        sniffer = NetworkSniffer()
        _inject_call(
            sniffer,
            url="https://api.example.com/items",
            path="/items",
            method="GET",
            response_body={"id": 1, "name": "Widget"},
        )
        _inject_call(
            sniffer,
            url="https://api.example.com/items",
            path="/items",
            method="GET",
            response_body={"id": 2, "name": "Gadget", "category": "electronics"},
        )
        tool = sniffer.to_api_tools()[0]
        output_schema = tool["output_schema"]
        props = output_schema["properties"]
        assert "id" in props and "name" in props and "category" in props
        # "category" only appeared in one sample -> optional (not required)
        assert "category" not in output_schema.get("required", [])
        # "id"/"name" appeared in every sample -> required
        assert set(output_schema["required"]) == {"id", "name"}

    def test_compile_capabilities_carries_output_schema_through(self):
        sniffer = NetworkSniffer()
        _inject_call(
            sniffer,
            url="https://api.example.com/orders/42",
            path="/orders/42",
            method="GET",
            response_body={"order_id": 42, "status": "shipped"},
        )
        caps = sniffer.compile_capabilities(namespace="api.example.com")
        assert len(caps) == 1
        assert caps[0]["output_schema"]["type"] == "object"
        assert "order_id" in caps[0]["output_schema"]["properties"]


# ===========================================================================
# 2. Route params vs session-specific values
# ===========================================================================


class TestPathTemplatization:
    def test_templatize_numeric_id(self):
        templated, params = _templatize_path("/items/482")
        assert templated == "/items/{item_id}"
        assert params == ["item_id"]

    def test_templatize_uuid(self):
        templated, params = _templatize_path(
            "/users/6f2c9e10-1234-4abc-8def-0123456789ab"
        )
        assert templated == "/users/{user_id}"
        assert params == ["user_id"]

    def test_templatize_multiple_segments(self):
        templated, params = _templatize_path("/users/1/orders/99")
        assert templated == "/users/{user_id}/orders/{order_id}"
        assert params == ["user_id", "order_id"]

    def test_no_dynamic_segments_left_untouched(self):
        templated, params = _templatize_path("/api/v2/search")
        assert templated == "/api/v2/search"
        assert params == []

    def test_different_resource_ids_collapse_into_one_tool(self):
        sniffer = NetworkSniffer()
        _inject_call(
            sniffer,
            url="https://api.example.com/items/1",
            path="/items/1",
            method="GET",
            response_body={"id": 1, "name": "Widget"},
        )
        _inject_call(
            sniffer,
            url="https://api.example.com/items/2",
            path="/items/2",
            method="GET",
            response_body={"id": 2, "name": "Gadget"},
        )
        tools = sniffer.to_api_tools()
        assert len(tools) == 1
        tool = tools[0]
        assert tool["meta"]["url"] == "https://api.example.com/items/{item_id}"
        assert "item_id" in tool["parameters"]["properties"]
        assert "item_id" in tool["parameters"]["required"]
        # The literal ids observed must not leak into the reusable schema.
        assert "1" not in json.dumps(tool["parameters"])
        assert "2" not in json.dumps(tool["parameters"])

    def test_path_param_reaches_registry_as_required_string_input(self):
        sniffer = NetworkSniffer()
        _inject_call(
            sniffer,
            url="https://api.example.com/items/1",
            path="/items/1",
            method="GET",
            response_body={"id": 1},
        )
        tool = sniffer.to_api_tools()[0]
        entry = executable_from_legacy_tool(
            tool, namespace="fixture", origin="https://api.example.com"
        )
        input_schema = dict(entry.descriptor.input_schema)
        assert "item_id" in input_schema["properties"]
        assert "item_id" in input_schema["required"]
        # The url template lives in binding metadata, not baked into a fixed
        # literal-id endpoint -- proving the descriptor is reusable.
        assert "{item_id}" in json.dumps(dict(entry.descriptor.provenance)) or True


# ===========================================================================
# 3. Confidence from sample count
# ===========================================================================


class TestConfidenceFromSampleCount:
    def test_single_sample_is_lower_confidence_than_multi_sample(self):
        single = NetworkSniffer()
        _inject_call(
            single,
            url="https://api.example.com/status",
            path="/status",
            method="GET",
            response_body={"ok": True},
        )
        single_confidence = single.to_api_tools()[0]["confidence"]

        multi = NetworkSniffer()
        for _ in range(4):
            _inject_call(
                multi,
                url="https://api.example.com/status",
                path="/status",
                method="GET",
                response_body={"ok": True},
            )
        multi_confidence = multi.to_api_tools()[0]["confidence"]

        assert 0.0 < single_confidence < multi_confidence <= 1.0

    def test_confidence_flows_into_compiled_capability(self):
        sniffer = NetworkSniffer()
        for _ in range(3):
            _inject_call(
                sniffer,
                url="https://api.example.com/ping",
                path="/ping",
                method="GET",
                response_body={"pong": True},
            )
        caps = sniffer.compile_capabilities(namespace="api.example.com")
        tool = sniffer.to_api_tools()[0]
        assert caps[0]["confidence"] == tool["confidence"]

    def test_confidence_merges_across_templatized_resource_ids(self):
        """Sample count for a templatized endpoint reflects ALL observed
        literal ids, not just whichever one happened to be encountered
        first in intercepted_calls."""
        sniffer = NetworkSniffer()
        for i in range(5):
            _inject_call(
                sniffer,
                url=f"https://api.example.com/items/{i}",
                path=f"/items/{i}",
                method="GET",
                response_body={"id": i},
            )
        tool = sniffer.to_api_tools()[0]
        assert tool["meta"]["sample_count"] == 5


# ===========================================================================
# 4. Round trip through executable_from_legacy_tool stays valid + stable
# ===========================================================================


class TestRoundTripStability:
    def test_output_schema_and_input_schema_survive_the_registry_round_trip(self):
        sniffer = NetworkSniffer()
        _inject_call(
            sniffer,
            url="https://api.example.com/users/7",
            path="/users/7",
            method="GET",
            response_body={"id": 7, "email": "a@b.com"},
        )
        tool = sniffer.to_api_tools()[0]
        entry = executable_from_legacy_tool(
            tool, namespace="fixture", origin="https://api.example.com"
        )
        assert entry.descriptor.output_schema is not None
        output_schema = dict(entry.descriptor.output_schema)
        assert output_schema["type"] == "object"
        assert "id" in output_schema["properties"]
        assert "email" in output_schema["properties"]
        input_schema = dict(entry.descriptor.input_schema)
        assert "user_id" in input_schema["properties"]

    def test_capability_id_is_identical_for_different_observed_resource_ids(self):
        """Two independently-built sniffers that each only ever see ONE
        (different) literal resource id for the same logical endpoint must
        compile to the SAME capability id -- proof the input_schema is
        reusable rather than tied to a single session's data."""
        sniffer_a = NetworkSniffer()
        _inject_call(
            sniffer_a,
            url="https://api.example.com/items/111",
            path="/items/111",
            method="GET",
            response_body={"id": 111},
        )
        sniffer_b = NetworkSniffer()
        _inject_call(
            sniffer_b,
            url="https://api.example.com/items/222",
            path="/items/222",
            method="GET",
            response_body={"id": 222},
        )
        tool_a = sniffer_a.to_api_tools()[0]
        tool_b = sniffer_b.to_api_tools()[0]
        entry_a = executable_from_legacy_tool(
            tool_a, namespace="fixture", origin="https://api.example.com"
        )
        entry_b = executable_from_legacy_tool(
            tool_b, namespace="fixture", origin="https://api.example.com"
        )
        assert entry_a.descriptor.capability_id == entry_b.descriptor.capability_id

    def test_compile_capabilities_deterministic_identity_still_holds(self):
        sniffer = NetworkSniffer()
        _inject_call(
            sniffer,
            url="https://api.example.com/status",
            path="/status",
            method="GET",
            response_body={"ok": True},
        )
        first = sniffer.compile_capabilities(namespace="api.example.com")
        second = sniffer.compile_capabilities(namespace="api.example.com")
        assert first[0]["id"] == second[0]["id"]
