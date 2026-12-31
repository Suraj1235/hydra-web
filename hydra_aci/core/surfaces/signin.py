"""The person's password manager: fills a site's own sign-in form after a sign-in pause (§16.3).

Why a person-only surface and not a command: Hydra never signs in on its own.
This channel answers one kind of pause, ``authentication`` raised by a wall, and
only for an origin the person gave a password for. The password goes into that
site's own form and nowhere else; what comes back (the session cookie) goes into
the vault. No model, plan, tool call or event ever holds either, and every other
pause stays unanswered.
"""

from __future__ import annotations

import asyncio
import logging
import re
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import SecretStr

from ..access.signin import SignIns
from ..net.addresses import AddressGuard, AllowList, is_loopback_host
from ..net.egress import USER_AGENT
from ..net.transport import PinnedTransport
from ..ports import PauseReply
from ..schema import Decision, IdentityMode, PauseAnswer, PauseReason, PauseRecord, origin_of

__all__ = ["Login", "PasswordManager", "logins_from"]

logger = logging.getLogger("hydra_aci.core.surfaces.signin")

_SIGN_IN_LINK = re.compile(r"sign[\s_-]?in|log[\s_-]?in|account", re.I)
_REGISTRATION = re.compile(r"sign[\s_-]?up|register|registration|create", re.I)  # never fill one: it makes an account
_PAGES = 5  # pages looked at to find the form
_HOPS = 5


@dataclass(frozen=True)
class Login:
    username: SecretStr
    password: SecretStr


def logins_from(job: Mapping[str, Any]) -> dict[str, Login]:
    """``<site>_username``/``<site>_password`` of a job, keyed by that site's origin."""

    secrets = job.get("secrets") or {}
    found: dict[str, Login] = {}
    for name, url in (job.get("sites") or {}).items():
        user, password = secrets.get(f"{name}_username"), secrets.get(f"{name}_password")
        if user and password:
            found[origin_of(url)] = Login(SecretStr(user), SecretStr(password))
    return found


@dataclass
class _Form:
    action: str
    method: str
    inputs: list[dict[str, str]] = field(default_factory=list)


class _Page(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[_Form] = []
        self.links: list[tuple[str, str]] = []  # (href, text)
        self._form: _Form | None = None
        self._href: str | None = None
        self._text = ""
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value or "" for name, value in attrs}
        if tag == "form":
            self._form = _Form(values.get("action", ""), values.get("method", "get").lower())
            self.forms.append(self._form)
        elif tag == "input" and self._form is not None:
            self._form.inputs.append(values)
        elif tag == "a" and values.get("href"):
            self._href, self._text = values["href"], ""

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._form = None
        elif tag == "a" and self._href is not None:
            self.links.append((self._href, self._text))
            self._href = None

    def code_form(self) -> tuple[_Form, str] | None:
        """``(form, code field)``: a POST form that asks for a one-time code."""

        for form in self.forms:
            codes = [i for i in form.inputs if i.get("name") and (i.get("autocomplete") == "one-time-code"
                                                                  or i["name"].lower() in ("code", "otp"))]
            if form.method == "post" and len(codes) == 1:
                return form, codes[0]["name"]
        return None

    def sign_in_form(self) -> tuple[_Form, str, str] | None:
        """``(form, username field, password field)``: a POST form with one current password."""

        for form in self.forms:
            passwords = [i for i in form.inputs if i.get("type", "").lower() == "password"]
            if (form.method != "post" or len(passwords) != 1 or passwords[0].get("autocomplete") == "new-password"
                    or _REGISTRATION.search(form.action)):
                continue
            names = [i for i in form.inputs if i.get("name") and i.get("type", "text").lower() in ("", "text", "email", "tel")]
            user = next((i for i in names if i.get("autocomplete") == "username"), names[0] if names else None)
            if user is not None and passwords[0].get("name"):
                return form, user["name"], passwords[0]["name"]
        return None


def _same_origin(url: str, origin: str) -> bool:
    try:
        return origin_of(url) == origin
    except ValueError:  # mailto:, javascript: and the like
        return False


