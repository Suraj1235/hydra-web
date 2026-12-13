import contextlib
import asyncio
import json
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace

from hydra_aci.mcp_http_server import create_mcp_http_server


class FakeEngine:
    def __init__(self, messages, events=None, protocol_version="2025-11-25"):
        self.messages = messages
        self.events = list(events or [])
        self.protocol_version = protocol_version
        self.requests = []
        self.closed = False

    async def process_request(self, request):
        self.requests.append(request)
        if callable(self.messages):
            return self.messages(request)
        return self.messages

    async def shutdown(self):
        self.closed = True

    def poll_tool_catalog_events(self, after_revision=0):
        return [
            event
            for event in self.events
            if getattr(event, "revision", 0) > after_revision
        ]


@contextlib.contextmanager
def running_server(engine=None, *, engine_factory=None):
    server = create_mcp_http_server(
        ("127.0.0.1", 0),
        engine=engine,
        engine_factory=engine_factory,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/mcp", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def post_json(url, payload, headers=None):
    request_headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    request_headers.update(headers or {})
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers=request_headers,
    )
    return urllib.request.urlopen(request, timeout=5)


def delete_session(url, session_id):
    request = urllib.request.Request(
        url,
        method="DELETE",
        headers={"Mcp-Session-Id": session_id},
    )
    return urllib.request.urlopen(request, timeout=5)


def get_sse(url, headers=None):
    request_headers = {"Accept": "text/event-stream"}
    request_headers.update(headers or {})
    request = urllib.request.Request(
        url,
        method="GET",
        headers=request_headers,
    )
    return urllib.request.urlopen(request, timeout=5)


def sse_messages(body):
    events = []
    current = {}
    for line in body.splitlines():
        if not line:
            if current:
                events.append(current)
                current = {}
            continue
        field, _, value = line.partition(":")
        current.setdefault(field, "")
        current[field] += value.lstrip()
    if current:
        events.append(current)
    return events


def read_sse_event(response):
    lines = []
    while True:
        line = response.readline().decode("utf-8")
        if line == "":
            break
        if line in {"\n", "\r\n"}:
            break
        lines.append(line.rstrip("\r\n"))
    current = {}
    for line in lines:
        field, _, value = line.partition(":")
        current.setdefault(field, "")
        current[field] += value.lstrip()
    return current


def test_mcp_http_post_dispatches_jsonrpc_to_realtime_engine():
    engine = FakeEngine(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "project-hydra-mcp"},
                },
            }
        ]
    )

    with running_server(engine) as (url, _server):
        response = post_json(
            url,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        payload = json.loads(response.read().decode("utf-8"))

    assert response.status == 200
    assert response.headers["Content-Type"].startswith("application/json")
    assert payload["result"]["serverInfo"]["name"] == "project-hydra-mcp"
    assert engine.requests == [{"jsonrpc": "2.0", "id": 1, "method": "initialize"}]
    assert engine.closed is True


def test_mcp_http_initialize_returns_protocol_version_header():
    engine = FakeEngine(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "protocolVersion": "2025-03-26",
                    "serverInfo": {"name": "project-hydra-mcp"},
                },
            }
        ],
        protocol_version="2025-03-26",
    )

    with running_server(engine) as (url, _server):
        response = post_json(
            url,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            },
        )
        response.read()

    assert response.headers.get("MCP-Protocol-Version") == "2025-03-26"


