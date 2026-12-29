"""The page lane's session and form request, the empty-filter retry, record aliases and a cancel's target."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from hydra_aci.core.page.page import HydraPage
from hydra_aci.core.ports import BoundArg
from hydra_aci.core.schema import FreshnessClass, IdentityMode, OperationVerb, SourcePolicy, TimedValue
from hydra_aci.core.spine.program import _widened
from hydra_aci.core.spine.values import Result, lookup
from hydra_aci.core.write import FormRequests
from hydra_aci.core.write.match import find
from hydra_aci.core.write.readback import Listing, Record


class _Context:
    def __init__(self) -> None:
        self.added: list[dict[str, Any]] = []

    async def cookies(self, origin: str) -> list[dict[str, str]]:
        return []

    async def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
        self.added += cookies


@pytest.mark.asyncio
async def test_only_a_person_session_page_gets_the_persons_cookie_for_that_origin() -> None:
    signins = SimpleNamespace(
        handle_at=lambda url: "secret:s" if url.startswith("https://portal.example") else None,
        vault=SimpleNamespace(credential=lambda handle, url, identity: ("Cookie", SecretStr("sid=abc"))))

    async def visit(identity: IdentityMode, url: str, *, theirs: bool = False) -> list[dict[str, Any]]:
        context = _Context()
        page = SimpleNamespace(identity=identity, _host=SimpleNamespace(checks={}, signins=signins),
                               pw=SimpleNamespace(context=context), theirs=theirs)
        await HydraPage._passed_checks(page, url)  # type: ignore[arg-type]
        return context.added

    assert await visit(IdentityMode.PERSON_SESSION, "https://portal.example/bills") == [
        {"name": "sid", "value": "abc", "url": "https://portal.example"}]
    assert await visit(IdentityMode.AGENT, "https://portal.example/bills") == []
    assert await visit(IdentityMode.PERSON_SESSION, "https://other.example/") == []
    # their own browser already holds their sign-ins: nothing is put into their profile
    assert await visit(IdentityMode.PERSON_SESSION, "https://portal.example/bills", theirs=True) == []


@pytest.mark.asyncio
async def test_a_buttons_form_names_the_request_the_press_would_send() -> None:
    class Page:
        def __init__(self, method: str) -> None:
            self.method = method

        async def url(self) -> str:
            return "https://shop.example/review"

        async def resolve(self, descriptor: object, *, write: bool = False) -> Any:
            return SimpleNamespace(handle="h1")

        async def form_of(self, handle: str) -> dict[str, Any]:
            return {"method": self.method, "action": "/order", "fields": [{"name": "qty", "value": "2"}]}

    capability = SimpleNamespace(steps=[SimpleNamespace(human=SimpleNamespace(target="button"))])
    args = {"qty": BoundArg(value=2, source=SourcePolicy.GOAL)}
    quote = await FormRequests().quote(capability, args, SimpleNamespace(page=Page("post")))  # type: ignore[arg-type]
    (request,) = quote.requests
    assert (request.method, request.url_pattern, dict(request.body_fields)) == (
        "POST", "https://shop.example/order", {"qty": "2"})
    nothing = await FormRequests().quote(capability, args, SimpleNamespace(page=Page("get")))  # type: ignore[arg-type]
    assert not nothing.requests  # a script's button stays unpressed


def test_an_empty_search_is_asked_again_with_less_to_match() -> None:
    def capability(required: bool) -> Any:
        return SimpleNamespace(params=[SimpleNamespace(name="q", required=required)])

    args = {"q": BoundArg(value="Water Bottles", source=SourcePolicy.GOAL)}
    assert _widened(capability(False), args) == [{}]
    assert [a["q"].value for a in _widened(capability(True), args)] == ["Water Bottle", "Water"]


def test_a_confirmed_record_answers_to_reference() -> None:
    value = TimedValue(name="id", value="AR-1", class_=FreshnessClass.BALANCE_STATUS,
                       read_at="2027-01-01T00:00:00Z", evidence="ev_1")
    result = Result(values={"id": value}, aliases={"booking_reference": value})
    assert lookup(result, ("booking_reference",)).value == "AR-1"


def test_a_cancel_without_an_id_checks_the_record_the_card_quoted() -> None:
    after = Listing(True, (Record("SH-1", {"id": "SH-1", "status": "cancelled"}),))
    found = find(OperationVerb.CANCEL, {"reference": "SH-1"}, frozenset({"SH-1"}), after)
    assert found.kind == "found"
