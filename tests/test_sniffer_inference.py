"""Tests for Head 3 (NetworkSniffer) — inference improvements P3.

Covers:
1. REQUEST vs RESPONSE bug fix:
   - to_api_tools() must NOT populate request body params from response body_schema.
   - to_api_tools() must infer request body params from post_data for POST/PUT/PATCH.
   - Response schema must appear only in meta.response_schema, NOT in parameters.

2. Multi-sample inference:
   - infer_schema merges array elements (not just data[0]).
   - Per-endpoint accumulator unions fields across multiple observations.
   - Fields seen in ALL samples are required; fields in only SOME are optional.

3. Accumulator helpers:
   - get_accumulated_schema returns merged schemas per endpoint.
   - get_all_accumulated_schemas covers all endpoints.
   - merge_schemas public API works correctly.

4. Schema merging edge cases:
   - _merge_type / _merge_dict_schemas cover nullable widening, type conflict, etc.

5. Backward-compat:
   - intercepted_calls behaves like a list (iteration, len, indexing).
   - Deque maxlen eviction replaces the old pop(0) approach.
"""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

from hydra_aci.heads.head3_sniffer import (
    NetworkSniffer,
    _EndpointAccumulator,
    _infer_schema_single,
    _merge_dict_schemas,
    _merge_type,
    _parse_post_data,
    _wrap_optional,
)


_RUN_SYNC_LOOP = None


def _run_sync(coro):
    """Py3.13-safe runner: reuse one persistent event loop across these
    sync-style async tests so a shared asyncio.Lock stays bound to a single
    loop (Python 3.13 no longer auto-creates a loop for get_event_loop())."""
    global _RUN_SYNC_LOOP
    if _RUN_SYNC_LOOP is None or _RUN_SYNC_LOOP.is_closed():
        _RUN_SYNC_LOOP = asyncio.new_event_loop()
    loop = _RUN_SYNC_LOOP
    asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _FakeConfig:
    def __init__(self, authorized_use: bool = False):
        self.authorized_use = authorized_use


def _make_sniffer(**kwargs) -> NetworkSniffer:
    return NetworkSniffer(**kwargs)


def _inject_call(
    sniffer: NetworkSniffer,
    *,
    url: str = "https://api.example.com/users",
    path: str = "/users",
    method: str = "POST",
    post_data: str = None,
    response_body: dict = None,
    status: int = 200,
):
    """Inject a pre-built call directly (bypasses Playwright)."""
    resp_schema = _infer_schema_single(response_body) if response_body else None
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
    # Also update the accumulator as _handle_response would
    req_schema = None
    if method in ("POST", "PUT", "PATCH") and post_data:
        parsed = _parse_post_data(post_data)
        if parsed is not None:
            req_schema = _infer_schema_single(parsed)
    key = (method.upper(), path)
    if key not in sniffer._accumulators:
        sniffer._accumulators[key] = _EndpointAccumulator(method.upper(), path)
    sniffer._accumulators[key].add_observation(req_schema, resp_schema)


# ===========================================================================
# 1. REQUEST vs RESPONSE bug fix
# ===========================================================================

