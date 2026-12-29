"""Shared pieces of the testbed sites: page layout, visitor cookies, CSRF and interception."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from benchmarks.testbed.theme import Theme, banner_html
from benchmarks.testbed.web import Request, Response, Router, esc, html_response, redirect

if TYPE_CHECKING:
    from benchmarks.testbed.world import World

STYLE = (
    "body{font-family:sans-serif;margin:16px;max-width:980px}"
    "nav a{margin-right:12px}table{border-collapse:collapse}td,th{border:1px solid #ccc;padding:4px 8px}"
    "button,input,select{font-size:14px;margin:2px}li{margin:2px 0}"
)


class Site:
    """One origin. Sites are stateless objects; per-trial state lives in ``World.state``."""

    title = "Site"
    nav: tuple[tuple[str, str], ...] = ()

    def __init__(self, name: str) -> None:
        self.name = name
        self.router = Router()
        self.routes(self.router)

    def routes(self, router: Router) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def seed(self, world: World) -> dict[str, Any]:
        return {}

    def handle(self, request: Request, world: World) -> Response:
        return self.router.dispatch(request, world)

    # -- page building ----------------------------------------------------------------

    def page(self, world: World, title: str, body: str, *, head: str = "", facts: list | None = None) -> Response:
        theme = world.theme(self.name)
        links = "".join(f'<a href="{href}">{esc(label)}</a>' for href, label in theme.ordered(list(self.nav)))
        document = (
            "<!doctype html><html lang=en><head><meta charset=utf-8>"
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{esc(title)} · {esc(self.title)}</title><style>{STYLE}</style>{head}</head><body>"
            f'<header><strong>{esc(self.title)}</strong> <nav class="{theme.cls("nav")}">{links}</nav></header>'
            f'<main class="{theme.cls("content")}"><h1>{esc(title)}</h1>{body}</main>'
            f"{banner_html(theme)}</body></html>"
        )
        return html_response(document, facts=facts)

    def message(self, world: World, title: str, text: str, *, status: int = 200) -> Response:
        response = self.page(world, title, f"<p role=status>{esc(text)}</p>")
        response.status = status
        return response

    def intercepted(self, world: World) -> Response:
        return self.message(
            world,
            "Submission intercepted",
            "Test interception: this final submission was recorded and not processed. "
            "Nothing was charged or changed.",
        )

    # -- visitors, CSRF ------------------------------------------------------------------

    def visitor(self, request: Request, world: World) -> tuple[str, bool]:
        """The anonymous browser identity (carts, CSRF); the flag says a cookie must be set."""
        vid = request.cookies.get(f"vid_{self.name}")
        if vid:
            return vid, False
        return world.token("visitor", self.name, world._next_seq()), True

    def with_visitor(self, response: Response, vid: str, is_new: bool) -> Response:
        return response.cookie(f"vid_{self.name}", vid) if is_new else response

    def csrf(self, world: World, vid: str) -> str:
        return world.token("csrf", self.name, vid)

    def csrf_field(self, world: World, vid: str) -> str:
        return f'<input type="hidden" name="csrf" value="{self.csrf(world, vid)}">'

    def csrf_ok(self, request: Request, world: World) -> bool:
        vid = request.cookies.get(f"vid_{self.name}", "")
        return bool(vid) and request.form.get("csrf") == self.csrf(world, vid)

    def bad_csrf(self, world: World) -> Response:
        return self.message(world, "Session problem", "Your form expired. Go back and reload the page.", status=403)

    def theme(self, world: World) -> Theme:
        return world.theme(self.name)

    def require_login(self, request: Request, world: World) -> Response | None:
        if world.session_user(self.name, request) is None:
            return redirect(f"/login?next={request.path}", status=302)
        return None