def test_mcp_http_notifications_return_accepted_without_body():
    engine = FakeEngine([])

    with running_server(engine) as (url, _server):
        response = post_json(
            url,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        body = response.read()

    assert response.status == 202
    assert body == b""
    assert engine.requests == [
        {"jsonrpc": "2.0", "method": "notifications/initialized"}
    ]


def test_mcp_http_uses_sse_for_ordered_response_and_notification_messages():
    engine = FakeEngine(
        [
            {"jsonrpc": "2.0", "id": 4, "result": {"isError": False}},
            {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"},
        ]
    )

    with running_server(engine) as (url, _server):
        response = post_json(
            url,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "navigate", "arguments": {"target": "http://x"}},
            },
        )
        body = response.read().decode("utf-8")

    assert response.status == 200
    assert response.headers["Content-Type"].startswith("text/event-stream")
    events = [
        json.loads(line.removeprefix("data: "))
        for line in body.splitlines()
        if line.startswith("data: ")
    ]
    assert events == [
        {"jsonrpc": "2.0", "id": 4, "result": {"isError": False}},
        {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"},
    ]


def test_mcp_http_streams_progress_event_before_final_result():
    class StreamingEngine:
        protocol_version = "2025-11-25"

        def __init__(self):
            self.progress_yielded = threading.Event()
            self.release = threading.Event()
            self.closed = False

        async def process_request(self, _request):
            raise AssertionError("HTTP SSE should use process_request_stream")

        async def process_request_stream(self, _request):
            self.progress_yielded.set()
            yield {
                "jsonrpc": "2.0",
                "method": "notifications/progress",
                "params": {
                    "progressToken": "progress-token-1",
                    "progress": 1,
                    "total": 100,
                },
            }
            while not self.release.is_set():
                await asyncio.sleep(0.01)
            yield {"jsonrpc": "2.0", "id": 5, "result": {"ok": True}}

        async def shutdown(self):
            self.closed = True

    engine = StreamingEngine()

    with running_server(engine) as (url, _server):
        request = urllib.request.Request(
            url,
            data=json.dumps(
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call"}
            ).encode("utf-8"),
            method="POST",
            headers={
                "Accept": "text/event-stream",
                "Content-Type": "application/json",
            },
        )
        response = urllib.request.urlopen(request, timeout=5)
        first_event = read_sse_event(response)
        assert engine.progress_yielded.is_set()

        engine.release.set()
        remainder = response.read().decode("utf-8")

    assert response.status == 200
    assert response.headers["Content-Type"].startswith("text/event-stream")
    assert json.loads(first_event["data"]) == {
        "jsonrpc": "2.0",
        "method": "notifications/progress",
        "params": {
            "progressToken": "progress-token-1",
            "progress": 1,
            "total": 100,
        },
    }
    assert json.loads(
        [
            line.removeprefix("data: ")
            for line in remainder.splitlines()
            if line.startswith("data: ")
        ][0]
    ) == {"jsonrpc": "2.0", "id": 5, "result": {"ok": True}}
    assert engine.closed is True


def test_mcp_http_rejects_non_loopback_origin_by_default():
    engine = FakeEngine(
        [{"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}]
    )

    with running_server(engine) as (url, _server):
        try:
            post_json(
                url,
                {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                headers={"Origin": "https://evil.example"},
            )
        except urllib.error.HTTPError as exc:
            status = exc.code
        else:
            status = 200

    assert status == 403
    assert engine.requests == []


def test_mcp_http_get_requires_session_id_for_managed_sse_stream():
    with running_server(engine_factory=lambda: FakeEngine([])) as (url, _server):
        try:
            get_sse(url)
        except urllib.error.HTTPError as exc:
            status = exc.code
        else:
            status = 200

    assert status == 400


def test_mcp_http_get_rejects_unknown_session_id_for_sse_stream():
    with running_server(engine_factory=lambda: FakeEngine([])) as (url, _server):
        try:
            get_sse(url, headers={"Mcp-Session-Id": "missing-session"})
        except urllib.error.HTTPError as exc:
            status = exc.code
        else:
            status = 200

    assert status == 404


def test_mcp_http_get_streams_catalog_events_for_session():
    created = []

    def factory():
        engine = FakeEngine(
            lambda request: [
                {
                    "jsonrpc": "2.0",
                    "id": request.get("id"),
                    "result": {"method": request.get("method")},
                }
            ],
            events=[
                SimpleNamespace(
                    revision=1,
                    method="notifications/tools/list_changed",
                ),
                SimpleNamespace(
                    revision=2,
                    method="notifications/tools/list_changed",
                ),
            ],
        )
        created.append(engine)
        return engine

    with running_server(engine_factory=factory) as (url, _server):
        initialize = post_json(
            url,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        initialize.read()
        session_id = initialize.headers.get("Mcp-Session-Id")

        response = get_sse(
            url,
            headers={
                "Mcp-Session-Id": session_id,
                "Last-Event-ID": "catalog:1",
            },
        )
        body = response.read().decode("utf-8")

    assert response.status == 200
    assert response.headers["Content-Type"].startswith("text/event-stream")
    events = sse_messages(body)
    assert events == [
        {
            "id": "catalog:2",
            "event": "message",
            "data": json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/tools/list_changed",
                },
                separators=(",", ":"),
            ),
        }
    ]
    assert created[0].closed is True


def test_mcp_http_initialize_returns_session_id_and_routes_followup_requests():
    created = []

    def factory():
        label = f"engine-{len(created) + 1}"
        engine = FakeEngine(
            lambda request, label=label: [
                {
                    "jsonrpc": "2.0",
                    "id": request.get("id"),
                    "result": {"engine": label, "method": request.get("method")},
                }
            ]
        )
        created.append(engine)
        return engine

    with running_server(engine_factory=factory) as (url, _server):
        first = post_json(
            url,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        first_payload = json.loads(first.read().decode("utf-8"))
        first_session = first.headers.get("Mcp-Session-Id")

        followup = post_json(
            url,
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            headers={"Mcp-Session-Id": first_session},
        )
        followup_payload = json.loads(followup.read().decode("utf-8"))

        second = post_json(
            url,
            {"jsonrpc": "2.0", "id": 3, "method": "initialize"},
        )
        second_payload = json.loads(second.read().decode("utf-8"))
        second_session = second.headers.get("Mcp-Session-Id")

    assert first_session
    assert second_session
    assert second_session != first_session
    assert first_payload["result"]["engine"] == "engine-1"
    assert followup_payload["result"]["engine"] == "engine-1"
    assert second_payload["result"]["engine"] == "engine-2"
    assert [request["method"] for request in created[0].requests] == [
        "initialize",
        "ping",
    ]
    assert [request["method"] for request in created[1].requests] == ["initialize"]
    assert all(engine.closed for engine in created)


def test_mcp_http_managed_sessions_share_one_async_loop_runner():
    with running_server(engine_factory=lambda: FakeEngine([])) as (url, server):
        first = post_json(
            url,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        first.read()
        first_session = first.headers.get("Mcp-Session-Id")

        second = post_json(
            url,
            {"jsonrpc": "2.0", "id": 2, "method": "initialize"},
        )
        second.read()
        second_session = second.headers.get("Mcp-Session-Id")

        first_runtime = server.runtime_for_session_id(first_session)
        second_runtime = server.runtime_for_session_id(second_session)

    assert first_runtime is not None
    assert second_runtime is not None
    assert first_runtime is not second_runtime
    assert first_runtime._loop_runner is second_runtime._loop_runner


def test_mcp_http_rejects_unsupported_protocol_version_header_for_session():
    created = []

    def factory():
        engine = FakeEngine(
            lambda request: [
                {
                    "jsonrpc": "2.0",
                    "id": request.get("id"),
                    "result": {"method": request.get("method")},
                }
            ]
        )
        created.append(engine)
        return engine

    with running_server(engine_factory=factory) as (url, _server):
        initialize = post_json(
            url,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        initialize.read()
        session_id = initialize.headers.get("Mcp-Session-Id")

        try:
            post_json(
                url,
                {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                headers={
                    "Mcp-Session-Id": session_id,
                    "MCP-Protocol-Version": "2099-01-01",
                },
            )
        except urllib.error.HTTPError as exc:
            status = exc.code
        else:
            status = 200

    assert status == 400
    assert [request["method"] for request in created[0].requests] == ["initialize"]


def test_mcp_http_rejects_unknown_session_id_without_creating_runtime():
    created = []

    def factory():
        engine = FakeEngine([{"jsonrpc": "2.0", "id": 1, "result": {}}])
        created.append(engine)
        return engine

    with running_server(engine_factory=factory) as (url, _server):
        try:
            post_json(
                url,
                {"jsonrpc": "2.0", "id": 10, "method": "ping"},
                headers={"Mcp-Session-Id": "missing-session"},
            )
        except urllib.error.HTTPError as exc:
            status = exc.code
        else:
            status = 200

    assert status == 404
    assert created == []


def test_mcp_http_delete_closes_session_runtime_and_removes_session():
    created = []

    def factory():
        engine = FakeEngine(
            lambda request: [
                {"jsonrpc": "2.0", "id": request.get("id"), "result": {"ok": True}}
            ]
        )
        created.append(engine)
        return engine

    with running_server(engine_factory=factory) as (url, _server):
        initialize = post_json(
            url,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        initialize.read()
        session_id = initialize.headers.get("Mcp-Session-Id")

        delete = delete_session(url, session_id)
        delete_body = delete.read()

        try:
            post_json(
                url,
                {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                headers={"Mcp-Session-Id": session_id},
            )
        except urllib.error.HTTPError as exc:
            after_delete_status = exc.code
        else:
            after_delete_status = 200

    assert delete.status == 202
    assert delete_body == b""
    assert created[0].closed is True
    assert after_delete_status == 404