class TestRequestVsResponseBugFix:
    """to_api_tools must infer request body from post_data, not response body."""

    def test_post_body_params_come_from_post_data(self):
        sniffer = _make_sniffer()
        post_data = json.dumps({"username": "alice", "age": 30})
        response_body = {"id": 99, "created": True}
        _inject_call(
            sniffer,
            method="POST",
            post_data=post_data,
            response_body=response_body,
        )
        tools = sniffer.to_api_tools()
        assert len(tools) == 1
        props = tools[0]["parameters"]["properties"]
        # Request body fields should be present
        assert "username" in props
        assert "age" in props
        # Response-only fields must NOT appear as input params
        assert "id" not in props
        assert "created" not in props

    def test_response_schema_is_in_meta_not_params(self):
        sniffer = _make_sniffer()
        _inject_call(
            sniffer,
            method="POST",
            post_data=json.dumps({"title": "hello"}),
            response_body={"post_id": 7, "slug": "hello"},
        )
        tools = sniffer.to_api_tools()
        assert len(tools) == 1
        # Response schema must appear in meta
        meta = tools[0]["meta"]
        assert "response_schema" in meta
        rs = meta["response_schema"]
        assert isinstance(rs, dict)
        assert "post_id" in rs
        assert "slug" in rs
        # Those fields must not bleed into parameters
        props = tools[0]["parameters"]["properties"]
        assert "post_id" not in props
        assert "slug" not in props

    def test_get_request_has_no_body_params(self):
        sniffer = _make_sniffer()
        _inject_call(
            sniffer,
            url="https://api.example.com/users?page=1",
            path="/users",
            method="GET",
            post_data=None,
            response_body={"items": [], "total": 0},
        )
        tools = sniffer.to_api_tools()
        assert len(tools) == 1
        props = tools[0]["parameters"]["properties"]
        # No request body fields for GET
        assert "items" not in props
        assert "total" not in props

    def test_get_query_params_become_defaults_not_hardcoded_url(self):
        sniffer = _make_sniffer()
        _inject_call(
            sniffer,
            url="https://api.example.com/search?q=hydra&page=1",
            path="/search",
            method="GET",
            post_data=None,
            response_body={"items": [], "total": 0},
        )

        tool = sniffer.to_api_tools()[0]

        assert tool["meta"]["url"] == "https://api.example.com/search"
        assert tool["meta"]["query_params"] == ["q", "page"]
        assert tool["meta"]["query_defaults"] == {"q": "hydra", "page": "1"}
        assert "q" in tool["parameters"]["properties"]
        assert "page" in tool["parameters"]["properties"]

    def test_post_query_params_are_separate_from_body_params(self):
        sniffer = _make_sniffer()
        _inject_call(
            sniffer,
            url="https://api.example.com/search?cursor=abc",
            path="/search",
            method="POST",
            post_data=json.dumps({"query": "hydra"}),
            response_body={"items": []},
        )

        tool = sniffer.to_api_tools()[0]

        assert tool["meta"]["url"] == "https://api.example.com/search"
        assert tool["meta"]["query_params"] == ["cursor"]
        assert tool["meta"]["query_defaults"] == {"cursor": "abc"}
        assert tool["meta"]["body_params"] == ["query"]

    def test_put_body_inferred_from_post_data(self):
        sniffer = _make_sniffer()
        _inject_call(
            sniffer,
            url="https://api.example.com/items/1",
            path="/items/1",
            method="PUT",
            post_data=json.dumps({"name": "widget", "price": 9.99}),
            response_body={"updated": True},
        )
        tools = sniffer.to_api_tools()
        props = tools[0]["parameters"]["properties"]
        assert "name" in props
        assert "price" in props
        assert "updated" not in props

    def test_patch_body_inferred_from_post_data(self):
        sniffer = _make_sniffer()
        _inject_call(
            sniffer,
            url="https://api.example.com/items/2",
            path="/items/2",
            method="PATCH",
            post_data=json.dumps({"active": False}),
            response_body={"ok": True},
        )
        tools = sniffer.to_api_tools()
        props = tools[0]["parameters"]["properties"]
        assert "active" in props
        assert "ok" not in props

    def test_null_post_data_yields_no_body_params_for_post(self):
        sniffer = _make_sniffer()
        _inject_call(
            sniffer,
            method="POST",
            post_data=None,
            response_body={"result": "ok"},
        )
        tools = sniffer.to_api_tools()
        props = tools[0]["parameters"]["properties"]
        # result is a response field — must NOT appear
        assert "result" not in props

    def test_type_mapping_for_request_fields(self):
        """int → integer, float → number, bool → boolean, str → string."""
        sniffer = _make_sniffer()
        _inject_call(
            sniffer,
            method="POST",
            post_data=json.dumps({"count": 5, "ratio": 0.5, "flag": True, "label": "x"}),
            response_body={},
        )
        tools = sniffer.to_api_tools()
        props = tools[0]["parameters"]["properties"]
        assert props["count"]["type"] == "integer"
        assert props["ratio"]["type"] == "number"
        assert props["flag"]["type"] == "boolean"
        assert props["label"]["type"] == "string"


