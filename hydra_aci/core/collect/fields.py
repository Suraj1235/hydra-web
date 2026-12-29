"""Which fields a collection wants, and which of a record's keys supplies each one.

Why here: the words are read once (at most one model call, none when they list
the fields), and matching them to a site's own names is deterministic after that,
so every further page is read with no model call.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from ..execute.tables import parse_date, parse_number
from ..model.prompts import CallKind, Prompt
from ..model.providers import BaseProvider, ModelError, parse_json_object
from ..resolve.htmlpage import singular, slug

__all__ = ["Field", "Spec", "coerce", "key_for", "understand"]

_SYNONYMS = (
    ("name", "title", "product", "item", "heading"),
    ("price", "price_color", "rate", "hourly", "nightly", "daily", "weekly", "monthly", "cost", "amount", "fare",
     "fee", "total"),
    ("stock", "in_stock", "instock", "availability", "available", "quantity", "qty", "seats_left", "seats"),
    ("date", "due", "due_date", "when", "starts_at", "start"),
    ("author", "by", "writer"),
    ("text", "quote", "content"),
    ("tags", "tag", "keywords"),
    ("city", "location", "town"),
    ("rating", "stars", "score", "star_rating"),
    ("description", "summary", "about"),
    ("capacity", "sleeps", "guests", "seats_total", "people", "persons"),
    ("status", "state"),
    ("limit", "requests", "requests_per_minute", "rate_limit", "quota"),
    ("plan", "tier"),
)
_TYPES = {"price": "number", "cost": "number", "amount": "number", "total": "number", "rating": "number",
          "rate": "number", "stock": "stock", "availability": "stock", "quantity": "stock", "seats_left": "stock", "seats": "stock",
          "tags": "array", "date": "date", "due": "date"}
_NAMING = frozenset({"name", "title", "text", "quote", "heading"})
_FILLER = re.compile(r"^(?:(?:all|every|the|a|an|of|list|get|collect|their|its)\s+)+", re.I)
_WITH = re.compile(r"^(?P<what>.+?)\s+with\s+(?:their\s+|its\s+|the\s+)?(?P<fields>.+)$", re.I)
#: "every record", "all items": no particular field, so every column, with no model call.
_EVERYTHING = re.compile(r"^(?:(?:all|every|each|the|of)\s+)*(?:records?|items?|entries|rows|data|everything)\.?$", re.I)
_OUT = re.compile(r"out of stock|sold out|unavailable|not available|fully booked", re.I)
_NUMBER_IN = re.compile(r"\d[\d.,']*")

_INSTRUCTIONS = (
    "You turn a data collection request into the list of fields to collect. Reply with JSON only: "
    '{"entity": "<one singular noun>", "fields": [{"name": "<snake_case>", '
    '"type": "string|number|integer|boolean|date|array", "aliases": ["<other words a site may use>"]}]}. '
    "Include a name or title field. List only what the request asks for; when it asks for no particular "
    "field, list the few every such record has.")
_SCHEMA = {
    "type": "object", "required": ["entity", "fields"], "additionalProperties": False,
    "properties": {"entity": {"type": "string"}, "fields": {"type": "array", "maxItems": 12, "items": {
        "type": "object", "required": ["name", "type"], "additionalProperties": False,
        "properties": {"name": {"type": "string"},
                       "type": {"enum": ["string", "number", "integer", "boolean", "date", "array"]},
                       "aliases": {"type": "array", "maxItems": 6, "items": {"type": "string"}}}}}}}


@dataclass(frozen=True)
class Field:
    name: str
    type: str = ""  # "" means whatever the site holds
    aliases: tuple[str, ...] = ()
    optional: bool = False  # added here, not asked for: dropped when the site has none


@dataclass(frozen=True)
class Spec:
    entity: str
    fields: tuple[Field, ...]  # empty: every column the records have

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(data: Mapping[str, Any]) -> Spec:
        return Spec(data["entity"], tuple(Field(f["name"], f["type"], tuple(f["aliases"]), f["optional"])
                                        for f in data["fields"]))


def _noun(words: str) -> str:
    found = [w for w in re.findall(r"[A-Za-z]+", _FILLER.sub("", words.strip())) if len(w) > 1]
    return singular(found[-1].lower()) if found else "item"


def _field(name: str, kind: str = "", aliases: Sequence[str] = ()) -> Field:
    key = slug(name)
    return Field(key, kind or _TYPES.get(key, ""), tuple(slug(a) for a in aliases if slug(a)))


def _from_schema(schema: Mapping[str, Any], what: str) -> Spec:
    node = schema.get("items", schema) if isinstance(schema.get("items", schema), Mapping) else schema
    properties = node.get("properties") or {}
    if not properties:
        raise ValueError("the schema names no properties")
    fields = []
    for name, spec in properties.items():
        kind = spec.get("type", "") if isinstance(spec, Mapping) else ""
        kind = next((k for k in kind if k != "null"), "") if isinstance(kind, list) else kind
        if kind == "string" and spec.get("format") == "date":
            kind = "date"
        fields.append(Field(name, kind, tuple(slug(a) for a in (spec.get("aliases") or ()))))
    return Spec(_noun(str(schema.get("title") or what)), tuple(fields))


def _from_words(what: str) -> Spec | None:
    found = _WITH.match(what.strip().rstrip("."))
    if not found:
        return None
    names = [_FILLER.sub("", part).strip() for part in re.split(r",|\band\b|&|\+", found["fields"])]
    fields = [_field(n) for n in names if n and len(n.split()) <= 4]
    if not fields:
        return None
    entity = _noun(found["what"])
    if not any(f.name in _NAMING or f.name == entity for f in fields):
        fields.insert(0, Field("name", optional=True))
    return Spec(entity, tuple(fields))


async def understand(what: str, schema: Mapping[str, Any] | None, model: Any) -> tuple[Spec, int]:
    """``(spec, model calls made)``: the schema, else the words, else one call, else every column."""

    if schema:
        return _from_schema(schema, what), 0
    if _EVERYTHING.match(what.strip()):
        return Spec("record", ()), 0
    if spec := _from_words(what):
        return spec, 0
    if isinstance(model, BaseProvider):
        try:
            reply = await model.complete(Prompt(CallKind.EXTRACT, (_INSTRUCTIONS,), f"REQUEST: {what}"),
                                         schema=_SCHEMA, max_tokens=600)
            data = parse_json_object(reply.text)
            fields = tuple(_field(f["name"], _TYPES.get(slug(f["name"]), f.get("type", "")), f.get("aliases") or ())
                           for f in data.get("fields", []) if slug(str(f.get("name", ""))))
            return Spec(_noun(str(data.get("entity") or what)), fields), 1
        except (ModelError, ValueError, KeyError, TypeError):
            return Spec(_noun(what), ()), 1
    return Spec(_noun(what), ()), 0


def _names(field: Field, entity: str) -> list[str]:
    """Keys that may hold ``field``, best first."""

    wanted = slug(field.name)
    names = [wanted, singular(wanted), *field.aliases]
    for group in _SYNONYMS:
        if wanted in group or singular(wanted) in group:
            names += group
    if wanted in _NAMING or wanted == entity or wanted == f"{entity}_name":
        names += ["name", "title", entity]
    return list(dict.fromkeys(names))


def coerce(value: Any, kind: str, *, mark: str = ".") -> Any:
    """``value`` as the asked type, or None: never a value the text does not state."""

    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if value is None or value == "" or value == []:
        return None
    if kind == "stock":  # a count when the site states one, else whether it is there
        if isinstance(value, str):
            if _OUT.search(value):
                return False
            if counted := re.search(r"\d+", value):
                return int(counted[0])
            return True if re.search(r"in stock|available|yes", value, re.I) else value
        return value
    if kind == "array":
        return value if isinstance(value, list) else [value]
    if isinstance(value, list):
        value = value[0]
    if kind in ("number", "integer"):
        if isinstance(value, bool):
            return None
        if isinstance(value, str):
            number = parse_number(value, mark).value
            if number is None and (found := _NUMBER_IN.search(value)):
                number = parse_number(found[0], mark).value
            if number is None:
                return None
            value = number
        if not isinstance(value, (int, float)):
            return None
        return int(value) if float(value).is_integer() else (None if kind == "integer" else value)
    if kind == "boolean":
        if isinstance(value, str):
            return False if _OUT.search(value) else True if re.search(r"in stock|available|yes|true", value, re.I) \
                else False if value.lower() in ("no", "false") else None
        return bool(value) if isinstance(value, (bool, int, float)) else None
    if kind == "date":
        day = parse_date(str(value))
        return day.isoformat() if day else str(value)
    if kind == "string" and not isinstance(value, str):
        return str(value)
    return value


def key_for(field: Field, records: Sequence[Mapping[str, Any]], entity: str) -> str | None:
    """The key of ``records`` that supplies ``field``: the first name that any record holds in the asked type."""

    keys = dict.fromkeys(k for r in records for k in r if not k.startswith("@"))

    def usable(key: str) -> bool:
        return any(coerce(r.get(key), field.type) is not None for r in records)

    for name in _names(field, entity):
        if name in keys and usable(name):
            return name
    for name in _names(field, entity):  # a nested record is named by its name
        if f"{name}.name" in keys and usable(f"{name}.name"):
            return f"{name}.name"
    words = set(slug(field.name).split("_"))
    for key in keys:  # "stock_count" or "author.name": every asked word is in the key
        if words <= set(re.split(r"[_.]", key)) and usable(key):
            return key
    for key in keys:
        if key.split(".")[0] in _names(field, entity) and usable(key):
            return key
    return None