async def _get(client: httpx.AsyncClient, origin: str, response: httpx.Response) -> httpx.Response | None:
    """Follow redirects on the sign-in's own origin; the password and session go nowhere else."""

    for _ in range(_HOPS):
        if not response.has_redirect_location:
            return response
        url = urljoin(str(response.url), response.headers["location"])
        if not _same_origin(url, origin):
            return None
        response = await client.get(url)
    return None


class PasswordManager:
    """:class:`hydra_aci.core.ports.PauseChannel` that answers sign-in pauses and nothing else."""

    device = "password-manager"

    def __init__(self, logins: Mapping[str, Login], sessions: SignIns, *, allow: AllowList | None = None,
                 start_url: str | None = None) -> None:
        self.logins = dict(logins)
        self.sessions = sessions
        self.allow = allow or AllowList()
        self.start_url = start_url
        self._cards: dict[str, PauseRecord] = {}

    def attended(self) -> bool:
        return bool(self.logins)

    async def present(self, record: PauseRecord) -> None:
        self._cards[record.id] = record

    async def withdraw(self, pause_id: str) -> None:
        self._cards.pop(pause_id, None)

    async def notify(self, message: str) -> None:
        logger.info("%s", message)

    async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
        record = self._cards.pop(pause_id, None)
        # Only a wall gives a sign-in card its URL; a pause written in a plan has none.
        if record is None or record.card.reason is not PauseReason.AUTHENTICATION or record.card.sign_in_url is None:
            return None
        try:
            async with asyncio.timeout(timeout_s or 60.0):
                signed_in = await self._sign_in(str(record.card.sign_in_url))
        except Exception as error:  # the type only: a message could repeat what was sent
            logger.warning("sign-in to %s failed: %s", record.card.site, type(error).__name__)
            return None
        if not signed_in:
            return None
        return PauseReply(PauseAnswer(decision=Decision.APPROVE, version_seen=record.version, device=self.device,
                                      at=datetime.now(timezone.utc), surface="password manager"))

    def may_sign_in(self, origin: str) -> bool:
        """A password goes over HTTPS only, or to this machine or a host the person opened."""

        parts = urlsplit(origin)
        port = parts.port or (443 if parts.scheme == "https" else 80)
        return (parts.scheme == "https" or is_loopback_host(parts.hostname or "")
                or self.allow.names(parts.hostname or "", port))

    async def form_page(self, url: str) -> str:
        """Where the person signs in or passes a check for ``url``: that page when it asks for a code,
        else the site's sign-in page, else that page."""

        origin = origin_of(url)
        async with self._client(origin) as client:
            response = await _get(client, origin, await client.get(url))
            if response is not None and _Page(response.text).code_form() is not None:
                return str(response.url)
            found = await self._find_form(client, origin, url)
        return found[0] if found else url

    async def _sign_in(self, url: str) -> bool:
        """Fill the site's own form and keep its session; False when it did not take."""

        origin = origin_of(url)
        login = self.logins.get(origin)
        if login is None or not self.may_sign_in(origin):
            return False
        async with self._client(origin) as client:
            found = await self._find_form(client, origin, url)
            if found is None:
                return False
            page_url, form, user_field, password_field = found
            action = urljoin(page_url, form.action or page_url)
            if not _same_origin(action, origin):
                return False
            data = {i["name"]: i.get("value", "") for i in form.inputs
                    if i.get("name") and i.get("type", "").lower() == "hidden"}
            data[user_field] = login.username.get_secret_value()
            data[password_field] = login.password.get_secret_value()
            had = {(c.name, c.value) for c in client.cookies.jar}
            done = await _get(client, origin, await client.post(action, data=data))
            if done is not None and done.status_code in (400, 404, 405, 409, 410, 422) \
                    and {(c.name, c.value) for c in client.cookies.jar} - had:
                # signed in (a new session cookie), but sent on to an address that takes no plain GET: a form's
                # target, or a page that needs a value the return address lost
                done = await _get(client, origin, await client.get(origin + "/"))
            if done is None or done.status_code >= 400 or _Page(done.text).sign_in_form() is not None:
                return False
            return self._keep(client, origin, url)

    def _client(self, origin: str) -> httpx.AsyncClient:
        """A client holding what this origin's session already has (a passed check stays passed)."""

        client = httpx.AsyncClient(transport=PinnedTransport(AddressGuard(self.allow)), trust_env=False,
                                   follow_redirects=False, headers={"User-Agent": USER_AGENT})
        host = urlsplit(origin).hostname or ""
        for key, kept in {**self.sessions.checks.get(origin, {}), **self.session_cookies(origin)}.items():
            client.cookies.set(key, kept, domain=host, path="/")
        return client

    def session_cookies(self, origin: str) -> dict[str, str]:
        """The person's stored session cookies for ``origin``; empty when signed out."""

        handle = self.sessions.handle_at(origin + "/")
        if handle is None:
            return {}
        name, value = self.sessions.vault.credential(handle, origin + "/", IdentityMode.PERSON_SESSION)
        if name != "Cookie":
            return {}
        pairs = (pair.strip().partition("=") for pair in value.get_secret_value().split(";"))
        return {key: kept for key, _, kept in pairs if key}

    def share_check(self, origin: str, passed: Mapping[str, str]) -> None:
        """Keep the cookies a passed human check set, for every page of ``origin``.

        Pages of any identity load these, so the person's session never goes in (SAF-10).
        Call it before keeping the session, which would then hold the check's cookies too.
        """

        held = self.session_cookies(origin)
        shared = {name: value for name, value in passed.items() if name not in held and value not in held.values()}
        if shared:
            self.sessions.checks.setdefault(origin, {}).update(shared)

    def _keep(self, client: httpx.AsyncClient, origin: str, url: str) -> bool:
        """What a browser would now send to the page that asked, kept as the person's session."""

        request = urllib.request.Request(url)
        client.cookies.jar.add_cookie_header(request)
        cookie = request.get_header("Cookie")
        if not cookie:
            return False
        sent = {pair.split("=", 1)[0].strip() for pair in cookie.split(";")}
        expiries = [c.expires for c in client.cookies.jar if c.name in sent and c.expires]
        self.sessions.keep(origin, SecretStr(cookie), expires_at=(
            datetime.fromtimestamp(min(expiries), timezone.utc) if expiries else None))
        return True

    async def verify_code(self, url: str, code: str) -> bool:
        """Send the person's one-time code to the site's own check form, on its origin only."""

        origin = origin_of(url)
        parts = urlsplit(origin)
        if parts.scheme != "https" and not is_loopback_host(parts.hostname or "") \
                and not self.allow.names(parts.hostname or "", parts.port or 80):
            return False
        async with self._client(origin) as client:
            response = await _get(client, origin, await client.get(url))
            if response is None:
                return False
            page = _Page(response.text)
            found = page.code_form()
            if found is None:
                return False
            form, field_name = found
            action = urljoin(str(response.url), form.action or str(response.url))
            if not _same_origin(action, origin):
                return False
            data = {i["name"]: i.get("value", "") for i in form.inputs
                    if i.get("name") and i.get("type", "").lower() == "hidden"}
            data[field_name] = code.strip()
            before = {(c.name, c.value) for c in client.cookies.jar}
            done = await _get(client, origin, await client.post(action, data=data))
            if done is None or done.status_code >= 400 or _Page(done.text).code_form() is not None:
                return False
            self.share_check(origin, {c.name: c.value or "" for c in client.cookies.jar
                                      if (c.name, c.value) not in before})  # what passing the check set
            return self._keep(client, origin, url)

    async def _find_form(self, client: httpx.AsyncClient, origin: str,
                         url: str) -> tuple[str, _Form, str, str] | None:
        """The sign-in form: on the page that asked, else behind the site's own sign-in or account link."""

        start = self.start_url if self.start_url and origin_of(self.start_url) == origin else origin + "/"
        queue, seen = [url, start], set[str]()
        while queue and len(seen) < _PAGES:
            current = queue.pop(0)
            if current in seen:
                continue
            seen.add(current)
            response = await _get(client, origin, await client.get(current))
            if response is None or "html" not in response.headers.get("content-type", ""):
                continue
            page = _Page(response.text)
            found = page.sign_in_form()
            if found is not None:
                return (str(response.url), *found)
            for href, text in page.links:
                link = urljoin(str(response.url), href)
                named = f"{text} {href}"
                if (_SIGN_IN_LINK.search(named) and not _REGISTRATION.search(named)
                        and _same_origin(link, origin)):
                    queue.append(link)
        return None