# ===========================================================================
# 2. Multi-sample inference via _infer_schema_single
# ===========================================================================

class TestInferSchemaSingle:
    """Merged list element inference and basic types."""

    def test_list_merges_all_elements(self):
        data = [{"id": 1, "name": "Alice"}, {"id": 2, "score": 99.5}]
        schema = _infer_schema_single(data)
        assert isinstance(schema, list)
        inner = schema[0]
        assert "id" in inner
        assert "name" in inner
        # "score" may be optional (absent in element 0)
        assert "score" in inner

    def test_list_single_element(self):
        data = [{"x": 1}]
        schema = _infer_schema_single(data)
        assert schema == [{"x": "int"}]

    def test_empty_list(self):
        assert _infer_schema_single([]) == []

    def test_dict(self):
        assert _infer_schema_single({"a": 1, "b": "hello"}) == {"a": "int", "b": "str"}

    def test_scalar_int(self):
        assert _infer_schema_single(42) == "int"

    def test_scalar_float(self):
        assert _infer_schema_single(3.14) == "float"

    def test_scalar_bool(self):
        assert _infer_schema_single(True) == "bool"

    def test_scalar_none(self):
        assert _infer_schema_single(None) == "NoneType"

    def test_nested_dict_in_list(self):
        data = [{"user": {"id": 1}}, {"user": {"id": 2, "role": "admin"}}]
        schema = _infer_schema_single(data)
        inner = schema[0]
        assert "user" in inner
        user_schema = inner["user"]
        assert "id" in user_schema
        # "role" may be optional
        assert "role" in user_schema

    def test_heterogeneous_list_widens_to_any(self):
        # A list with int and str elements → widened
        data = [1, "hello"]
        schema = _infer_schema_single(data)
        assert schema == ["any"]


# ===========================================================================
# 3. _merge_type and _merge_dict_schemas
# ===========================================================================

class TestMergeType:
    def test_identical_types_unchanged(self):
        assert _merge_type("int", "int") == "int"

    def test_nullable_widening_t1_none(self):
        assert _merge_type("NoneType", "str") == "str"

    def test_nullable_widening_t2_none(self):
        assert _merge_type("int", "NoneType") == "int"

    def test_both_none(self):
        assert _merge_type("NoneType", "NoneType") == "NoneType"

    def test_conflict_widens_to_any(self):
        assert _merge_type("int", "str") == "any"

    def test_dict_merge_adds_optional_fields(self):
        s1 = {"a": "int", "b": "str"}
        s2 = {"a": "int", "c": "bool"}
        merged = _merge_type(s1, s2)
        assert merged["a"] == "int"
        # "b" only in s1 → optional
        assert "?" in merged["b"] or (
            isinstance(merged["b"], dict) and merged["b"].get("__optional")
        )
        # "c" only in s2 → optional
        assert "?" in merged["c"] or (
            isinstance(merged["c"], dict) and merged["c"].get("__optional")
        )

    def test_list_merge(self):
        s1 = [{"id": "int"}]
        s2 = [{"id": "int", "name": "str"}]
        merged = _merge_type(s1, s2)
        assert isinstance(merged, list)
        assert "id" in merged[0]

    def test_empty_list_with_nonempty(self):
        assert _merge_type([], [{"x": "int"}]) == [{"x": "int"}]
        assert _merge_type([{"x": "int"}], []) == [{"x": "int"}]


