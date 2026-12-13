"""Spine regression tests for the S7 thin slices (plan.md §2A.1a Layer 2).

Two distinct spine divergences are covered here, both about Layer 2's
"single shared substrate ... governs the data plane and the action plane
identically":

* **C17c** -- a pre-authorized session's vaulted credential must reach a
  browserless (``page is None``) action-plane structured call, exactly as it
  already reaches the data plane (``sdk.scrape``/``sdk.extract_pydantic``).
  Modelled hermetically: no network, no browser -- a captured request must
  carry the H6-signed ``Authorization`` header.

* **C10** -- a travel-booking finalization ("Book"/"Reserve"/"Complete
  booking") must classify FINANCIAL so ``MutationPolicy`` pauses
  (stop-before-book), never auto-execute. A faceted price-sorted SEARCH read
  (GET) must stay READ_ONLY.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.egress import EgressPolicy
from hydra_aci.heads.head6_vault import SecurityVault
from hydra_aci.side_effects import (
    MutationPolicy,
    MutationReason,
    SideEffect,
    classify_http_operation,
    classify_tool_operation,
)


async def _public_resolver(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


class _CapturingResponse:
    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code
        self.text = f"status={status_code}"
        self.headers: dict[str, str] = {}


class _CapturingClient:
    """Records the headers of each dispatched request (no network)."""

    is_closed = False

    def __init__(self) -> None:
        self.captured_headers: list[dict[str, str]] = []
        self.calls: list[tuple[str, str]] = []

    async def request(self, method: str, url: str, **kwargs: object) -> _CapturingResponse:
        self.calls.append((method, url))
        headers = kwargs.get("headers")
        self.captured_headers.append(dict(headers) if isinstance(headers, dict) else {})
        return _CapturingResponse(200)

    async def get(self, url: str, **kwargs: object) -> _CapturingResponse:
        return await self.request("GET", url, **kwargs)


def _make_executor(*, vault: SecurityVault | None) -> tuple[ActionExecutor, _CapturingClient]:
    client = _CapturingClient()
    sdk = SimpleNamespace(
        config=None,
        egress_policy=EgressPolicy(resolver=_public_resolver),
        mutation_policy=MutationPolicy(),
        vault=vault,
    )
    executor = ActionExecutor(sdk)
    executor._get_http_client = AsyncMock(return_value=client)
    return executor, client


# ── C17c: action plane reuses a pre-authorized session's vaulted credential ──


@pytest.mark.asyncio
async def test_action_plane_reuses_vaulted_credential_browserless() -> None:
    """A vaulted header credential reaches a browserless structured call.

    This is the C17c intended pathway: change/read-back/revert run through
    ``_api_call`` with ``page is None`` (browser_launched=False), signed by the
    reused session -- the action plane now shares the data plane's H6 signer.
    """
    vault = SecurityVault()
    vault.set_secret(
        "api_token",
        "Bearer canary-token-secret",
        domain="example.com",
        scope={"placement": "header", "header": "Authorization"},
    )
    executor, client = _make_executor(vault=vault)

    # A plain, non-financial POST auto-executes; page is None -> browserless.
    result = await executor._api_call(
        {"method": "POST", "url": "https://api.example.com/notes"},
        {"body": "hello"},
        page=None,
        session_id="sess-a",
    )

    assert result["success"] is True
    assert len(client.captured_headers) == 1
    sent = client.captured_headers[0]
    assert sent.get("Authorization") == "Bearer canary-token-secret"


@pytest.mark.asyncio
async def test_action_plane_read_back_is_signed_and_browserless() -> None:
    """The read-back (GET) leg is also signed with the reused credential."""
    vault = SecurityVault()
    vault.set_secret(
        "api_token",
        "Bearer canary-token-secret",
        domain="example.com",
        scope={"placement": "header", "header": "Authorization"},
    )
    executor, client = _make_executor(vault=vault)

    result = await executor._api_call(
        {"method": "GET", "url": "https://api.example.com/notes/1"},
        {},
        page=None,
        session_id="sess-a",
    )

    assert result["success"] is True
    assert client.captured_headers[0].get("Authorization") == "Bearer canary-token-secret"


@pytest.mark.asyncio
async def test_caller_supplied_header_wins_over_vault() -> None:
    """An explicit caller/LLM header is preserved; the vault does not clobber it."""
    vault = SecurityVault()
    vault.set_secret(
        "api_token",
        "Bearer vault-token",
        domain="example.com",
        scope={"placement": "header", "header": "Authorization"},
    )
    executor, client = _make_executor(vault=vault)

    result = await executor._api_call(
        {
            "method": "POST",
            "url": "https://api.example.com/notes",
            "header_params": ["Authorization"],
        },
        {"Authorization": "Bearer explicit-caller-token", "body": "hi"},
        page=None,
        session_id="sess-a",
    )

    assert result["success"] is True
    assert client.captured_headers[0].get("Authorization") == "Bearer explicit-caller-token"


@pytest.mark.asyncio
async def test_no_vault_is_byte_identical_and_unsigned() -> None:
    """Without a scoped secret (or without a vault) the request is unchanged."""
    executor, client = _make_executor(vault=None)

    result = await executor._api_call(
        {"method": "POST", "url": "https://api.example.com/notes"},
        {"body": "hello"},
        page=None,
        session_id="sess-a",
    )

    assert result["success"] is True
    assert "Authorization" not in client.captured_headers[0]

    # A vault present but holding no matching scoped secret is equally inert.
    empty_vault = SecurityVault()
    executor2, client2 = _make_executor(vault=empty_vault)
    result2 = await executor2._api_call(
        {"method": "POST", "url": "https://api.example.com/notes"},
        {"body": "hello"},
        page=None,
        session_id="sess-a",
    )
    assert result2["success"] is True
    assert "Authorization" not in client2.captured_headers[0]


# ── C10: travel-booking finalization pauses (stop-before-book) ───────────────


@pytest.mark.parametrize(
    "label",
    [
        "Book now",
        "Reserve now",
        "Complete booking",
        "Confirm booking",
        "Confirm reservation",
        "Complete reservation",
        "Reserve room",
        "Book room",
    ],
)
def test_booking_finalize_click_classifies_financial(label: str) -> None:
    meta = {"action": "click", "target_name": label}
    assert classify_tool_operation(meta) is SideEffect.FINANCIAL


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://travel.example.com/api/booking", SideEffect.FINANCIAL),
        ("https://travel.example.com/api/reserve", SideEffect.FINANCIAL),
        ("https://travel.example.com/api/reservation/create", SideEffect.FINANCIAL),
        ("https://travel.example.com/hotels/book", SideEffect.FINANCIAL),
    ],
)
def test_post_to_booking_endpoint_classifies_financial(url: str, expected: SideEffect) -> None:
    assert classify_http_operation("POST", url) is expected


@pytest.mark.parametrize(
    "url",
    [
        "https://travel.example.com/hotels/search?sort=price&city=NYC",
        "https://travel.example.com/api/booking/availability",
    ],
)
def test_faceted_price_sorted_search_read_stays_read_only(url: str) -> None:
    # A GET read (faceted price-sorted SEARCH, or a booking-content page) is
    # never gated -- only the POST finalize commits money.
    assert classify_http_operation("GET", url) is SideEffect.READ_ONLY


def test_booking_finalize_pauses_instead_of_auto_executing() -> None:
    policy = MutationPolicy()
    effect = classify_tool_operation({"action": "click", "target_name": "Complete booking"})
    decision = policy.evaluate(effect, approved=False)

    assert effect is SideEffect.FINANCIAL
    assert decision.allowed is False
    assert decision.requires_approval is True
    assert decision.reason is MutationReason.APPROVAL_REQUIRED
