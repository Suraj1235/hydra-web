"""The canonical vocabulary of entities and input names (§11.10.1).

Why a fixed list that grows only by release: two sites, two devices and two
publishers must mint the same name for the same thing, or their commands never
share a key. Entities use schema.org types first; names follow schema.org and
protocol parameter names, then Hydra's own (``depart_on``, ``return_on``,
``adults``). Each name carries the disclosure class an outside caller gets by
default. A name not listed here is site-specific: it keeps the site's label and
has no disclosure class, so it is withheld.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Final

from .enums import DisclosureClass

VOCABULARY_VERSION: Final = "1"

_ENTITIES = """Accommodation Account Address Article BankAccount Balance BoatTrip BusTrip Car Cart Course
Dataset DigitalDocument EmailMessage Event EventReservation Flight FlightReservation FoodEstablishment
FoodEstablishmentReservation Invoice Issue Item JobPosting LodgingBusiness LodgingReservation Loan
MediaObject MerchantReturnPolicy Message Movie Offer Order Organization ParcelDelivery PaymentMethod
Person Place Product RentalCarReservation Recipe Reservation Review ScreeningEvent Slot SoftwareSourceCode
Statement Subscription Table Ticket TrainTrip Transaction Trip Vehicle WebPage"""

ENTITIES: Final[frozenset[str]] = frozenset(_ENTITIES.split())

_ENTITY_ALIASES: Final = {
    "booking": "Reservation", "bill": "Invoice", "shipment": "ParcelDelivery", "parcel": "ParcelDelivery",
    "package": "ParcelDelivery", "delivery": "ParcelDelivery", "hotel": "LodgingBusiness",
    "room": "Accommodation", "restaurant": "FoodEstablishment", "document": "DigitalDocument",
    "doc": "DigitalDocument", "email": "EmailMessage", "mail": "EmailMessage", "user": "Person",
    "people": "Person", "company": "Organization", "organisation": "Organization", "job": "JobPosting",
    "file": "MediaObject", "repository": "SoftwareSourceCode", "repo": "SoftwareSourceCode",
}

# name -> (disclosure class, aliases). Aliases are normalised labels.
_S, _I, _C = DisclosureClass.STATUS, DisclosureClass.IDENTIFYING, DisclosureClass.CONTENT
_NAMES: Final[dict[str, tuple[DisclosureClass, str]]] = {
    # status: a state, a date, a count, a total
    "status": (_S, "state order_status booking_status reservation_status delivery_status payment_status"),
    "availability": (_S, "in_stock stock"),
    "date": (_S, "day"),
    "time": (_S, ""),
    "depart_on": (_S, "departure_date depart_date outbound_date"),
    "return_on": (_S, "return_date inbound_date"),
    "start_date": (_S, "from_date date_from"),
    "end_date": (_S, "to_date date_to"),
    "check_in": (_S, "checkin checkin_date check_in_date checkin_time"),
    "check_out": (_S, "checkout_date check_out_date checkout_time"),
    "depart_time": (_S, "departure_time depart_at departs_at"),
    "arrive_time": (_S, "arrival_time arrive_at arrives_at"),
    "start_time": (_S, "starts_at"),
    "end_time": (_S, "ends_at"),
    "due_date": (_S, "payment_due_date due_on"),
    "delivery_date": (_S, "expected_arrival_until estimated_delivery"),
    "order_date": (_S, "ordered_at"),
    "created_at": (_S, "date_created created"),
    "updated_at": (_S, "date_modified updated modified_at"),
    "expires_on": (_S, "valid_through expiry_date expiration_date expires_at"),
    "quantity": (_S, "qty order_quantity"),
    "count": (_S, "item_count number_of_items num_items"),
    "adults": (_S, "num_adults number_of_adults adult_count"),
    "children": (_S, "num_children number_of_children"),
    "infants": (_S, "num_infants"),
    "covers": (_S, "party_size guests number_of_guests"),
    "nights": (_S, "number_of_nights"),
    "rooms": (_S, "number_of_rooms num_rooms"),
    "stops": (_S, "number_of_stops num_stops"),
    "max_stops": (_S, ""),
    "duration": (_S, ""),
    "price": (_S, "fare unit_price low_price"),
    "total": (_S, "total_price total_amount order_total total_payment_due"),
    "subtotal": (_S, "sub_total"),
    "amount": (_S, "value_amount"),
    "currency": (_S, "price_currency currency_code"),
    "fee": (_S, "fees service_fee"),
    "tax": (_S, "taxes vat"),
    "discount": (_S, ""),
    "balance": (_S, "account_balance"),
    "min_price": (_S, "price_min"),
    "max_price": (_S, "price_max"),
    "rating": (_S, "rating_value"),
    # identifying: address, phone, payment method, government number, person ids
    "address": (_I, "street_address delivery_address billing_address shipping_address"),
    "postal_code": (_I, "zip zipcode zip_code postcode"),
    "phone": (_I, "telephone phone_number mobile mobile_number"),
    "email": (_I, "email_address e_mail"),
    "first_name": (_I, "given_name"),
    "last_name": (_I, "family_name surname"),
    "person_name": (_I, "full_name customer_name passenger_name traveller_name traveler_name"),
    "date_of_birth": (_I, "birth_date dob"),
    "passport_number": (_I, "passport"),
    "national_id": (_I, "ssn national_id_number"),
    "tax_id": (_I, "vat_id"),
    "drivers_license": (_I, "driving_licence driver_license"),
    "payment_method": (_I, "payment_card"),
    "card_number": (_I, ""),
    "iban": (_I, ""),
    "account_id": (_I, "account_number"),
    "user_id": (_I, "customer_id"),
    "username": (_I, "user_name login"),
    "order_id": (_I, "order_number order_ref"),
    "booking_reference": (_I, "reservation_id reservation_number confirmation_code pnr record_locator"),
    "confirmation_number": (_I, ""),
    "invoice_id": (_I, "invoice_number bill_number"),
    "transaction_id": (_I, "payment_id"),
    "tracking_number": (_I, "tracking_id"),
    "sender": (_I, "from_address"),
    "recipient": (_I, "to_address"),
    # content: order lines, message bodies, document text, and places/choices
    "items": (_C, "order_lines line_items ordered_item"),
    "title": (_C, "headline"),
    "description": (_C, "summary"),
    "subject": (_C, ""),
    "message": (_C, "message_body"),
    "body": (_C, "article_body"),
    "text": (_C, "content"),
    "notes": (_C, "note"),
    "comment": (_C, "comments"),
    "review": (_C, "review_body"),
    "document": (_C, "attachment"),
    "origin": (_C, "departure_airport origin_airport from_location departure_station"),
    "destination": (_C, "arrival_airport destination_airport to_location arrival_station"),
    "location": (_C, "place venue area"),
    "city": (_C, "address_locality"),
    "country": (_C, "address_country"),
    "region": (_C, "address_region"),
    "query": (_C, "q search search_query keywords keyword"),
    "sort": (_C, "sort_by order_by"),
    "filter": (_C, "filters"),
    "category": (_C, ""),
    "page": (_C, "page_number"),
    "limit": (_C, "page_size per_page max_results"),
    "language": (_C, "lang locale"),
    "nonstop": (_C, "non_stop direct_only"),
    "cabin_class": (_C, "cabin travel_class"),
    "flight_number": (_C, ""),
    "airline": (_C, "carrier"),
    "seat": (_C, "seat_number"),
    "product_id": (_C, "sku"),
    "brand": (_C, ""),
    "color": (_C, "colour"),
    "size": (_C, ""),
    "url": (_C, "link"),
}

CANONICAL_NAMES: Final[frozenset[str]] = frozenset(_NAMES)
_NAME_ALIASES: Final[dict[str, str]] = {
    alias: name for name, (_, aliases) in _NAMES.items() for alias in aliases.split()
}


def normalize_label(label: str) -> str:
    """Lower snake case of a site label, keeping non-Latin letters and marks."""

    text = unicodedata.normalize("NFKC", label).strip()
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", text)
    out = [c.lower() if unicodedata.category(c)[0] in "LMN" else "_" for c in text]
    return re.sub(r"_+", "_", "".join(out)).strip("_")[:64]


def canonical_name(label: str) -> str | None:
    """The canonical input/field name for a label, or None if site-specific."""

    key = normalize_label(label)
    if key in CANONICAL_NAMES:
        return key
    return _NAME_ALIASES.get(key)


def disclosure_class(name: str) -> DisclosureClass | None:
    """The fixed class of a canonical name; None (withheld) for site-specific ones."""

    entry = _NAMES.get(name)
    return entry[0] if entry else None


def _singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith(("sses", "xes", "ches", "shes", "uses")):
        return word[:-2]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def canonical_entity(label: str) -> str | None:
    """The schema.org (or Hydra) entity for a label, or None if site-specific."""

    if label in ENTITIES:
        return label
    words = normalize_label(label).split("_")
    if not words or not words[0]:
        return None
    words[-1] = _singular(words[-1])
    camel = "".join(w[:1].upper() + w[1:] for w in words)
    for name in ENTITIES:
        if name.lower() == camel.lower():
            return name
    return _ENTITY_ALIASES.get("_".join(words))


def entity_name(label: str) -> str:
    """The entity to put in a key: canonical if known, else the site's own label."""

    found = canonical_entity(label)
    if found:
        return found
    words = [w for w in normalize_label(label).split("_") if w]
    if not words:
        raise ValueError(f"no entity in label {label!r}")
    words[-1] = _singular(words[-1])
    return "".join(w[:1].upper() + w[1:] for w in words)