class TestMergeDictSchemas:
    def test_common_fields_merged(self):
        s1 = {"x": "int", "y": "str"}
        s2 = {"x": "int", "z": "float"}
        merged = _merge_dict_schemas(s1, s2)
        assert merged["x"] == "int"

    def test_optional_marking_for_missing_fields(self):
        s1 = {"a": "int", "b": "str"}
        s2 = {"a": "int"}
        merged = _merge_dict_schemas(s1, s2)
        # "b" is in s1 only — should be wrapped as optional
        b_schema = merged["b"]
        is_optional = (
            (isinstance(b_schema, str) and b_schema.endswith("?"))
            or (isinstance(b_schema, dict) and b_schema.get("__optional"))
        )
        assert is_optional


class TestWrapOptional:
    def test_string_gets_question_mark(self):
        assert _wrap_optional("int") == "int?"

    def test_already_optional_string_unchanged(self):
        assert _wrap_optional("int?") == "int?"

    def test_dict_gets_optional_wrapper(self):
        inner = {"id": "int"}
        wrapped = _wrap_optional(inner)
        assert wrapped["__optional"] is True
        assert wrapped["__schema"] == inner

    def test_list_gets_optional_wrapper(self):
        inner = [{"id": "int"}]
        wrapped = _wrap_optional(inner)
        assert wrapped["__optional"] is True


# ===========================================================================
# 4. Per-endpoint accumulator
# ===========================================================================

class TestEndpointAccumulator:
    def test_single_observation(self):
        acc = _EndpointAccumulator("POST", "/users")
        acc.add_observation({"name": "str", "age": "int"}, {"id": "int"})
        assert acc.sample_count == 1
        assert acc.request_schema == {"name": "str", "age": "int"}
        assert acc.response_schema == {"id": "int"}
        assert acc.required_request_fields() == {"name", "age"}

    def test_two_identical_observations(self):
        acc = _EndpointAccumulator("POST", "/users")
        s = {"name": "str", "age": "int"}
        acc.add_observation(s, None)
        acc.add_observation(s, None)
        assert acc.sample_count == 2
        assert acc.required_request_fields() == {"name", "age"}

    def test_partial_fields_become_optional(self):
        acc = _EndpointAccumulator("POST", "/users")
        acc.add_observation({"name": "str", "age": "int"}, None)
        acc.add_observation({"name": "str"}, None)
        # "age" is absent in second sample → required_request_fields should NOT include it
        req = acc.required_request_fields()
        assert "name" in req
        assert "age" not in req

    def test_schema_merges_on_second_call(self):
        acc = _EndpointAccumulator("POST", "/items")
        acc.add_observation({"title": "str"}, {"id": "int"})
        acc.add_observation({"title": "str", "price": "float"}, {"id": "int", "slug": "str"})
        # "price" appeared only in sample 2 → should be in merged schema but optional-ish
        assert "title" in acc.request_schema
        assert "price" in acc.request_schema

    def test_no_request_schema_returns_empty_required(self):
        acc = _EndpointAccumulator("GET", "/items")
        acc.add_observation(None, {"items": "list"})
        assert acc.required_request_fields() == set()

    def test_non_dict_request_schema_returns_empty_required(self):
        acc = _EndpointAccumulator("POST", "/upload")
        acc.add_observation("str", None)
        assert acc.required_request_fields() == set()


# ===========================================================================
# 5. NetworkSniffer.get_accumulated_schema / get_all_accumulated_schemas
# ===========================================================================

