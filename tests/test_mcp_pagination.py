"""Task 11: MCP cursor pagination for tools/list and resources/list.

``RealtimeMCPEngine._paginate`` (plus the ``_encode_cursor``/``_decode_cursor``
helpers in ``hydra_aci.mcp_engine``) now does real bounded-page-size cursor
pagination. The engine's ``page_size`` attribute defaults to
``_DEFAULT_PAGE_SIZE`` -- high enough that today's catalogs fit on a single
page with no ``nextCursor``, so existing single-page callers keep seeing
identical behavior; only truly truncated results emit a cursor.
"""

import pytest

from hydra_aci.mcp_engine import RealtimeMCPEngine, _decode_cursor, _encode_cursor


def test_cursor_round_trips_through_encode_and_decode():
    """The cursor codec round-trips an offset through the opaque token."""
    cursor = _encode_cursor(7)
    assert isinstance(cursor, str)
    assert _decode_cursor(cursor) == 7


def test_unknown_or_malformed_cursor_decodes_to_zero_offset():
    assert _decode_cursor(None) == 0
    assert _decode_cursor("") == 0
    assert _decode_cursor("not-a-real-cursor") == 0


def test_paginate_returns_full_list_when_under_default_page_size():
    """Catalogs smaller than the default page size are returned as a single
    unpaginated page with no ``nextCursor`` -- preserving today's tools/list
    and resources/list behavior for existing callers that never send a
    cursor and expect the full catalog back."""
    engine = RealtimeMCPEngine()
    items = [{"name": f"tool-{i}"} for i in range(12)]

    page, next_cursor = engine._paginate(items, cursor=None)

    assert page == items
    assert next_cursor is None


def test_paginate_bounds_page_size_and_returns_a_next_cursor():
    engine = RealtimeMCPEngine()
    items = [{"name": f"tool-{i}"} for i in range(25)]

    page, next_cursor = engine._paginate(items, cursor=None, page_size=10)

    assert len(page) == 10
    assert page[0]["name"] == "tool-0"
    assert next_cursor is not None

    page2, next_cursor2 = engine._paginate(items, cursor=next_cursor, page_size=10)
    assert len(page2) == 10
    assert page2[0]["name"] == "tool-10"
    assert next_cursor2 is not None

    page3, next_cursor3 = engine._paginate(items, cursor=next_cursor2, page_size=10)
    assert len(page3) == 5
    assert next_cursor3 is None


@pytest.mark.asyncio
async def test_tools_list_honors_cursor_param_and_emits_next_cursor():
    engine = RealtimeMCPEngine()
    # Shrink the page size so the static catalog (well under the real
    # _DEFAULT_PAGE_SIZE) still exercises a genuine multi-page walk.
    engine.page_size = 5
    first = await engine.process_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"cursor": None}}
    )
    result = first[0]["result"]
    assert "nextCursor" in result
    assert len(result["tools"]) < len(engine.static_tools())

    second = await engine.process_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list",
            "params": {"cursor": result["nextCursor"]},
        }
    )
    second_tools = second[0]["result"]["tools"]
    assert second_tools[0]["name"] != result["tools"][0]["name"]


@pytest.mark.asyncio
async def test_resources_list_pagination_preserves_stable_ordering():
    """Two full paginated walks (regardless of page size) must produce the
    same overall ordering of resource URIs -- pagination must not reorder or
    duplicate/drop entries relative to the un-paginated list."""
    engine = RealtimeMCPEngine()
    # Compute the true full/unpaginated ordering directly, then shrink the
    # page size so the walk below is forced through multiple real pages.
    full_uris = [resource["uri"] for resource in engine.list_current_resources()]
    engine.page_size = 1

    collected = []
    cursor = None
    for _ in range(50):
        response = await engine.process_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "resources/list",
                "params": {"cursor": cursor} if cursor else {},
            }
        )
        result = response[0]["result"]
        collected.extend(resource["uri"] for resource in result["resources"])
        cursor = result.get("nextCursor")
        if not cursor:
            break

    assert collected == full_uris
