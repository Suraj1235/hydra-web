"""Whether a run that looks verified did what was asked: every action, every answer field, on the question.

Why: a read that passed says nothing about the booking the goal asked for. A run
with an unmet request is not ``done`` and teaches nothing.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from os.path import commonprefix

from .decide.intent import Action, act_labels, goal_intent, is_basket_step, same_act
from .decide.lang import languages
from .decide.text import content_terms
from .schema import Capability, SideEffect, TimedValue, WriteState
from .contents import NOTE_WORDS, asked_contents, written_kind
from .filling import part_for_total
from .surfaces.answer import typed_answer
from .spine.state import RunState
from .spine.textread import ID_ASKED

_REV, _SEND, _ID, _FIN, _DEL = (SideEffect.REVERSIBLE, SideEffect.SEND, SideEffect.IDENTITY,
                                SideEffect.FINANCIAL, SideEffect.DESTRUCTIVE)
_ANY = frozenset({_REV, _SEND, _ID, _FIN, _DEL})
#: Which write classes can be the asked action.
_CAN_BE = {"buy": {_FIN, _SEND}, "pay": {_FIN, _SEND}, "book": {_FIN, _SEND, _REV}, "renew": {_FIN, _REV, _SEND},
           "subscribe": {_FIN, _SEND, _ID, _REV}, "remove": {_DEL, _REV, _ID, _SEND}, "send": {_SEND, _REV, _FIN},
           "details": {_ID, _REV, _SEND}, "change": _ANY, "note": _ANY}
_SYNONYMS = {"cost": "price", "spend": "amount", "much": "amount", "cheap": "price", "owe": "balance",
             "used": "usage", "stay": "room"}


def _words(*names: str) -> set[str]:
    return content_terms(" ".join(str(n).replace("_", " ").replace("-", " ").replace(".", " ") for n in names))


def _describes(capability: Capability) -> set[str]:
    return _words(capability.name, capability.op_key.entity, *(p.name for p in capability.params))


def _names_the_act(action: Action, write: Capability) -> bool:
    """Whether the write's own name is compatible with the asked verb; a basket step is never the order."""

    labels = act_labels(write)
    if is_basket_step(labels) and action.kind in ("buy", "pay", "book") and action.word not in ("add", "put"):
        return False
    return same_act(action.word, labels)


def unmet_actions(goal: str, writes: Sequence[Capability]) -> list[str]:
    """The asked actions no confirmed write accounts for; one write accounts for one action."""

    actions = goal_intent(goal).actions
    taken: dict[int, int] = {}  # write index -> action index

    def can(action: Action, write: Capability) -> bool:
        return write.side_effect in _CAN_BE[action.kind] and _names_the_act(action, write) and (
            action.kind != "note" or bool(_describes(write) & _words(*NOTE_WORDS)))

    def assign(index: int, seen: set[int]) -> bool:
        for number, write in enumerate(writes):
            if number in seen or not can(actions[index], write):
                continue
            seen.add(number)
            if number not in taken or assign(taken[number], seen):
                taken[number] = index
                return True
        return False

    both: set[int] = set()  # one press that names two asked acts ("Pay deposit and reserve") does both
    for write in writes:
        said = set(re.findall(r"[a-z]+", str(act_labels(write)).lower()))
        named = {a.word: index for index, a in reversed(list(enumerate(actions)))
                 if index not in both and a.word in said and can(a, write)}
        both.update(sorted(named.values())[1:])

    return [f"the goal asks to {action.word}, but no such action was confirmed"
            for index, action in enumerate(actions) if index not in both and not assign(index, set())]


def unfilled(fields: Sequence[tuple[str, str]], values: Sequence[TimedValue], text: str) -> list[str]:
    """The asked answer fields nothing read can fill."""

    scalars = {name: {"type": kind} for name, kind in fields if kind != "array"}
    filled = set(typed_answer(values, {"properties": scalars}, text))
    listed = any("[" in (v.name or "") or isinstance(v.value, (list, tuple)) for v in values)
    return [f"the answer has no {name}" for name, kind in fields
            if not (listed or typed_answer(values, {"properties": {name: {"type": kind}}}, text)
                    if kind == "array" else name in filled)]


_QUANTITY = re.compile(r"(?i)\b(?:how (?:many|much)|number of|what (?:is|are|was)(?: the)? (?:\w+ )?(?:price|cost|stock))\b")
_FILE = re.compile(r"(?i)^[\w./%-]*\.(?:html?|php|aspx?|jsp)$")
_MARKUP = re.compile(r"<(?:\?xml|!DOCTYPE|[a-zA-Z][\w:-]*[\s/>])", re.IGNORECASE)
_ASKS_LINK = re.compile(r"(?i)\b(?:file|page|link|url|address|path)\b")


