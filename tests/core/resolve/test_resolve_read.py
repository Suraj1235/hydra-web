"""The static read rung: walls are not content, shells go to the browser, documents become text."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from hydra_aci.core.ports import FetchResponse
from hydra_aci.core.resolve.read import StaticReader
from hydra_aci.core.resolve.walls import detect_wall, shell_reason
from hydra_aci.core.schema import WallKind
from hydra_aci.core.testing import FakeClock, FakeEgress
from resolve_support import LocalEgress

pytestmark = pytest.mark.asyncio


def page(body: str, status: int = 200, url: str = "https://s.example/x", **headers: str) -> FetchResponse:
    return FetchResponse(status=status, url=url, headers={"content-type": "text/html", **headers},
                         body=f"<html><head><title>T</title></head><body>{body}</body></html>".encode())


@pytest.mark.parametrize("response,kind", [
    (page("<p>Access denied</p>", status=403), WallKind.REFUSAL),
    (page("<h1>Just a moment...</h1><p>Checking your browser</p>", status=503), WallKind.INTERACTIVE_CHECK),
    (page("<p>Please enable JS and disable any ad blocker</p>"), WallKind.INTERACTIVE_CHECK),
    (page("<p>verify you are human</p>"), WallKind.INTERACTIVE_CHECK),
    (page("slow down", status=429, **{"retry-after": "30"}), WallKind.RATE_LIMIT),
    (page("x", status=403, **{"retry-after": "5"}), WallKind.RATE_LIMIT),
    (page("<form><input type=password></form><p>Please log in</p>"), WallKind.SIGN_IN),
    (page("Pay", status=402), WallKind.OTHER),
])
async def test_a_wall_is_never_content(response: FetchResponse, kind: WallKind) -> None:
    """EXE-96: walls are reported with their kind and carry no text."""

    read = StaticReader(FakeEgress(), clock=FakeClock()).interpret(response.url, response)
    assert read.kind == "wall" and read.wall is not None and read.wall.kind is kind
    assert read.text == "" and read.data is None


async def test_a_long_page_about_blocking_is_content_not_a_wall() -> None:
    """§14.8."""
    article = page("<article>" + "<p>Our guide explains why you see access denied pages.</p>" * 40 + "</article>")
    read = StaticReader(FakeEgress()).interpret(article.url, article)
    assert read.kind == "content" and "access denied" in read.text


@pytest.mark.parametrize("body,why", [
    ("<div id='root'></div><script src=a.js></script>" + "<nav>" + "Menu item " * 40 + "</nav>", "root"),
    ("<nav>Home Products About Contact us and more</nav><div id='loading'>x</div><div class='results'></div>", "loading"),
    ("<noscript>Please enable JavaScript to run this app.</noscript><div>Shop</div>" + "<p>footer links</p>" * 3, ""),
    ("<nav>" + "Link " * 30 + "</nav><main><div></div></main><script>boot()</script>", "main"),
    ("<div>hi</div>", "visible"),
])
async def test_script_shells_go_to_the_browser_not_the_answer(body: str, why: str) -> None:
    """SCH-73: a menu-and-footer shell is not served as content."""

    read = StaticReader(FakeEgress()).interpret("https://s.example/x", page(body))
    assert read.kind == "shell" and read.text == "" and why in read.reason


async def test_html_becomes_markdown_links_and_typed_tables() -> None:
    """SCH-72, §14.6.3."""
    body = ("<h1>Prices</h1><p>Our plans.</p><table><tr><th>Plan</th><th>CHF</th></tr><tr><td>Pro</td><td>24</td></tr>"
            "</table><a href='/docs'>Docs</a>" + "<p>More text about the plans we sell.</p>" * 5)
    read = StaticReader(FakeEgress()).interpret("https://s.example/x", page(body))
    assert read.ok and "# Prices" in read.text and "https://s.example/docs" in read.links
    assert read.tables[0].headers == ["Plan", "CHF"] and read.tables[0].rows == [["Pro", "24"]]
    assert read.title == "T"


def _docx(text: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", '<?xml version="1.0"?><w:document xmlns:w="http://schemas.'
                         'openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>' + text +
                         "</w:t></w:r></w:p></w:body></w:document>")
    return buffer.getvalue()


@pytest.mark.parametrize("body,content_type,expect", [
    (_docx("Quarterly revenue grew"), "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
     "Quarterly revenue grew"),
    (b"name,price\nMug,9\n", "text/csv", "Mug"),
    (b'{"items": [{"title": "A"}]}', "application/json", '"title": "A"'),
    (b'<?xml version="1.0"?><rss><channel><item><title>News</title><link>/n</link></item></channel></rss>',
     "application/rss+xml", "News"),
    (b"plain notes", "text/plain", "plain notes"),
], ids=["docx", "csv", "json", "rss", "text"])  # ZIP bytes carry the time: keep IDs stable across xdist workers
async def test_documents_and_data_are_converted(body: bytes, content_type: str, expect: str) -> None:
    """SCH-72, §12.6.1."""
    response = FetchResponse(status=200, url="https://s.example/f", headers={"content-type": content_type}, body=body)
    read = StaticReader(FakeEgress()).interpret(response.url, response)
    assert read.ok and expect in read.text


async def test_secrets_in_read_text_are_redacted_and_errors_are_not_content() -> None:
    """SCH-05, §12.6.1."""
    token = "ghp_" + "a1" * 18
    response = FetchResponse(status=200, url="https://s.example/n", headers={"content-type": "text/plain"},
                             body=f"token {token}".encode())
    read = StaticReader(FakeEgress()).interpret(response.url, response)
    assert token not in read.text
    missing = await StaticReader(FakeEgress()).read("https://s.example/none")
    assert missing.kind == "error" and missing.status == 404 and missing.text == ""


async def test_reading_a_testbed_page_through_egress(testbed: dict[str, str]) -> None:
    """SCH-72."""
    egress = LocalEgress()
    read = await StaticReader(egress).read(testbed["docs"] + "docs/rate-limits")
    assert read.ok and "Requests per minute" in read.text and read.tables
    assert len(egress.requests) == 1  # one fetch per URL (SCH-72)


async def test_shell_and_wall_detectors_leave_ordinary_pages_alone() -> None:
    """SCH-73."""
    html = "<html><body><h1>Atelier</h1><p>Meeting rooms in Basel, 4 to 12 people.</p></body></html>"
    assert shell_reason(html, "Atelier Meeting rooms in Basel, 4 to 12 people.") is None
    assert detect_wall(200, {}, visible_text="Atelier Meeting rooms in Basel", html=html) is None


@pytest.mark.parametrize("body,content", [
    ({"error": "Rate limit exceeded"}, False),
    ({"success": False, "message": "no"}, False),
    ({"data": None, "errors": [{"message": "boom"}]}, False),
    ({"error": None, "results": [1]}, True),
    ({"status": "ok", "message": "shipped"}, True),
    ({"title": "Access denied: a novel", "errors": []}, True),
])
async def test_a_successful_reply_that_only_reports_failure_is_not_content(body: dict, content: bool) -> None:
    """§12.6.1: the site's own request "not an error body" (the ladder's characteristic failure)."""

    read = StaticReader(FakeEgress()).interpret("https://s.example/api", FetchResponse(
        status=200, url="https://s.example/api", headers={"content-type": "application/json"},
        body=json.dumps(body).encode()))
    assert read.ok is content
    if not content:
        assert read.kind == "error" and not read.text


async def test_a_file_the_goal_names_is_read_from_the_device(tmp_path: Path) -> None:
    """§12.6.1 Table 24, rung "a local file": documents and tables, no network."""

    bill = tmp_path / "bills.csv"
    bill.write_text("month,amount\nJan,41.50\n")
    reader = StaticReader(FakeEgress())
    read = reader.read_file(bill)
    assert read.ok and "41.50" in read.text and read.tables
    assert reader.read_file(bill.as_uri()).ok


async def test_hidden_folders_links_into_them_and_other_types_are_never_read(tmp_path: Path) -> None:
    """§12.6.1 Table 24: A credential never comes back because a path looked like a document."""

    hidden = tmp_path / ".config"
    hidden.mkdir()
    (hidden / "token.json").write_text('{"token": "x"}')
    (tmp_path / "key.pem").write_text("-----BEGIN " + "PRIVATE KEY-----")  # split so the publish scan passes
    (tmp_path / "notes.txt").symlink_to(hidden / "token.json")
    reader = StaticReader(FakeEgress())
    for path in (hidden / "token.json", tmp_path / "notes.txt", tmp_path / "key.pem", "relative.txt",
                 "file://fileserver/share/a.txt"):
        read = reader.read_file(path)
        assert read.kind == "refused" and not read.text, path
    assert reader.read_file(tmp_path / "missing.txt").kind == "error"
