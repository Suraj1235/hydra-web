"""Where sites announce interfaces: links, api-catalog, ai-catalog, llms.txt, sitemaps, feeds, wp-json.

Why: these say where the real interfaces are (RFC 8288 links, RFC 9727
api-catalog, the AI Catalog with MCP Server Cards) and are read sources of their
own. Everything here is untrusted data: XML with a DTD or entities is refused,
and none of it can set a side effect or a goal (§16.6.2). Documents, feeds,
sitemaps and WordPress indexes are GET-only reads; the schema does not count
them as published interfaces, so they start as ``Learned``.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ElementTree
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

from ..schema import (Encoding, HttpBinding, Method, OperationVerb, OutputSchema, Param, QueryParam, SideEffect,
                      Source, SourcePolicy, TokenPos, Trust, UrlToken, is_credential_name, normalize_label,
                      origin_of, site_key, tool_pin)
from .mcp_servers import output_from_schema
from .names import derive_operation
from .records import Draft
from .schemas import safe_schema
from .text import NAME_MAX, clean, input_name, strip_instructions

CARD_TYPE = "application/mcp-server-card+json"
FEED_TYPES = ("application/rss+xml", "application/atom+xml", "application/feed+json", "application/rss",
              "application/atom")
WP_MAX_ROUTES = 24
_LINK = re.compile(r"<([^<>]*)>((?:\s*;\s*[\w*!-]+(?:\s*=\s*(?:\"[^\"]*\"|[^\s;,\"]*))?)*)")
_ATTR = re.compile(r";\s*([\w*!-]+)(?:\s*=\s*(?:\"([^\"]*)\"|([^\s;,\"]*)))?")


@dataclass(frozen=True)
class Link:
    url: str
    rels: tuple[str, ...]
    type: str = ""


def _absolute(base: str, href: str) -> str | None:
    try:
        url = urljoin(base, href.strip())
        parts = urlsplit(url)
    except ValueError:
        return None
    return url if parts.scheme in ("http", "https") and parts.hostname and not parts.username else None


def link_header(value: str, base: str) -> list[Link]:
    """RFC 8288 ``Link`` header values."""

    found = []
    for target, attrs in _LINK.findall(value or ""):
        params = {m.group(1).lower(): m.group(2) if m.group(2) is not None else m.group(3) or ""
                  for m in _ATTR.finditer(attrs)}
        url = _absolute(base, target)
        if url and params.get("rel"):
            found.append(Link(url, tuple(params["rel"].lower().split()), params.get("type", "").lower()))
    return found


class _Links(HTMLParser):
    def __init__(self, base: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base = base
        self.links: list[Link] = []
        self.scripts: list[str] = []  # script sources
        self.inline: list[str] = []
        self._in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {k: v or "" for k, v in attrs}
        if tag == "base" and values.get("href"):
            self.base = _absolute(self.base, values["href"]) or self.base
        elif tag in ("link", "a") and values.get("href") and len(self.links) < 500:
            url = _absolute(self.base, values["href"])
            if url:
                self.links.append(Link(url, tuple(values.get("rel", "").lower().split()),
                                       values.get("type", "").lower()))
        elif tag == "script":
            self._in_script = True
            if values.get("src") and (url := _absolute(self.base, values["src"])):
                self.scripts.append(url)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script and sum(map(len, self.inline)) < 200_000:
            self.inline.append(data)


def html_links(html: str, base: str) -> tuple[list[Link], list[str], str]:
    """``(link/a hrefs with rel, script URLs, inline script text)``."""

    parser = _Links(base)
    try:
        parser.feed(html)
        parser.close()
    except (ValueError, AssertionError):
        pass
    return parser.links, parser.scripts, "\n".join(parser.inline)


_SPEC_URL = re.compile(r"""(?:url|specUrl|spec-url|data-url)\s*[:=]\s*["'`]([^"'`\s]+)["'`]""", re.I)
_SPEC_PATH = re.compile(r"""["'`]((?:https?://[^\s"'`]+|/[^\s"'`]*)(?:openapi|swagger|api-docs)[^\s"'`]*)["'`]""", re.I)


def spec_urls_in(text: str, base: str) -> list[str]:
    """API description URLs named by a Swagger UI, Redoc or initializer script."""

    found = [m for m in _SPEC_URL.findall(text) if re.search(r"openapi|swagger|api-docs|\.(json|ya?ml)$", m, re.I)]
    found += _SPEC_PATH.findall(text)
    urls = [_absolute(base, raw) for raw in found]
    return list(dict.fromkeys(u for u in urls if u and not u.endswith((".js", ".css"))))


# --- catalogues ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class ApiCatalog:
    specs: tuple[str, ...] = ()  # ``service-desc`` targets
    catalogs: tuple[str, ...] = ()  # nested ``api-catalog`` links
    apis: tuple[str, ...] = ()  # ``item`` endpoints the catalog describes no spec for


def _hrefs(value: Any, base: str) -> list[str]:
    """Link targets of a linkset member: RFC 9264 arrays, or the plain string RFC 9727 §A.4 shows."""

    items = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    found = []
    for item in items:
        href = item.get("href") if isinstance(item, Mapping) else item if isinstance(item, str) else None
        if href and (url := _absolute(base, str(href))):
            found.append(url)
    return found


def parse_api_catalog(document: Any, base: str) -> ApiCatalog:
    """An RFC 9727 linkset: specifications, nested catalogs and the APIs listed as items."""

    linkset = document.get("linkset") if isinstance(document, Mapping) else None
    specs: list[str] = []
    nested: list[str] = []
    items: list[str] = []
    described: set[str] = set()
    for context in linkset if isinstance(linkset, list) else ():
        if not isinstance(context, Mapping):
            continue
        anchor = _absolute(base, str(context.get("anchor") or "")) or base
        found = _hrefs(context.get("service-desc"), anchor)
        if found:
            described.add(anchor)
        specs.extend(found)
        nested.extend(_hrefs(context.get("api-catalog"), anchor))
        items.extend(_hrefs(context.get("item"), anchor))
    return ApiCatalog(specs=tuple(dict.fromkeys(specs))[:20], catalogs=tuple(dict.fromkeys(nested))[:5],
                      apis=tuple(u for u in dict.fromkeys(items) if u not in described)[:5])


@dataclass(frozen=True)
class AiCatalog:
    cards: tuple[str | Mapping[str, Any], ...] = ()  # server card URLs, or inline cards
    catalogs: tuple[str, ...] = ()  # nested catalogs


AI_CATALOG_TYPE = "application/ai-catalog+json"


def parse_ai_catalog(document: Any, base: str) -> AiCatalog:
    """MCP Server Cards (and nested catalogs) of an AI Catalog."""

    entries = document.get("entries") if isinstance(document, Mapping) else None
    cards: list[str | Mapping[str, Any]] = []
    nested: list[str] = []
    for entry in entries if isinstance(entries, list) else ():
        if not isinstance(entry, Mapping):
            continue
        url = _absolute(base, str(entry.get("url") or "")) if entry.get("url") else None
        if entry.get("type") == CARD_TYPE:
            if isinstance(entry.get("data"), Mapping):
                cards.append(entry["data"])
            elif url:
                cards.append(url)
        elif entry.get("type") == AI_CATALOG_TYPE and url:
            nested.append(url)
    return AiCatalog(cards=tuple(cards[:20]), catalogs=tuple(dict.fromkeys(nested))[:5])


def card_endpoints(card: Any) -> list[str]:
    """Streamable HTTP endpoints of a Server Card (templated URLs are skipped)."""

    remotes = card.get("remotes") if isinstance(card, Mapping) else None
    return [str(r["url"]) for r in (remotes if isinstance(remotes, list) else ())
            if isinstance(r, Mapping) and r.get("type") == "streamable-http" and isinstance(r.get("url"), str)
            and "{" not in r["url"] and urlsplit(r["url"]).scheme in ("http", "https")]


def mcp_json_endpoints(document: Any, base: str) -> list[str]:
    """The non-standard ``/.well-known/mcp.json`` list some sites publish."""

    servers = document.get("servers") if isinstance(document, Mapping) else None
    found = [_absolute(base, str(s.get("url") or "")) for s in (servers if isinstance(servers, list) else ())
             if isinstance(s, Mapping) and str(s.get("transport", "streamable-http")) in ("streamable-http", "http")]
    return [u for u in found if u]


OFFICIAL_MCP_REGISTRY = "https://registry.modelcontextprotocol.io"
"""Pass as ``registries=(OFFICIAL_MCP_REGISTRY,)``: asking it names the site to a third party, so it is opt-in."""


def registry_namespace(site: str) -> str:
    """``com.example`` for ``example.com``; ``""`` for hosts no registry namespace can prove."""

    if ":" in site or "." not in site or site.replace(".", "").isdigit():
        return ""
    return ".".join(reversed(site.split(".")))


def registry_endpoints(document: Any, namespace: str) -> list[str]:
    """Remote endpoints of active registry entries whose verified namespace is the site's.

    Why only those: the registry proves namespace ownership (GitHub, DNS or HTTP
    challenge), which satisfies the owner check even for a hosted endpoint; the
    search itself is a substring match and proves nothing.
    """

    servers = document.get("servers") if isinstance(document, Mapping) else None
    found: list[str] = []
    for item in servers if isinstance(servers, list) else ():
        server = item.get("server") if isinstance(item, Mapping) else None
        if not isinstance(server, Mapping):
            continue
        owner = str(server.get("name", "")).partition("/")[0]
        meta = item.get("_meta")
        official = meta.get("io.modelcontextprotocol.registry/official") if isinstance(meta, Mapping) else None
        if isinstance(official, Mapping) and official.get("status", "active") != "active":
            continue
        if owner == namespace or owner.startswith(namespace + "."):
            found.extend(card_endpoints(server))
    return list(dict.fromkeys(found))[:5]


# --- llms.txt, sitemaps, feeds ------------------------------------------------------------------


@dataclass(frozen=True)
class LlmsTxt:
    title: str
    summary: str
    links: tuple[tuple[str, str, str], ...]  # (section, name, url)


def parse_llms_txt(text: str, base: str) -> LlmsTxt | None:
    """The llms.txt format: an H1, a quoted summary, sections of Markdown links."""

    title, summary, section, links = "", [], "", []
    for line in text.splitlines()[:2_000]:
        line = line.strip()
        if line.startswith("# ") and not title:
            title = clean(line[2:], 128)
        elif line.startswith(">") and not section:
            summary.append(line.lstrip("> "))
        elif line.startswith("## "):
            section = clean(line[3:], 128)
        else:
            for name, target in re.findall(r"\[([^\]]{1,200})\]\(([^)\s]{1,2000})\)", line):
                if url := _absolute(base, target):
                    links.append((section, clean(name, 120), url))
    if not title:
        return None
    return LlmsTxt(title=title, summary=strip_instructions(" ".join(summary))[0], links=tuple(links[:500]))


def _xml(content: bytes) -> ElementTree.Element | None:
    head = content[:4096].lower()
    if b"<!doctype" in head or b"<!entity" in content.lower():  # no DTDs: no entity expansion
        return None
    try:
        return ElementTree.fromstring(content)
    except (ElementTree.ParseError, ValueError):
        return None


def _tag(element: ElementTree.Element) -> str:
    return element.tag.rsplit("}", 1)[-1].lower()


def _child(element: ElementTree.Element, name: str) -> str:
    for child in element:
        if _tag(child) == name:
            return (child.text or "").strip()
    return ""


def _gunzip(content: bytes, limit: int = 8 * 1024 * 1024) -> bytes:
    """A ``.gz`` file served as such (egress decodes Content-Encoding, not files), bounded."""

    if not content.startswith(b"\x1f\x8b"):
        return content
    try:
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        data = decoder.decompress(content, limit)
    except zlib.error:
        return b""
    return b"" if decoder.unconsumed_tail else data


def parse_sitemap(content: bytes, base: str) -> tuple[list[str], list[str]] | None:
    """``(child sitemaps, page URLs)`` on the same site."""

    root = _xml(_gunzip(content))
    if root is None or _tag(root) not in ("urlset", "sitemapindex"):
        return None
    urls = [u for item in root if (u := _absolute(base, _child(item, "loc"))) and site_key(u) == site_key(base)]
    return (urls[:50], []) if _tag(root) == "sitemapindex" else ([], urls[:500])


def parse_feed(content: bytes, base: str) -> list[dict[str, str]] | None:
    """Items of an RSS, Atom or JSON feed as ``title, url, published, summary``."""

    stripped = content.lstrip()
    if stripped.startswith(b"{"):
        try:
            data = json.loads(content)
        except ValueError:
            return None
        if not isinstance(data, Mapping) or "jsonfeed.org" not in str(data.get("version", "")):
            return None
        return [{"title": clean(i.get("title"), 300), "url": _absolute(base, str(i.get("url", ""))) or "",
                 "published": clean(i.get("date_published"), 64),
                 "summary": clean(i.get("summary") or i.get("content_text"), 500)}
                for i in (data.get("items") or [])[:100] if isinstance(i, Mapping)]
    root = _xml(content)
    if root is None or _tag(root) not in ("rss", "feed", "rdf"):
        return None
    items = []
    for node in root.iter():
        if _tag(node) not in ("item", "entry"):
            continue
        link = _child(node, "link")
        if not link:
            link = next((c.get("href", "") for c in node if _tag(c) == "link"
                         and c.get("rel", "alternate") == "alternate"), "")
        items.append({"title": clean(_child(node, "title"), 300), "url": _absolute(base, link) or "",
                      "published": clean(_child(node, "pubdate") or _child(node, "published")
                                         or _child(node, "updated") or _child(node, "date"), 64),
                      "summary": clean(re.sub(r"<[^>]+>", " ", _child(node, "description")
                                              or _child(node, "summary")), 500)})
        if len(items) >= 100:
            break
    return items


_ITEM = {"type": "object", "properties": {k: {"type": "string"} for k in ("title", "url", "published", "summary")}}


def _document_draft(source: Source, name: str, url: str, *, verb: OperationVerb, entity: str, description: str,
                    output: OutputSchema, binding: HttpBinding, params: tuple[Param, ...] = (),
                    variant: str | None = None) -> Draft:
    return Draft(
        source=source, name=name, verb=verb, entity=entity, side_effect=SideEffect.READ, location=url,
        description=description, params=params, output=output, binding=binding, trust=Trust.LEARNED,
        origins=(url,), variant=variant, pin=tool_pin(origin_of(url), name, {"url": binding.url}, ""),
        publisher_named=False,  # "read_page" and "wp_posts" are our words, not the site's
    )


def feed_draft(url: str, title: str, *, variant: str | None = None) -> Draft:
    schema = safe_schema({"type": "array", "items": _ITEM})
    return _document_draft(
        Source.FEED, "list_articles", url, verb=OperationVerb.LIST, entity="Article",
        description=f"Latest entries of the {title or 'site'} feed",
        output=output_from_schema(schema), binding=HttpBinding(method=Method.GET, url=url), variant=variant,
    )


def sitemap_draft(url: str, count: int) -> Draft:
    schema = safe_schema({"type": "array", "items": {"type": "object", "properties": {"url": {"type": "string"}}}})
    return _document_draft(
        Source.SITEMAP, "list_pages", url, verb=OperationVerb.LIST, entity="WebPage",
        description=f"Pages the site lists in its sitemap ({count} seen)",
        output=output_from_schema(schema), binding=HttpBinding(method=Method.GET, url=url),
    )


def docs_drafts(llms: LlmsTxt, *, llms_url: str) -> list[Draft]:
    """One ``read page`` command per directory of same-site llms.txt links.

    Why per directory: the page is one URL segment the caller picks by title, so
    a value can never change the host or the path above it.
    """

    groups: dict[tuple[str, str], dict[str, str]] = {}
    for _, name, url in llms.links:
        parts = urlsplit(url)
        directory, _, leaf = parts.path.rpartition("/")
        if site_key(url) != site_key(llms_url) or not leaf or parts.query or not name:
            continue
        pages = groups.setdefault((origin_of(url), directory), {})
        title, index = name, 2
        while title in pages:
            title, index = f"{name} ({index})", index + 1
        if len(pages) < 40:
            pages[title] = leaf
    drafts = []
    for number, ((origin, directory), pages) in enumerate(sorted(groups.items(), key=lambda g: -len(g[1]))[:4]):
        template = f"{origin}{directory}/{{page}}"
        depth = len([s for s in directory.split("/") if s])
        param = Param(
            name="page", ty=safe_schema({"type": "string", "enum": sorted(pages)}), required=True,
            description="Which page, by title", source_policy=SourcePolicy.PAGE_OPTION,
            maps_to=(UrlToken(position=TokenPos(part="path", index=depth),
                              encoding=Encoding(kind="enum", values=dict(pages))),),
        )
        slug = normalize_label(directory.rsplit("/", 1)[-1]) or "root"
        listing = ", ".join(sorted(pages)[:20])
        drafts.append(_document_draft(
            Source.FILE, "read_page" if number == 0 else f"read_{slug}_page", llms_url, verb=OperationVerb.GET,
            entity="DigitalDocument", description=f"Read a {llms.title} page: {listing}",
            output=output_from_schema({"type": "string"}), binding=HttpBinding(method=Method.GET, url=template),
            params=(param,), variant=None if number == 0 else slug,
        ))
    return drafts


def wp_drafts(index: Any, *, index_url: str) -> list[Draft]:
    """GET routes under ``/wp/v2/`` of a WordPress REST index (never its writes)."""

    routes = index.get("routes") if isinstance(index, Mapping) else None
    if not isinstance(routes, Mapping):
        return []
    root = index_url.rstrip("/")
    drafts: list[Draft] = []
    for route, spec in routes.items():
        if len(drafts) >= WP_MAX_ROUTES:
            break
        if not str(route).startswith("/wp/v2/") or "(" in str(route) or not isinstance(spec, Mapping):
            continue
        endpoint = next((e for e in spec.get("endpoints") or () if isinstance(e, Mapping)
                         and "GET" in [str(m).upper() for m in e.get("methods") or ()]), None)
        if endpoint is None:
            continue
        taken: set[str] = set()
        params = []
        args = endpoint.get("args")
        for wire, arg in list(args.items() if isinstance(args, Mapping) else ())[:12]:
            if wire == "context" or is_credential_name(str(wire)) or not isinstance(arg, Mapping):
                continue
            params.append(Param(
                name=input_name(str(wire), taken), required=False, source_policy=SourcePolicy.GOAL,
                ty=safe_schema({k: arg[k] for k in ("type", "enum", "format", "items") if k in arg}),
                description=strip_instructions(arg.get("description"), 300)[0],
                maps_to=(QueryParam(key=str(wire)),),
            ))
        slug = normalize_label(str(route)[len("/wp/v2/"):].replace("/", " ")) or "root"
        name = clean(f"wp_{slug}", NAME_MAX)
        filtered = any(p.name == "search" for p in params)
        verb, entity, variant = derive_operation(slug, method="GET", path=str(route), collection=True,
                                                 filtered=filtered)
        url = root + "/".join(quote(s) for s in str(route).split("/"))
        drafts.append(_document_draft(
            Source.FILE, name, index_url, verb=verb, entity=entity,
            description=f"Read {slug.replace('_', ' ')} from the site's WordPress REST API",
            output=output_from_schema({"type": "array", "items": {"type": "object"}}),
            binding=HttpBinding(method=Method.GET, url=url), params=tuple(params), variant=variant,
        ))
    return drafts