class TestAccumulatorHelpers:
    def test_get_accumulated_schema_missing_endpoint(self):
        sniffer = _make_sniffer()
        assert sniffer.get_accumulated_schema("POST", "/nonexistent") is None

    def test_get_accumulated_schema_after_injection(self):
        sniffer = _make_sniffer()
        _inject_call(
            sniffer,
            method="POST",
            path="/orders",
            url="https://api.example.com/orders",
            post_data=json.dumps({"item": "book", "qty": 2}),
            response_body={"order_id": 42},
        )
        result = sniffer.get_accumulated_schema("POST", "/orders")
        assert result is not None
        assert result["sample_count"] == 1
        req = result["request_schema"]
        assert "item" in req
        assert "qty" in req
        resp = result["response_schema"]
        assert "order_id" in resp

    def test_get_all_accumulated_schemas_returns_all(self):
        sniffer = _make_sniffer()
        _inject_call(sniffer, method="GET", path="/a", url="https://api.example.com/a",
                     post_data=None, response_body={"x": 1})
        _inject_call(sniffer, method="POST", path="/b", url="https://api.example.com/b",
                     post_data=json.dumps({"y": 2}), response_body={"z": 3})
        schemas = sniffer.get_all_accumulated_schemas()
        assert "GET:/a" in schemas
        assert "POST:/b" in schemas

    def test_multi_sample_accumulation_via_injection(self):
        sniffer = _make_sniffer()
        # Two observations for same endpoint with different fields
        _inject_call(
            sniffer, method="POST", path="/tasks",
            url="https://api.example.com/tasks",
            post_data=json.dumps({"title": "T1", "priority": 1}),
            response_body={"id": 1},
        )
        _inject_call(
            sniffer, method="POST", path="/tasks",
            url="https://api.example.com/tasks",
            post_data=json.dumps({"title": "T2"}),
            response_body={"id": 2},
        )
        result = sniffer.get_accumulated_schema("POST", "/tasks")
        assert result["sample_count"] == 2
        # "title" in both → required
        assert "title" in result["required_request_fields"]
        # "priority" in only first → not required
        assert "priority" not in result["required_request_fields"]


# ===========================================================================
# 6. to_api_tools with accumulators (multi-sample required fields)
# ===========================================================================

class TestToApiToolsMultiSample:
    def test_required_fields_reflect_all_samples(self):
        sniffer = _make_sniffer()
        _inject_call(
            sniffer, method="POST", path="/signup",
            url="https://api.example.com/signup",
            post_data=json.dumps({"email": "a@b.com", "phone": "123"}),
            response_body={"user_id": 1},
        )
        _inject_call(
            sniffer, method="POST", path="/signup",
            url="https://api.example.com/signup",
            post_data=json.dumps({"email": "c@d.com"}),
            response_body={"user_id": 2},
        )
        tools = sniffer.to_api_tools()
        # First occurrence of POST:/signup dominates (seen set deduplication)
        assert len(tools) == 1
        required = tools[0]["parameters"]["required"]
        props = tools[0]["parameters"]["properties"]
        # "email" seen in all samples → required
        assert "email" in required
        # "phone" seen in only one sample → not required (optional)
        assert "phone" not in required
        # Both fields should be in properties though
        assert "email" in props
        assert "phone" in props

    def test_no_response_fields_in_params(self):
        sniffer = _make_sniffer()
        _inject_call(
            sniffer, method="POST", path="/login",
            url="https://api.example.com/login",
            post_data=json.dumps({"username": "u", "password": "p"}),
            response_body={"token": "abc", "expires": 3600},
        )
        tools = sniffer.to_api_tools()
        props = tools[0]["parameters"]["properties"]
        assert "token" not in props
        assert "expires" not in props


# ===========================================================================
# 7. _parse_post_data
# ===========================================================================

class TestParsePostData:
    def test_valid_json(self):
        assert _parse_post_data('{"a": 1}') == {"a": 1}

    def test_invalid_json_returns_none(self):
        assert _parse_post_data("not json") is None

    def test_none_returns_none(self):
        assert _parse_post_data(None) is None

    def test_empty_string_returns_none(self):
        assert _parse_post_data("") is None

    def test_json_array(self):
        assert _parse_post_data("[1,2,3]") == [1, 2, 3]


# ===========================================================================
# 8. Bounded deque (O(1) eviction)
# ===========================================================================

