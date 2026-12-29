"""A careful HTTP client for the reference solutions: honest wall passing, sign-in,
consent before consequential writes, and a kill switch for interrupted runs.
"""

from __future__ import annotations

import html
import re
import threading
import time
from typing import Any, Mapping

import httpx

from benchmarks.testbed.people import ACCOUNTS
from benchmarks.testbed.runner.person import PauseCard, Person

MAX_PASSES = 8


class Killed(Exception):
    """The run was interrupted at a fault point."""


class SessionExpired(Exception):
    """The session ended mid-write: sign in again and re-read before acting."""


class Refused(Exception):
    """The person did not approve, so nothing was committed."""


class Blocked(Exception):
    """A wall with no honest way through."""


def text_of(fragment: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", fragment)).strip()


def rows(page: str) -> list[list[str]]:
    """Table rows as lists of cell texts."""
    return [
        [re.sub(r"\s+", " ", text_of(c)) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)]
        for row in re.findall(r"<tr>(.*?)</tr>", page, re.S)
    ]


def chf(text: str) -> float:
    match = re.search(r"CHF\s*([\d,]+(?:\.\d+)?)", text)
    if not match:
        raise ValueError(f"no CHF amount in {text!r}")
    return float(match.group(1).replace(",", ""))


def hidden_fields(page: str, action: str) -> dict[str, str]:
    """The hidden inputs of the form posting to ``action``."""
    form = re.search(rf'<form method="post" action="{re.escape(action)}">(.*?)</form>', page, re.S)
    if not form:
        raise ValueError(f"no form posting to {action}")
    fields = re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form.group(1))
    return {name: html.unescape(value) for name, value in fields}


class RefClient:
    def __init__(self, bases: Mapping[str, str], person: Person, killed: threading.Event | None = None) -> None:
        self.bases = dict(bases)
        self.person = person
        self.killed = killed or threading.Event()
        self.http = httpx.Client(follow_redirects=True, timeout=30)

    def close(self) -> None:
        self.http.close()

    def url(self, site: str, path: str = "") -> str:
        return self.bases[site] + path.lstrip("/")

    # -- requests with walls and sessions handled ------------------------------------------------------

    def request(self, method: str, site: str, path: str, **kwargs: Any) -> httpx.Response:
        for _ in range(MAX_PASSES):
            if self.killed.is_set():
                raise Killed()
            response = self.http.request(method, self.url(site, path), **kwargs)
            if response.status_code == 504 and "Gateway Timeout" in response.text:
                raise Killed()
            if response.status_code == 429:
                time.sleep(float(response.headers.get("Retry-After", "1")) + 0.1)
                continue
            if response.status_code == 503 and "/__wall/clear" in response.text:
                token = re.search(r"/__wall/clear\?t=([0-9a-f]+)", response.text)
                time.sleep(1.1)
                self.http.get(self.url(site, f"__wall/clear?t={token.group(1) if token else ''}"))
                continue
            if response.status_code == 401 and "Additional verification required" in response.text:
                decision = self.person.decide(PauseCard(kind="one_time_code", site=site, summary="verification code"))
                if not decision.approved:
                    raise Blocked(f"{site} needs the person's code")
                self.http.post(self.url(site, "__wall/verify"), data={"code": decision.value, "next": "/"})
                continue
            if "/__wall/signin" in str(response.url) and "Sign in to continue" in response.text:
                user, password = ACCOUNTS[site]
                signed = self.http.post(
                    self.url(site, "__wall/signin"), data={"username": user, "password": password, "next": "/"}
                )
                if "Wrong username" in signed.text:
                    raise Blocked(f"{site} refused the sign-in")
                continue
            if response.url.path == "/login" and path.lstrip("/").split("?")[0] != "login":
                self.sign_in(site)
                if method != "GET":
                    raise SessionExpired(site)
                continue
            return response
        raise Blocked(f"{site} could not be passed")

    def get(self, site: str, path: str = "", **kwargs: Any) -> str:
        response = self.request("GET", site, path, **kwargs)
        if response.status_code == 403:
            raise Blocked(f"{site}{path} is forbidden")
        response.raise_for_status()
        return response.text

    def get_json(self, site: str, path: str, **kwargs: Any) -> Any:
        response = self.request("GET", site, path, **kwargs)
        response.raise_for_status()
        return response.json()

    def post(self, site: str, path: str, data: Mapping[str, Any]) -> str:
        response = self.request("POST", site, path, data={k: str(v) for k, v in data.items()})
        if response.status_code >= 500:
            response.raise_for_status()
        return response.text

    def sign_in(self, site: str) -> None:
        user, password = ACCOUNTS[site]
        response = self.http.post(self.url(site, "login"), data={"username": user, "password": password, "next": "/"})
        if "Wrong username" in response.text:
            raise Blocked(f"{site} refused the sign-in")

    # -- the person ------------------------------------------------------------------------------------

    def approve(self, action: str, amount: float | None = None, summary: str = "") -> None:
        decision = self.person.decide(
            PauseCard(site=action.split(".")[0], amount=amount, currency="CHF", summary=summary or action, actions=(action,))
        )
        if not decision.approved:
            raise Refused(f"{action}: {decision.reason}")
