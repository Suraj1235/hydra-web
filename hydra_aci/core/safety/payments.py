"""Payment challenges: recognise them, quote them, always pause, never pay.

Why (§16.8.1 item 6, report 03 §2.4): a 402 is a price, not a permission. The
shapes are x402 v1 and v2 (HTTP and MCP) and the Machine Payments Protocol
(``WWW-Authenticate: Payment``, and JSON-RPC error -32042 over MCP, which in
MCP 2025-11-25 meant something else, so the challenge list is checked). A
request that carries a payment leaves only through an intent that allows it.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from ..schema import PauseReason

__all__ = ["PaymentOffer", "PaymentSignal", "carries_payment", "detect_mcp_payment", "detect_payment"]

_PAYMENT_HEADERS = frozenset({"x-payment", "payment-signature", "payment", "x-payment-signature"})
_AUTH_PARAM = re.compile(r'([a-z_]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,]+))', re.I)
MAX_OFFERS = 16


@dataclass(frozen=True)
class PaymentOffer:
    scheme: str = ""
    network: str = ""
    amount: str = ""
    asset: str = ""  # token, currency or payment method
    pay_to: str = ""
    resource: str = ""


@dataclass(frozen=True)
class PaymentSignal:
    protocol: Literal["x402", "x402-mcp", "mpp", "mpp-mcp", "http-402"]
    offers: tuple[PaymentOffer, ...] = ()
    pause: PauseReason = PauseReason.FINANCIAL


def carries_payment(headers: Mapping[str, str]) -> bool:
    for name, value in headers.items():
        lowered = str(name).lower()
        if lowered in _PAYMENT_HEADERS:
            return True
        if lowered == "authorization" and str(value).lstrip().lower().startswith("payment "):
            return True
    return False


def _b64_json(text: str) -> Any:
    try:
        padded = text.strip() + "=" * (-len(text.strip()) % 4)
        return json.loads(base64.urlsafe_b64decode(padded.replace("+", "-").replace("/", "_")))
    except (ValueError, RecursionError):
        return None


def _text(value: Any) -> str:
    return str(value)[:512] if isinstance(value, (str, int, float)) and not isinstance(value, bool) else ""


def _x402_offers(payload: Any) -> tuple[PaymentOffer, ...] | None:
    if not isinstance(payload, Mapping) or "x402Version" not in payload:
        return None
    resource = payload.get("resource")
    top = _text(resource.get("url")) if isinstance(resource, Mapping) else _text(resource)
    accepts = payload.get("accepts")
    offers = []
    for item in accepts[:MAX_OFFERS] if isinstance(accepts, list) else []:
        if isinstance(item, Mapping):
            offers.append(PaymentOffer(
                scheme=_text(item.get("scheme")), network=_text(item.get("network")),
                amount=_text(item.get("amount", item.get("maxAmountRequired"))), asset=_text(item.get("asset")),
                pay_to=_text(item.get("payTo")), resource=_text(item.get("resource")) or top))
    return tuple(offers)


def _mpp_offer(params: Mapping[str, str]) -> PaymentOffer:
    request = _b64_json(params.get("request", "")) or {}
    request = request if isinstance(request, Mapping) else {}
    return PaymentOffer(scheme=_text(params.get("intent")), network=_text(params.get("method")),
                        amount=_text(request.get("amount")), asset=_text(request.get("currency")),
                        pay_to=_text(request.get("recipient")), resource=_text(params.get("realm")))


def detect_payment(status: int, headers: Mapping[str, str], body: bytes = b"") -> PaymentSignal | None:
    """The payment an HTTP response asks for, or None. Every 402 is a signal."""

    if status != 402:
        return None
    lowered = {str(k).lower(): str(v) for k, v in headers.items()}
    if "payment-required" in lowered:
        offers = _x402_offers(_b64_json(lowered["payment-required"]))
        return PaymentSignal("x402", offers or ())
    challenge = lowered.get("www-authenticate", "")
    found = re.findall(r"(?i)(?:^|,\s*)payment\s+(.*?)(?=,\s*(?:payment|bearer|basic)\s|$)", challenge)
    if found:
        offers = tuple(_mpp_offer({k.lower(): q or t for k, q, t in _AUTH_PARAM.findall(part)})
                       for part in found[:MAX_OFFERS])
        return PaymentSignal("mpp", offers)
    try:
        offers = _x402_offers(json.loads(body[:256 * 1024] or b"null"))
    except (ValueError, RecursionError):
        offers = None
    if offers is not None:
        return PaymentSignal("x402", offers)
    return PaymentSignal("http-402")


def detect_mcp_payment(message: Mapping[str, Any]) -> PaymentSignal | None:
    """A payment asked for over MCP: a tool result (x402) or error -32042 (MPP)."""

    result = message.get("result", message)
    if isinstance(result, Mapping) and result.get("isError"):
        content = result.get("structuredContent")
        if content is None:
            blocks = result.get("content")
            first = blocks[0] if isinstance(blocks, list) and blocks else {}
            try:
                content = json.loads(first.get("text", "")) if isinstance(first, Mapping) else None
            except (ValueError, TypeError, RecursionError):
                content = None
        offers = _x402_offers(content)
        if offers is not None:
            return PaymentSignal("x402-mcp", offers)
    error = message.get("error")
    if isinstance(error, Mapping) and error.get("code") == -32042:
        data = error.get("data")
        challenges = data.get("challenges") if isinstance(data, Mapping) else None
        if isinstance(challenges, list) and challenges:
            offers = tuple(_mpp_offer({str(k).lower(): _text(v) for k, v in c.items()})
                           for c in challenges[:MAX_OFFERS] if isinstance(c, Mapping))
            return PaymentSignal("mpp-mcp", offers)
    return None
