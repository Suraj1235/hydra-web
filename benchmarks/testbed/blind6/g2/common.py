"""What the group's sites share: visitor forms, sign-in and date formats."""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any, Callable

from benchmarks.testbed.people import ACCOUNTS
from benchmarks.testbed.sites.base import Site
from benchmarks.testbed.web import Request, Response, Router, esc, redirect

if TYPE_CHECKING:
    from benchmarks.testbed.world import World


def long_date(value: str) -> str:
    day = dt.date.fromisoformat(value)
    return f"{day:%A} {day.day} {day:%B %Y}"


def short_date(value: str) -> str:
    day = dt.date.fromisoformat(value)
    return f"{day:%a} {day.day} {day:%b}"


def iso(year: int, month: int, day: int) -> str:
    return dt.date(year, month, day).isoformat()


def plus_days(value: str, days: int) -> str:
    return (dt.date.fromisoformat(value) + dt.timedelta(days=days)).isoformat()


def clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def hidden(**fields: Any) -> str:
    return "".join(f'<input type="hidden" name="{esc(k)}" value="{esc(v)}">' for k, v in fields.items())


class GroupSite(Site):
    """A site with its own style sheet and, where ``private`` is used, a sign-in."""

    css = ""

    @property
    def head(self) -> str:
        return f"<style>{self.css}</style>"

    def show(self, world: World, title: str, body: str, facts: list | None = None) -> Response:
        return self.page(world, title, body, head=self.head, facts=facts)

    def view(self, request: Request, world: World, title: str, body: Callable[[str], str],
             facts: list | None = None) -> Response:
        """A page whose forms carry the visitor's CSRF field; ``body`` gets that field."""
        vid, new = self.visitor(request, world)
        return self.with_visitor(self.show(world, title, body(self.csrf_field(world, vid)), facts), vid, new)

    # -- sign-in ------------------------------------------------------------------------

    def login_routes(self, router: Router) -> None:
        router.get("/login", self.login_page)
        router.post("/login", self.login)

    def private(self, handler: Callable[..., Response]) -> Callable[..., Response]:
        def guarded(request: Request, world: World, **kwargs: str) -> Response:
            return self.require_login(request, world) or handler(request, world, **kwargs)

        return guarded

    def _sign_in_form(self, world: World, next_path: str, error: str = "") -> Response:
        alert = f"<p role=alert>{esc(error)}</p>" if error else ""
        body = (
            f'{alert}<form method="post" action="/login">{hidden(next=next_path)}'
            '<p><label>Email or customer number <input name="username" autocomplete="username"></label></p>'
            '<p><label>Password <input type="password" name="password" autocomplete="current-password"></label></p>'
            "<button type=submit>Sign in</button></form>"
        )
        return self.show(world, "Sign in", body)

    @staticmethod
    def _local(path: str) -> str:
        return path if path.startswith("/") and not path.startswith("//") else "/"

    def login_page(self, request: Request, world: World) -> Response:
        return self._sign_in_form(world, self._local(request.query.get("next", "/")))

    def login(self, request: Request, world: World) -> Response:
        form = request.form
        next_path = self._local(form.get("next", "/"))
        if (form.get("username"), form.get("password")) != ACCOUNTS[self.name]:
            response = self._sign_in_form(world, next_path, "Wrong username or password.")
            response.status = 401
            return response
        sid = world.open_session(self.name, form["username"])
        return redirect(next_path).cookie(f"sid_{self.name}", sid)
