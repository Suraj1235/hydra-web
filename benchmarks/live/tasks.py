"""The fixed live-web tasks (task 17): public pages that robots.txt leaves open, read only.

Each checker derives the right answer when it runs, from the site's own API where
robots.txt allows one and otherwise by its own parsing of the page with the
standard library. No checker uses hydra_aci, and none holds a copied answer.
"""

from __future__ import annotations

import html
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urljoin

Get = Callable[[str], str]

BOOKS = "https://books.toscrape.com/"
TRAVEL = BOOKS + "catalogue/category/books/travel_2/index.html"
QUOTES = "https://quotes.toscrape.com/"
PEPS = "https://peps.python.org/"


@dataclass(frozen=True)
class Task:
    id: str
    url: str
    goal: str
    expect: Callable[[Get], object]  # a value, or with ``collect`` a list of records
    collect: bool = False


def _text(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def _find(pattern: str, page: str) -> str:
    found = re.search(pattern, page, re.S)
    if not found:
        raise LookupError(f"the checker found nothing for {pattern!r}")
    return _text(found[1])


def _book(title: str, pattern: str) -> Callable[[Get], str]:
    def expect(get: Get) -> str:
        link = _find(rf'<h3><a href="([^"]+)" title="{re.escape(title)}"', get(BOOKS))
        return _find(pattern, get(urljoin(BOOKS, link)))

    return expect


def _travel(get: Get) -> list[dict[str, str]]:
    found = re.findall(r'<h3><a href="[^"]+" title="([^"]+)".*?class="price_color">([^<]+)<', get(TRAVEL), re.S)
    return [{"title": html.unescape(t), "price": html.unescape(p).lstrip("Â")} for t, p in found]


def _quote_api(get: Get, tag: str) -> list[dict[str, str]]:
    out, page = [], 1
    while True:
        data = json.loads(get(f"{QUOTES}api/quotes?tag={tag}&page={page}"))
        out += [{"quote": q["text"], "author": q["author"]["name"]} for q in data["quotes"]]
        if not data["has_next"]:
            return out
        page += 1


def _pep(number: int, key: str) -> Callable[[Get], str]:
    return lambda get: str(json.loads(get(PEPS + "api/peps.json"))[str(number)][key])


def _rfc(number: int, key: str) -> Callable[[Get], str]:
    return lambda get: str(json.loads(get(f"https://www.rfc-editor.org/rfc/rfc{number}.json"))[key]).strip()


def _infobox(article: str, label: str, value: str) -> Callable[[Get], str]:
    def expect(get: Get) -> str:
        page = re.sub(r"<(style|sup)\b.*?</\1>", "", get(f"https://en.wikipedia.org/wiki/{article}"), flags=re.S)
        cell = _find(rf'<th[^>]*class="infobox-label"[^>]*>(?:(?!</th>).)*?{label}(?:(?!</th>).)*?</th>\s*'
                     r"<td[^>]*>(.*?)</td>", page)
        return _find(value, cell)

    return expect


def _latest_release(get: Get) -> str:
    feed = ET.fromstring(get("https://pypi.org/rss/project/requests/releases.xml"))
    return feed.findtext("channel/item/title", "").strip()


TASKS = (
    Task("books-price", BOOKS, "What is the price of the book 'A Light in the Attic'?",
         _book("A Light in the Attic", r'class="price_color">\D*([\d.]+)<')),
    Task("books-stock", BOOKS, "How many copies of the book 'Tipping the Velvet' are available?",
         _book("Tipping the Velvet", r"In stock \((\d+) available\)")),
    Task("books-travel", TRAVEL, "books with title and price", _travel, collect=True),
    Task("quotes-first", QUOTES + "tag/inspirational/", "Who is the author of the first quote on this page?",
         lambda get: _quote_api(get, "inspirational")[0]["author"]),
    Task("quotes-born", QUOTES + "author/Albert-Einstein", "On what date was Albert Einstein born?",
         lambda get: _find(r'class="author-born-date">([^<]+)<', get(QUOTES + "author/Albert-Einstein"))),
    Task("quotes-love", QUOTES + "tag/love/", "quotes with quote and author",
         lambda get: _quote_api(get, "love"), collect=True),
    Task("pep-status", PEPS + "pep-0008/", "What is the status of PEP 8?", _pep(8, "status")),
    Task("pep-author", PEPS + "pep-0020/", "Who is the author of PEP 20?", _pep(20, "authors")),
    Task("pep-version", PEPS + "pep-0634/", "Which Python version is PEP 634 for?", _pep(634, "python_version")),
    Task("rfc-title", "https://www.rfc-editor.org/info/rfc9110", "What is the title of RFC 9110?",
         _rfc(9110, "title")),
    Task("rfc-pages", "https://www.rfc-editor.org/info/rfc8446", "What is the status of RFC 8446?",
         _rfc(8446, "status")),
    Task("wiki-gold", "https://en.wikipedia.org/wiki/Gold", "What is the atomic number of gold?",
         _infobox("Gold", "Atomic number", r"(\d+)")),
    Task("wiki-australia", "https://en.wikipedia.org/wiki/Australia", "What is the capital of Australia?",
         _infobox("Australia", "Capital", r"^([A-Za-z]+)")),
    Task("pypi-latest", "https://pypi.org/rss/project/requests/releases.xml",
         "What is the latest released version of requests?", _latest_release),
    Task("books-upc", BOOKS, "What is the UPC of the book 'Soumission'?",
         _book("Soumission", r"<th>UPC</th>\s*<td>([^<]+)<")),
)