class TestBoundedDeque:
    def test_deque_respects_maxlen(self):
        sniffer = _make_sniffer(max_calls=3)
        for i in range(5):
            _inject_call(
                sniffer,
                url=f"https://api.example.com/item/{i}",
                path=f"/item/{i}",
                method="GET",
                post_data=None,
                response_body={"i": i},
            )
        assert len(sniffer.intercepted_calls) == 3

    def test_deque_is_iterable(self):
        sniffer = _make_sniffer()
        _inject_call(sniffer, method="GET", path="/x", url="https://api.example.com/x",
                     response_body={"v": 1})
        calls = list(sniffer.intercepted_calls)
        assert len(calls) == 1

    def test_get_endpoints_returns_list(self):
        sniffer = _make_sniffer()
        _inject_call(sniffer, method="GET", path="/y", url="https://api.example.com/y",
                     response_body={"v": 2})
        endpoints = sniffer.get_endpoints()
        assert isinstance(endpoints, list)
        assert len(endpoints) == 1

    def test_get_endpoints_redacts_raw_post_data(self):
        sniffer = _make_sniffer()
        _inject_call(
            sniffer,
            method="POST",
            path="/login",
            url="https://api.example.com/login",
            post_data=json.dumps({"username": "alice", "password": "secret-token"}),
            response_body={"ok": True},
        )

        endpoints = sniffer.get_endpoints()

        assert endpoints[0]["post_data"] == "[REDACTED]"
        assert "secret-token" not in json.dumps(endpoints)
        assert endpoints[0]["request_body_schema"] == {
            "username": "str",
            "password": "str",
        }


# ===========================================================================
# 9. merge_schemas public API
# ===========================================================================

class TestMergeSchemasPublicAPI:
    def test_merge_two_dicts(self):
        sniffer = _make_sniffer()
        s1 = {"a": "int", "b": "str"}
        s2 = {"a": "int", "c": "bool"}
        merged = sniffer.merge_schemas(s1, s2)
        assert "a" in merged
        assert "b" in merged
        assert "c" in merged

    def test_merge_scalars_conflict(self):
        sniffer = _make_sniffer()
        assert sniffer.merge_schemas("int", "str") == "any"

    def test_merge_same_type(self):
        sniffer = _make_sniffer()
        assert sniffer.merge_schemas("float", "float") == "float"


# ===========================================================================
# 10. Async _handle_request / _handle_response (smoke tests)
# ===========================================================================

