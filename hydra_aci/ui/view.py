"""What the person sees, as plain data: the same words for the web page and the terminal.

Everything here comes from sites, models or the store, so it is returned as text
only: control characters are spelled out, and neither screen treats any of it as
markup.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from ..core.ports import Event, EventType
from ..core.safety.vault import HANDLE_PREFIX, Vault, protect_goal
from ..core.schema import (CallOp, Capability, DoneOp, Evidence, ForEachOp, HumanOp, IfOp, ObserveOp, PauseOp,
                           PauseReason, PauseRecord, PlanProgram, SubOp, canonical_json, jsonable, redact_text)
from ..core.schema.values import freshness_window
from ..core.surfaces.cards import APPROVALS

__all__ = ["REASONS", "activity", "card_digest", "card_view", "command_view", "evidence_view", "kind_of",
           "plan_lines", "preview", "safe_goal", "shown", "value_name"]

_HANDLE = re.compile(re.escape(HANDLE_PREFIX) + r"[\w-]*")
_RUNG = re.compile(r"\s+(?:via|at) L\d\w* (\w+)")  # "passed at L4 graphql": the ladder's rung says nothing to a person
_BINDING = re.compile(r"^[a-z]\d*\.(?=.)")  # "w.id", "r1.price": the plan's names for its results

REASONS = {
    PauseReason.FINANCIAL: "Payment",
    PauseReason.DESTRUCTIVE: "Deletion",
    PauseReason.SEND: "Sending",
    PauseReason.IDENTITY: "Identity change",
    PauseReason.SECRET: "Code needed",
    PauseReason.UNVALIDATED_ACT: "First use of a new command",
    PauseReason.CLARIFICATION: "Question",
    PauseReason.AUTHENTICATION: "Sign-in",
    PauseReason.HUMAN_CHECK: "Human check",
    PauseReason.ADMISSION: "New server",
}

SOURCES = {"goal": "your words", "page_option": "an option on the site", "person_saved": "what you saved",
           "person_ask": "your answer", "model_choice": "chosen by the model", "caller": "the caller"}


def shown(value: Any, limit: int = 2000) -> str:
    """``value`` as printable text; a vault handle is shown as hidden."""

    value = jsonable(value)
    if isinstance(value, dict) and "amount" in value:
        value = f"{value.get('currency', '')} {value['amount']}".strip()
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = _HANDLE.sub("\u2022\u2022\u2022\u2022", text)
    text = "".join(c.encode("unicode_escape").decode("ascii")
                   if unicodedata.category(c)[0] in "CZ" and c not in " \n" else c for c in text)
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def value_name(name: str) -> str:
    return shown(_BINDING.sub("", name) or "answer", 120)


def _plain(line: str) -> str:
    return _RUNG.sub(r" (\1)", line)


def _fields(value: Mapping[str, Any]) -> str:
    """The plain fields of an object (amounts included); when it has none, those of its first object."""

    plain = {k: v for k, v in value.items()
             if v not in (None, "", [], {}) and (not isinstance(v, (dict, list)) or "amount" in v)}
    if not plain:
        nested = next((v for v in value.values() if isinstance(v, dict) and v), None)
        return _fields(nested) if nested else shown(value, 200)
    return " \u00b7 ".join(f"{k}: {shown(v, 80)}" for k, v in plain.items())


def preview(value: Any) -> str:
    """A value read from a site in one short line: rows are counted, an object is listed by field."""

    value = jsonable(value)
    if isinstance(value, dict):
        rows = next((v for v in value.values() if isinstance(v, list) and v and isinstance(v[0], dict)), None)
        if rows is not None:
            return shown(f"{len(rows)} row{'' if len(rows) == 1 else 's'}, first \u2014 {_fields(rows[0])}", 300)
        inner = value.get("values")
        if isinstance(inner, dict):
            value = inner
        return shown(_fields(value), 300) if value else "nothing"
    if isinstance(value, list) and value and isinstance(value[0], dict):
        return shown(f"{len(value)} row{'' if len(value) == 1 else 's'}, first \u2014 {_fields(value[0])}", 300)
    return shown(value, 300)


def safe_goal(goal: str) -> str:
    """A goal as it may be displayed: anything secret-looking is hidden first."""

    return shown(protect_goal(goal, Vault())[0])


def kind_of(record: PauseRecord) -> str:
    """What the person can do with a card: ``approve``, ``question``, ``site`` or ``stop``."""

    card = record.card
    if card.reason in APPROVALS:
        return "approve"
    if card.reason is PauseReason.CLARIFICATION:
        return "question"
    if (card.reason in (PauseReason.AUTHENTICATION, PauseReason.HUMAN_CHECK) and card.sign_in_url
            and not card.asked_by.outside):
        return "site"
    return "stop"


def card_digest(record: PauseRecord) -> str:
    """The exact card version on screen; an answer must name it."""

    body = canonical_json({"card": record.card.model_dump(mode="json"), "id": record.id,
                           "version": record.version, "expires": record.expires_at.isoformat()})
    return hashlib.sha256(body).hexdigest()


def card_view(record: PauseRecord) -> dict[str, Any]:
    card = record.card
    lines = []
    for line in card.lines:
        source = "the caller" if line.from_caller else SOURCES.get(line.source.value) if line.source else ""
        lines.append({"label": shown(line.label).replace("_", " "), "value": shown(line.value), "source": source or "",
                      "previous": shown(line.previous) if line.previous is not None else None})
    return {
        "pause": record.id,
        "version": record.version,
        "digest": card_digest(record),
        "kind": kind_of(record),
        "reason": card.reason.value,
        "label": REASONS.get(card.reason, card.reason.value),
        "title": shown(card.title),
        "site": shown(card.site),
        "action": shown(card.action),
        "question": shown(card.question) if card.question else "",
        "options": [shown(o) for o in card.options],
        "side_effect": card.side_effect.value if card.side_effect else "",
        "lines": lines,
        "asked_by": shown(card.asked_by.caller) if card.asked_by.outside else "",
        "expires_at": record.expires_at.isoformat(),
    }


# -- the plan ------------------------------------------------------------------


def _ref(value: Any) -> str:
    kind = getattr(value, "type", None)
    if kind == "literal":
        return shown(value.value, 80)
    if kind == "var":
        return value.name + "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in value.path)
    if kind == "goal":
        return f"your goal\u2019s {value.key.replace('_', ' ')}"
    return "\u2022\u2022\u2022\u2022" if kind == "secret" else shown(value, 80)


def _condition(cond: Any) -> str:
    if cond.clauses:
        return f" {cond.op} ".join(_condition(c) for c in cond.clauses)
    parts = [_ref(cond.left) if cond.left is not None else "", cond.op.replace("_", " "),
             _ref(cond.right) if cond.right is not None else ""]
    return " ".join(p for p in parts if p)


def plan_lines(program: PlanProgram, commands: Mapping[str, Capability]) -> list[dict[str, Any]]:
    """The plan as numbered steps in plain words, nested blocks indented."""

    lines: list[dict[str, Any]] = []

    def add(text: str, depth: int, kind: str, **extra: Any) -> None:
        lines.append({"text": shown(text, 300), "depth": depth, "kind": kind, **extra})

    def block(ops: Any, depth: int) -> None:
        for op in ops:
            if isinstance(op, CallOp):
                command = commands.get(op.cap)
                name = command.name if command else op.cap
                args = ", ".join(f"{k}: {_ref(v)}" for k, v in op.args.items())
                write = bool(command and command.side_effect.is_write)
                add(f"{name}({args})", depth, "change" if write else "read", capability=op.cap,
                    effect=command.side_effect.value if command and write else "")
            elif isinstance(op, ObserveOp):
                of = f" from {_ref(op.question.of)}" if op.question.of else ""
                add(f"{op.question.question or op.question.expect}{of}", depth, "pick")
            elif isinstance(op, HumanOp):
                target = getattr(op.step.target, "name", "") if op.step.target else ""
                add(f"{op.step.verb.value} {target}".strip(), depth, "page")
            elif isinstance(op, IfOp):
                add(f"if {_condition(op.cond)}", depth, "if")
                block(op.then, depth + 1)
                if op.otherwise:
                    add("otherwise", depth, "if")
                    block(op.otherwise, depth + 1)
            elif isinstance(op, ForEachOp):
                add(f"for each {op.item} in {_ref(op.over)}, at most {op.max}", depth, "each")
                block(op.body, depth + 1)
            elif isinstance(op, PauseOp):
                add(f"{REASONS.get(op.reason, op.reason.value)}: you decide", depth, "ask")
            elif isinstance(op, DoneOp):
                add(op.answer.text, depth, "done")
            elif isinstance(op, SubOp):
                add("a smaller task", depth, "sub")

    block(program.ops, 0)
    return lines


# -- the run -------------------------------------------------------------------

_QUIET = frozenset({EventType.WAIT})  # pacing waits are routine, not progress


def activity(event: Event) -> dict[str, Any] | None:
    """One progress line of a run, or None when it says nothing new."""

    if event.type in _QUIET or not event.line or event.line.startswith("illegal "):  # the kernel's own bookkeeping
        return None
    return {"at": event.at.isoformat(), "kind": event.type.value, "text": shown(_plain(redact_text(event.line)), 400)}


def evidence_view(evidence: Evidence) -> dict[str, Any] | None:
    """One value read from a site: what, where, when and how long it holds."""

    if evidence.read_at is None:
        return None
    holds: str | None = None
    if evidence.class_ is not None:
        window = freshness_window(evidence.class_)
        if window > 0:
            holds = (evidence.read_at + timedelta(seconds=window)).isoformat()
    value = evidence.observed.value if evidence.observed.value is not None else evidence.observed.text
    return {
        "id": evidence.id,
        "what": shown(_RUNG.sub("", evidence.action.description or evidence.action.verb), 120),
        "preview": preview(value) if value is not None else "",
        "url": shown(evidence.source.url, 500) if evidence.source.url else "",
        "read_at": evidence.read_at.isoformat(),
        "holds_until": holds,
        "kind": evidence.class_.value.replace("_", " ") if evidence.class_ else "",
    }


# -- commands ------------------------------------------------------------------


def command_view(command: Capability, now: datetime) -> dict[str, Any]:
    record = command.validation
    checked = record.last_verified_at or record.validated_at
    return {
        "id": command.id,
        "name": shown(command.name, 128),
        "description": shown(command.description, 400),
        "params": [shown(p.name) + ("" if p.required else "?") for p in command.params],
        "effect": command.side_effect.value,
        "changes": command.side_effect.is_write,
        "state": record.state.value,
        "usable": not record.is_retired(now),
        "health": round(record.health, 2),
        "source": command.source.value.replace("_", " "),
        "published": command.source.is_published,
        "checked_at": checked.isoformat() if checked else None,
    }
