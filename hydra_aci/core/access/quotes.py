"""Priced access: what an HTTP 402 asks for, read into a quote (§16.8.1 item 6; SAF-71).

Nothing here pays, and access never sends a payment header. The forms read are
x402 (the v2 ``PAYMENT-REQUIRED`` header and the v1 body), the "Payment" HTTP
authentication scheme (draft-httpauth-payment, the Machine Payments Protocol)
and Cloudflare pay-per-crawl's ``crawler-price``. An amount is shown in whole
units only where the unit's decimals are known. Otherwise it stays in the
smallest unit and says so: a guessed decimal point is a thousandfold error.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

__all__ = ["Offer", "Quote", "parse_quote"]

_FIAT_DECIMALS = {"usd": 2, "eur": 2, "gbp": 2, "chf": 2, "cad": 2, "aud": 2, "sgd": 2, "inr": 2,
                  "jpy": 0, "krw": 0}
# Circle's own USDC contracts (developers.circle.com/facilitator-service/supported-networks), 6 decimals.
# A token merely *named* USDC, or a site-declared decimals field, is not believed.
_USDC = {("eip155:8453", "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"),
         ("eip155:84532", "0x036cbd53842c5426634e7929541ec2318f3dcf7e"),
         ("eip155:137", "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359")}
_V1_NETWORKS = {"base": "eip155:8453", "base-sepolia": "eip155:84532", "polygon": "eip155:137"}
_MAX_OFFERS = 8
_MAX_HEADER = 64 * 1024
_CHALLENGE = re.compile(r"(?:^|,)\s*Payment\s+(?=[A-Za-z][\w-]*\s*=)")
_AUTH_PARAM = re.compile(r'([A-Za-z][\w-]*)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,"]+))')
_CRAWLER_PRICE = re.compile(r"^\s*([A-Z]{3})\s+(\d{1,9}(?:\.\d{1,9})?)\s*$")


def _plain(amount: Decimal) -> str:
    return format(amount.normalize(), "f")


@dataclass(frozen=True)
class Offer:
    scheme: str  # "x402", "payment" or "pay-per-crawl"
    currency: str  # "USD", "USDC", or the asset as the site named it
    amount: Decimal | None = None  # in whole units of currency, where known
    smallest_units: str | None = None  # as sent, when the decimals are unknown
    pay_to: str | None = None
    network: str | None = None  # chain or payment method
    description: str = ""

    def price(self) -> str:
        if self.amount is not None:
            return f"{_plain(self.amount)} {self.currency}"
        return f"{self.smallest_units} smallest units of {self.currency}"


@dataclass(frozen=True)
class Quote:
    resource: str
    offers: tuple[Offer, ...] = ()

    def price(self) -> str:
        if not self.offers:
            return "a price the site does not state in a readable form"
        return " or ".join(offer.price() for offer in self.offers)

    def amount_in(self, currency: str) -> Decimal | None:
        """The cheapest offer in ``currency``, or None when none is comparable."""

        found = [o.amount for o in self.offers
                 if o.amount is not None and o.currency.casefold() == currency.casefold()]
        return min(found) if found else None


def _decimal(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() and number >= 0 else None


def _b64_json(value: str) -> Any:
    if len(value) > _MAX_HEADER:
        return None
    text = value.strip().replace("-", "+").replace("_", "/")
    try:
        return json.loads(base64.b64decode(text + "=" * (-len(text) % 4), validate=True))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return None


def _x402_offer(item: Any) -> Offer | None:
    if not isinstance(item, Mapping):
        return None
    raw = str(item.get("amount", item.get("maxAmountRequired", "")))
    asset = str(item.get("asset", ""))[:100]
    if not raw.isascii() or not raw.isdigit() or len(raw) > 40 or not asset:
        return None
    network = str(item.get("network", ""))[:60]
    known = (_V1_NETWORKS.get(network, network), asset.casefold()) in _USDC
    extra = item.get("extra") if isinstance(item.get("extra"), Mapping) else {}
    return Offer("x402", "USDC" if known else asset, Decimal(raw).scaleb(-6) if known else None,
                 None if known else raw, str(item.get("payTo", ""))[:100] or None, network or None,
                 str(item.get("description") or (extra or {}).get("name") or "")[:200])


def _x402(data: Any) -> list[Offer]:
    if not isinstance(data, Mapping) or not isinstance(data.get("accepts"), list):
        return []
    return [offer for item in data["accepts"][:_MAX_OFFERS] if (offer := _x402_offer(item)) is not None]


def _payment_scheme(header: str) -> list[Offer]:
    """``WWW-Authenticate: Payment id=…, method=…, intent=…, request=<base64url JSON>``."""

    offers: list[Offer] = []
    starts = [m.end() for m in _CHALLENGE.finditer(header[:_MAX_HEADER])]
    for start, end in zip(starts, [*starts[1:], len(header)], strict=False):
        params = {name.lower(): quoted or token for name, quoted, token in _AUTH_PARAM.findall(header[start:end])}
        request = _b64_json(params.get("request", ""))
        if not isinstance(request, Mapping):
            continue
        raw = str(request.get("amount", ""))  # "base units": cents for usd
        currency = str(request.get("currency", ""))[:100]
        if not raw.isdigit() or len(raw) > 40 or not currency:
            continue
        decimals = _FIAT_DECIMALS.get(currency.casefold())
        offers.append(Offer("payment", currency.upper() if decimals is not None else currency,
                            None if decimals is None else Decimal(raw).scaleb(-decimals),
                            None if decimals is not None else raw, str(request.get("recipient", ""))[:100] or None,
                            params.get("method", "")[:60] or None, str(request.get("description", ""))[:200]))
        if len(offers) >= _MAX_OFFERS:
            break
    return offers


def parse_quote(url: str, headers: Mapping[str, str], body: bytes = b"") -> Quote:
    """The offers a 402 answer states; a quote with no offers when it states none."""

    lower = {str(k).lower(): str(v) for k, v in headers.items()}
    offers = _x402(_b64_json(lower.get("payment-required", "")))
    if not offers and body[:1] in (b"{", b"["):
        try:
            offers = _x402(json.loads(body[:_MAX_HEADER]))
        except (ValueError, UnicodeDecodeError):
            offers = []
    offers += _payment_scheme(lower.get("www-authenticate", ""))
    price = _CRAWLER_PRICE.match(lower.get("crawler-price", ""))
    if price and (amount := _decimal(price.group(2))) is not None:
        offers.append(Offer("pay-per-crawl", price.group(1), amount))
    return Quote(url, tuple(offers[:_MAX_OFFERS]))
