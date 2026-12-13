"""Task 0 regression: ``KnowledgeArchive._merge_jit_tools_with_existing``
does not preserve a stale executable URL when a same-named incoming tool is
url-less AND semantically different from the previously-archived,
url-bearing tool. The stale url is only preserved when the name is genuinely
absent from this mount's incoming list (path-independence), or when the
incoming/existing tools are semantically equivalent.
"""
from __future__ import annotations

import uuid

import pytest

from hydra_aci.heads.head8_archive import KnowledgeArchive


@pytest.fixture
def archive(tmp_path):
    db_path = tmp_path / f"h8_merge_{uuid.uuid4().hex}.db"
    return KnowledgeArchive(db_path=str(db_path))


def _seed(archive: KnowledgeArchive, domain: str, tools: list) -> None:
    archive.save_profile(domain, "hash_v1", {}, tools, [])


def test_urlless_semantically_different_incoming_tool_drops_stale_url(archive):
    """Same name, but the incoming tool describes a DIFFERENT capability
    (different method + input schema + description) with no url -- the
    stale url-bearing entry must NOT survive under this name."""
    domain = "example.com"
    _seed(
        archive,
        domain,
        [
            {
                "name": "get_item",
                "description": "Fetch a single item by id",
                "method": "GET",
                "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}},
                "meta": {"url": "https://example.com/api/items/{id}"},
            }
        ],
    )
    incoming = [
        {
            "name": "get_item",
            "description": "Submit a new item creation form",
            "method": "POST",
            "input_schema": {"type": "object", "properties": {"payload": {"type": "string"}}},
            "meta": {},
        }
    ]

    merged = archive._merge_jit_tools_with_existing(domain, "default", incoming)

    assert len(merged) == 1
    result = merged[0]
    assert result["name"] == "get_item"
    assert not (result.get("meta") or {}).get("url"), (
        "the stale executable url must not survive under a semantically "
        "different, url-less incoming tool of the same name"
    )
    assert result["description"] == "Submit a new item creation form"


def test_urlless_semantically_equivalent_incoming_tool_keeps_stale_url(archive):
    """Same name, and the incoming tool is the SAME capability (identical
    method/input_schema/description) that merely lost its url binding this
    mount -- the previously-archived executable url is preserved."""
    domain = "example.com"
    _seed(
        archive,
        domain,
        [
            {
                "name": "get_item",
                "description": "Fetch a single item by id",
                "method": "GET",
                "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}},
                "meta": {"url": "https://example.com/api/items/{id}"},
            }
        ],
    )
    incoming = [
        {
            "name": "get_item",
            "description": "Fetch a single item by id",
            "method": "GET",
            "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}},
            "meta": {},
        }
    ]

    merged = archive._merge_jit_tools_with_existing(domain, "default", incoming)

    assert len(merged) == 1
    result = merged[0]
    assert (result.get("meta") or {}).get("url") == "https://example.com/api/items/{id}"


def test_name_genuinely_absent_from_incoming_keeps_existing_tool(archive):
    """Path-independence: a name simply omitted from this mount's incoming
    list (never mentioned at all, not merely url-less) keeps the existing
    url-bearing entry."""
    domain = "example.com"
    _seed(
        archive,
        domain,
        [
            {
                "name": "get_item",
                "description": "Fetch a single item by id",
                "method": "GET",
                "input_schema": {},
                "meta": {"url": "https://example.com/api/items/{id}"},
            }
        ],
    )
    incoming = [
        {
            "name": "other_tool",
            "description": "Unrelated tool from a different path",
            "method": "GET",
            "input_schema": {},
            "meta": {"url": "https://example.com/api/other"},
        }
    ]

    merged = archive._merge_jit_tools_with_existing(domain, "default", incoming)

    names = {t["name"]: t for t in merged}
    assert "get_item" in names
    assert names["get_item"].get("meta", {}).get("url") == "https://example.com/api/items/{id}"
    assert "other_tool" in names


def test_incoming_url_bearing_tool_always_wins(archive):
    """A genuine refresh: the incoming tool itself carries a url -- it wins
    regardless of semantic equivalence."""
    domain = "example.com"
    _seed(
        archive,
        domain,
        [
            {
                "name": "get_item",
                "description": "Fetch a single item by id",
                "method": "GET",
                "input_schema": {},
                "meta": {"url": "https://example.com/api/v1/items/{id}"},
            }
        ],
    )
    incoming = [
        {
            "name": "get_item",
            "description": "Fetch a single item by id (v2)",
            "method": "GET",
            "input_schema": {},
            "meta": {"url": "https://example.com/api/v2/items/{id}"},
        }
    ]

    merged = archive._merge_jit_tools_with_existing(domain, "default", incoming)

    assert merged[0]["meta"]["url"] == "https://example.com/api/v2/items/{id}"
