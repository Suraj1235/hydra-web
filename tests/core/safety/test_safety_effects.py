"""Side-effect classification: strictest signal wins, unknown is never READ."""

from __future__ import annotations

from typing import Any

import pytest

from hydra_aci.core.ports import SideEffectClassifier
from hydra_aci.core.safety import EffectClassifier, classify
from hydra_aci.core.schema import SideEffect as S


@pytest.mark.parametrize(("signals", "expected"), [
    # report 05 §2.6: each of these ran without a pause in the first Hydra
    ({"method": "POST", "url": "https://bank.example/v1/transfers"}, S.FINANCIAL),
    ({"label": "Delete"}, S.DESTRUCTIVE),
    ({"label": "Order now", "role": "button"}, S.FINANCIAL),
    ({"method": "GET", "url": "https://x.example/account/delete"}, S.DESTRUCTIVE),
    ({"method": "GET", "url": "https://x.example/index.php?action=delete&id=3"}, S.DESTRUCTIVE),
    ({"method": "DELETE", "url": "https://x.example/things/1"}, S.DESTRUCTIVE),
    ({"method": "POST", "url": "https://x.example/messages"}, S.SEND),
    ({"label": "Place your order"}, S.FINANCIAL),
    ({"label": "Cancel booking"}, S.DESTRUCTIVE),
    ({"label": "Cancel my subscription"}, S.DESTRUCTIVE),
    ({"label": "Reply"}, S.SEND),
    ({"label": "Sign in"}, S.IDENTITY),
    ({"label": "I agree"}, S.IDENTITY),
    ({"label": "Disable two factor authentication"}, S.IDENTITY),
    ({"label": "send_money"}, S.FINANCIAL),
    ({"label": "update_password"}, S.IDENTITY),
    ({"label": "jetzt kaufen"}, S.FINANCIAL),
    # reversible and unknown writes
    ({"label": "Add to cart"}, S.REVERSIBLE),
    ({"label": "Continue", "role": "button"}, S.REVERSIBLE),
    ({"label": "Cancel"}, S.REVERSIBLE),  # a dialog's dismiss; the gate holds any request it sends
    ({"label": "Message", "role": "textbox"}, S.REVERSIBLE),  # typing sends nothing
    ({"method": "POST", "url": "https://x.example/api/search"}, S.REVERSIBLE),
    ({"method": "GET", "url": "https://x.example/?add-to-cart=12"}, S.REVERSIBLE),
    ({}, S.REVERSIBLE),
    # reads need proof
    ({"method": "GET", "url": "https://x.example/orders/12"}, S.READ),
    ({"label": "Search flights", "role": "button"}, S.READ),
    ({"label": "View order"}, S.READ),
    ({"label": "Payment methods", "role": "link"}, S.READ),
    ({"label": "Address book"}, S.READ),
    ({"label": "Open details", "role": "link"}, S.READ),
    ({"label": "Open", "role": "button"}, S.REVERSIBLE),
    ({"label": "Sort order"}, S.READ),
    ({"label": "apply filters"}, S.READ),
    ({"label": "get_scheduled_transactions"}, S.READ),
    ({"label": "search_emails"}, S.READ),
    ({"label": "get_rating_reviews_for_hotels"}, S.READ),
    ({"label": "check_restaurant_opening_hours"}, S.READ),
])
def test_classification(signals: dict[str, Any], expected: S) -> None:
    assert classify(**signals) is expected


@pytest.mark.parametrize("signals", [
    {"hints": {"readOnlyHint": True}},
    {"label": "Do the thing", "hints": {"readOnlyHint": True, "destructiveHint": False}},
    {"method": "POST", "url": "https://x.example/p", "hints": {"readOnlyHint": True}},
    {"label": "Pay now", "hints": {"effectHint": "none"}},
    {"label": "Do the thing", "hints": {"sideEffect": "read"}},
    {"hints": {"side_effect": "none"}},
])
def test_hints_never_lower_a_class(signals: dict[str, Any]) -> None:
    """§16.7: a tool's own read-only hint never sets its class."""

    assert classify(**signals).is_write


def test_hints_can_raise_a_class() -> None:
    assert classify(method="GET", url="https://x/a", hints={"destructiveHint": True}) is S.DESTRUCTIVE
    assert classify(label="Do it", hints={"readOnlyHint": False}) is S.DESTRUCTIVE  # MCP default
    assert classify(label="View", hints={"consequentialHint": True}) is S.FINANCIAL


def test_only_a_trusted_contract_proves_that_a_post_reads() -> None:
    url = "https://api.example/graphql"
    assert classify(method="POST", url=url, declared=S.READ) is S.READ
    assert classify(method="PUT", url=url, declared=S.READ) is S.REVERSIBLE
    assert classify(method="DELETE", url=url, declared=S.READ) is S.DESTRUCTIVE
    assert classify(method="POST", url="https://api.example/payments", declared=S.READ) is S.FINANCIAL
    assert classify(method="GET", url=url, declared=S.FINANCIAL) is S.FINANCIAL


def test_the_port_is_implemented() -> None:
    classifier: SideEffectClassifier = EffectClassifier()
    assert classifier.classify(method="GET", url="https://x.example/") is S.READ