class TestAsyncHandlers:
    """Verify the async paths don't regress under the new implementation."""

    def _make_fake_request(self, url, method, post_data=None, resource_type="xhr"):
        import urllib.parse as _up
        req = MagicMock()
        req.url = url
        req.method = method
        req.post_data = post_data
        req.resource_type = resource_type
        req.headers = {"Content-Type": "application/json"}
        req.path = _up.urlparse(url).path
        return req

    def _make_fake_response(self, url, method, body, status=200, resource_type="xhr"):
        resp = MagicMock()
        resp.url = url
        resp.status = status
        resp.headers = {"content-type": "application/json"}
        req_mock = MagicMock()
        req_mock.resource_type = resource_type
        req_mock.method = method
        resp.request = req_mock
        resp.json = AsyncMock(return_value=body)
        return resp

    def test_binary_post_body_does_not_crash_the_request_handler(self):
        """Playwright's ``request.post_data`` decodes the body as utf-8 with no
        error handling, so a BINARY POST body (protobuf / gzip / telemetry --
        common on heavy anti-bot pages) raises UnicodeDecodeError. The sniffer
        must treat that as "no textual body" and still record the request, not
        crash the handler (which dropped the request AND spammed the event loop
        with tracebacks)."""

        class _BinaryPostRequest:
            url = "https://api.example.com/telemetry"
            method = "POST"
            resource_type = "xhr"
            headers = {"Content-Type": "application/octet-stream"}
            path = "/telemetry"

            @property
            def post_data(self):
                raise UnicodeDecodeError("utf-8", b"\xb9", 0, 1, "invalid start byte")

        sniffer = _make_sniffer()
        _run_sync(sniffer._handle_request(_BinaryPostRequest()))  # must not raise
        assert len(sniffer.intercepted_calls) == 1
        call = sniffer.intercepted_calls[0]
        assert call["method"] == "POST"
        assert call["post_data"] is None
        assert call["request_body_schema"] is None

    def test_request_is_captured(self):
        sniffer = _make_sniffer()
        req = self._make_fake_request(
            "https://api.example.com/items",
            "POST",
            post_data='{"name":"widget"}',
        )
        _run_sync(sniffer._handle_request(req))
        assert len(sniffer.intercepted_calls) == 1
        assert sniffer.intercepted_calls[0]["method"] == "POST"
        assert sniffer.intercepted_calls[0]["post_data"] == "[REDACTED]"
        assert sniffer.intercepted_calls[0]["request_body_schema"] == {"name": "str"}

    def test_response_pairs_and_infers_schema(self):
        sniffer = _make_sniffer()
        url = "https://api.example.com/items"
        req = self._make_fake_request(url, "POST", post_data='{"name":"widget"}')
        _run_sync(sniffer._handle_request(req))

        resp = self._make_fake_response(url, "POST", {"id": 1, "name": "widget"})
        _run_sync(sniffer._handle_response(resp))

        call = sniffer.intercepted_calls[0]
        assert call["response"] is not None
        assert call["response"]["body_schema"] == {"id": "int", "name": "str"}

    def test_accumulator_updated_by_response(self):
        sniffer = _make_sniffer()
        url = "https://api.example.com/orders"
        req = self._make_fake_request(url, "POST", post_data='{"item":"book","qty":3}')
        _run_sync(sniffer._handle_request(req))

        resp = self._make_fake_response(url, "POST", {"order_id": 42})
        _run_sync(sniffer._handle_response(resp))

        acc_data = sniffer.get_accumulated_schema("POST", "/orders")
        assert acc_data is not None
        assert acc_data["sample_count"] == 1
        assert "item" in acc_data["request_schema"]
        assert "qty" in acc_data["request_schema"]
        assert "order_id" in acc_data["response_schema"]

    def test_non_json_response_does_not_crash(self):
        sniffer = _make_sniffer()
        url = "https://api.example.com/image.png"
        req = self._make_fake_request(url, "GET")
        _run_sync(sniffer._handle_request(req))

        resp = MagicMock()
        resp.url = url
        resp.status = 200
        resp.headers = {"content-type": "image/png"}
        req_mock = MagicMock()
        req_mock.resource_type = "xhr"
        req_mock.method = "GET"
        resp.request = req_mock

        _run_sync(sniffer._handle_response(resp))
        call = sniffer.intercepted_calls[0]
        assert call["response"]["body_schema"] == "non-json"

    def test_non_xhr_request_ignored(self):
        sniffer = _make_sniffer()
        req = self._make_fake_request(
            "https://example.com/image.png", "GET", resource_type="image"
        )
        _run_sync(sniffer._handle_request(req))
        assert len(sniffer.intercepted_calls) == 0


# ===========================================================================
# H3 compile_capabilities — Native Capability IR Emission
# ===========================================================================


