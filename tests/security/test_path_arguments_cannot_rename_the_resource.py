"""A path argument fills one segment; it never changes which resource is named.

``item_id='..'`` on ``DELETE /projects/p1/items/{item_id}`` was sent as
``DELETE /projects/p1``: percent-encoding leaves dots alone and the URL is
normalized before the request goes out.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hydra_aci.action_executor import ActionExecutor

from .loopback import loopback_policy, recorder


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value", ["", ".", "..", "a/b", "../p2", "a\\b", "x\r\nHost: evil", "x\x00", "x\x7f", None]
)
@pytest.mark.parametrize("template", ["/items/{item_id}", "/items/:item_id"])
async def test_an_unsafe_path_value_is_refused_before_anything_is_sent(
    value: str | None, template: str
) -> None:
    arguments = {} if value is None else {"item_id": value}
    with recorder() as server:
        executor = ActionExecutor(SimpleNamespace(config=None, egress_policy=loopback_policy()))
        result = await executor._api_call(
            {
                "method": "DELETE",
                "url": f"http://api.test:{server.port}/projects/p1{template}",
                "path_params": ["item_id"],
            },
            arguments,
            session_id="s",
        )
        await executor.close()

    assert result["success"] is False
    assert result["error"]["code"] == "unsafe_path_argument"
    # Refused before any approval question, too: there is nothing valid to approve.
    assert "status" not in result
    assert server.requests == []


@pytest.mark.asyncio
async def test_ordinary_path_values_are_encoded_into_one_segment() -> None:
    with recorder() as server:
        executor = ActionExecutor(SimpleNamespace(config=None, egress_policy=loopback_policy()))
        for value in ("42", "a b", "v1.2", "..x", "%2e%2e", 7):
            await executor._api_call(
                {
                    "method": "GET",
                    "url": f"http://api.test:{server.port}/items/{{item_id}}",
                    "path_params": ["item_id"],
                },
                {"item_id": value},
                session_id="s",
            )
        await executor.close()

    assert [r["path"] for r in server.requests] == [
        "/items/42",
        "/items/a%20b",
        "/items/v1.2",
        "/items/..x",
        "/items/%252e%252e",
        "/items/7",
    ]


@pytest.mark.asyncio
async def test_a_declared_parameter_absent_from_the_template_is_ignored() -> None:
    with recorder() as server:
        executor = ActionExecutor(SimpleNamespace(config=None, egress_policy=loopback_policy()))
        result = await executor._api_call(
            {"method": "GET", "url": f"http://api.test:{server.port}/items", "path_params": ["item_id"]},
            {},
            session_id="s",
        )
        await executor.close()

    assert result["success"] is True
    assert server.requests[0]["path"] == "/items"