def mismatched(goal: str, values: Sequence[TimedValue]) -> list[str]:
    """Values that are no answer: link text, a file name, or no figure where the goal asks how many."""

    shown = [str(v.value).strip() for v in values if isinstance(v.value, str)]
    if any(_MARKUP.match(t) for t in shown):
        return ["the answer is page markup, not what was asked"]
    if any(t.startswith("(") and t.endswith(")") for t in shown):
        return ["the answer is the text of a link, not what was asked"]
    if not _ASKS_LINK.search(goal) and any(_FILE.match(t) for t in shown):
        return ["the answer is a file name, not what was asked"]
    if ID_ASKED.search(goal) and values and not any(re.search(r"\d", str(v.value)) for v in values):
        return ["the goal asks for a number that identifies something, and the answer has none"]
    figures = any(not isinstance(v.value, (str, bool)) or re.search(r"\d|\bnone\b", str(v.value)) for v in values)
    if values and _QUANTITY.search(goal) and not figures:
        return ["the goal asks for a number, and the answer has none"]
    return []


def off_topic(state: RunState, values: Sequence[TimedValue]) -> list[str]:
    """An answer whose commands and rows share no word with the question answers another question.

    Only for a plain question in English: command and field names are English.
    """

    if state.program is None or not values or goal_intent(state.goal).requested or languages(state.goal) != {"en"}:
        return []
    wanted = _words(" ".join(w for w in state.goal.split() if "://" not in w))
    wanted |= {_SYNONYMS[w] for w in wanted if w in _SYNONYMS}
    sources: dict[str, Capability] = {}
    for value in values:
        result = state.env.get((value.name or "").split(".")[0].split("[")[0])
        command = state.commands.get(result.capability or "") if result is not None else None
        if result is None or command is None:
            return []  # computed, the person's own words, or read off a page: not judged here
        sources[command.id] = command
        found = [command.name, command.op_key.entity, *(p.name for p in command.params)]
        found += [str(a.value) for a in result.args.values()]
        for row in [result.values, *result.rows]:
            found += [*row, *(v.value for v in row.values() if isinstance(v.value, str))]
        said = _words(*found)
        if any(w == s or len(commonprefix((w, s))) >= max(4, min(len(w), len(s)) - 1)
               for w in wanted for s in said if not w.isdigit()):
            return []
    names = ", ".join(sorted(c.name for c in sources.values()))
    return [f"what {names} returned does not match the question"] if sources else []


#: "Can you get the post office to hold my mail?", "please have them collect it": a request to have something
#: done, worded with no verb the intent list knows. Reading a page about it is not doing it.
_DELEGATED = re.compile(
    r"(?i)(?:(?:^|[.!?]\s+)|\b(?:can|could|would|will) you (?:please |kindly )?|\bplease )(?:get|have|ask) "
    r"(?!me\b|us\b)(?:[^\s!?]+ ){1,5}?to "
    r"(?!(?:know|see|tell|show|find|check|say|the|a|an|my|our|me|us|date)\b)(?-i:[a-z]+)")
_POLITE = re.compile(r"(?i)\bplease\b|\b(?:can|could|would|will) you\b")


def undone(goal: str, fields: Sequence[tuple[str, str]], writes: Sequence[Capability]) -> list[str]:
    """A request to act that no confirmed change answers, where ``unmet_actions`` cannot name the act."""

    if writes or goal_intent(goal).actions:
        return []
    if _DELEGATED.search(goal) or not fields and not goal_intent(goal).known and _POLITE.search(goal):
        return ["the goal asks to have something done, and nothing was changed"]
    return []


def confirmed_writes(state: RunState) -> list[Capability]:
    found = []
    for entry in state.journal.entries():
        if entry.get("kind") == "write" and entry.get("write_state") == WriteState.CONFIRMED.value:
            command = state.commands.get(str(entry.get("capability")))
            if command is not None:
                found.append(command)
    return found


def unconfirmed(state: RunState) -> list[str]:
    """What the goal asks of a written text, or of a row taken, that code could not confirm."""

    current = (f"unconfirmed:p{state.generation}.", "unconfirmed:sub.")  # a replaced plan's picks do not count
    out: list[str] = []
    checked: set[str] = set()
    for key in state.journal.keys():
        entry = state.journal.get(key) or {}
        if entry.get("kind") == "content":
            checked.add(str(entry.get("what")))
            out += [f"the {entry.get('what')} could not be confirmed to hold {item}" for item in entry["missing"]]
        elif entry.get("kind") == "unconfirmed" and key.startswith(current):
            out.append(str(entry.get("missing")))
    asked = asked_contents(state.goal)
    wrote = {written_kind(c) for c in confirmed_writes(state)}
    out += [f"what the {kind} holds was not checked against the goal" for kind in asked
            if kind in wrote and kind not in checked]
    return list(dict.fromkeys(out))


def unmet(state: RunState, values: Sequence[TimedValue], text: str) -> list[str]:
    """Why a run that would be ``verified`` is not; empty when everything asked is there."""

    if state.journal.get("direct"):  # the caller named the command: there is no request in words to check
        return []
    return [*unmet_actions(state.goal, confirmed_writes(state)),
            *undone(state.goal, state.options.answer_fields, confirmed_writes(state)),
            *unfilled(state.options.answer_fields, values, text), *mismatched(state.goal, values),
            *(f"the answer's {name} is one of the listed figures, not their total"
              for name in part_for_total(state.goal, state.options.answer_fields, values, text)),
            *off_topic(state, values), *unconfirmed(state)]