class TestH3CompileCapabilities:
    """NetworkSniffer.compile_capabilities emits canonical WebCapability IR."""

    def test_h3_compile_capabilities_emits_observed_xhr_ir(self):
        """Basic: compile_capabilities returns list of capability dicts with correct source metadata."""
        sniffer = _make_sniffer()
        _inject_call(
            sniffer,
            url="https://api.example.com/users",
            path="/users",
            method="GET",
            response_body={"users": [{"id": 1, "name": "Alice"}]},
        )
        capabilities = sniffer.compile_capabilities(namespace="api.example.com")
        assert len(capabilities) >= 1
        cap = capabilities[0]
        assert cap["source_type"] == "observed_xhr"
        assert cap["namespace"] == "api.example.com"
        assert "id" in cap  # stable capability ID
        assert "input_schema" in cap
        assert "side_effect" in cap
        assert "confidence" in cap
        assert "verifier" in cap
        assert "redaction_policy" in cap
        assert "ir_version" in cap
        # Meta must include source_head
        meta = cap.get("meta", {})
        assert meta.get("source_head") == "H3"

    def test_h3_compile_capabilities_uses_accumulated_schema(self):
        """When accumulator has merged multi-sample request schemas, compile_capabilities uses them."""
        sniffer = _make_sniffer()
        # Two observations of the same endpoint with different request fields
        _inject_call(
            sniffer,
            url="https://api.example.com/items",
            path="/items",
            method="POST",
            post_data=json.dumps({"name": "Widget", "price": 9.99}),
            response_body={"id": 1},
        )
        _inject_call(
            sniffer,
            url="https://api.example.com/items",
            path="/items",
            method="POST",
            post_data=json.dumps({"name": "Gadget", "price": 19.99, "category": "electronics"}),
            response_body={"id": 2},
        )
        capabilities = sniffer.compile_capabilities(namespace="api.example.com")
        # Should have exactly one capability for POST /items (deduplicated by to_api_tools)
        post_caps = [c for c in capabilities if "items" in str(c.get("tool_name", ""))]
        assert len(post_caps) >= 1
        cap = post_caps[0]
        props = cap.get("input_schema", {}).get("properties", {})
        # "name" and "price" seen in both samples
        assert "name" in props
        assert "price" in props

    def test_h3_compile_capabilities_deterministic_identity(self):
        """Two calls with identical endpoints produce identical capability IDs."""
        sniffer = _make_sniffer()
        _inject_call(
            sniffer,
            url="https://api.example.com/status",
            path="/status",
            method="GET",
            response_body={"ok": True},
        )
        first = sniffer.compile_capabilities(namespace="api.example.com")
        second = sniffer.compile_capabilities(namespace="api.example.com")
        assert len(first) == len(second)
        for a, b in zip(first, second):
            assert a["id"] == b["id"], "Capability IDs must be deterministic"

    def test_h3_compile_capabilities_redacts_url_and_body_secrets(self):
        """URL query strings and secret-looking body fields must not leak into capability meta."""
        sniffer = _make_sniffer()
        _inject_call(
            sniffer,
            url="https://api.example.com/auth?api_key=SECRET123&token=BEARER456",
            path="/auth",
            method="POST",
            post_data=json.dumps({"password": "hunter2", "username": "admin"}),
            response_body={"session": "abc"},
        )
        capabilities = sniffer.compile_capabilities(namespace="api.example.com")
        assert len(capabilities) >= 1
        cap = capabilities[0]
        cap_str = json.dumps(cap)
        # Raw secrets must NOT appear
        assert "SECRET123" not in cap_str
        assert "BEARER456" not in cap_str
        assert "hunter2" not in cap_str
        # But password should be in redaction_policy sensitive fields
        sensitive = cap.get("redaction_policy", {}).get("sensitive_input_fields", [])
        assert "password" in sensitive

    def test_h3_compile_capabilities_empty_sniffer(self):
        """compile_capabilities on an empty sniffer returns empty list."""
        sniffer = _make_sniffer()
        capabilities = sniffer.compile_capabilities(namespace="example.com")
        assert capabilities == []

    def test_h3_compile_capabilities_custom_fallback_chain(self):
        """Custom fallback_chain is passed through to IR."""
        sniffer = _make_sniffer()
        _inject_call(
            sniffer,
            url="https://api.example.com/data",
            path="/data",
            method="GET",
            response_body={"value": 42},
        )
        chain = ["custom_fallback_1", "custom_fallback_2"]
        capabilities = sniffer.compile_capabilities(
            namespace="api.example.com",
            fallback_chain=chain,
        )
        assert len(capabilities) >= 1
        assert capabilities[0]["fallback_chain"] == chain
