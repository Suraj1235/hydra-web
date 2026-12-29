"""Which live element a descriptor names (§11.5, BUILD decision 3).

Why more than the doc's weighted score: in report 10 §2.6 the bare .55/.25/.20
thresholds bound the wrong neighbour after a removal, on writes too. So:

* a **frame gate**: an element of another site's frame (ad, widget, payment) never
  stands for one of the page's own, and the reverse;
* a **row-key gate**: a candidate from another record scores zero;
* for **writes**, the same folded name, or an identical target that no other
  element on the page shares;
* an **opposite-pair veto** and a **number guard**, because "Accept all" and
  "Reject all", or "09:00" and "10:00", look alike to any lexical measure.

Only what the recorded descriptor holds is compared and weighted (report 10
measured renormalising as the best read policy), so a partial descriptor from a
plan is not penalised for what it never said. An element with neither name nor
target cannot bind on context alone. When in doubt, no element binds.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from ..schema import ElementDescriptor, constants, element_score, meets_binding_threshold

ROW_KEY_GATE = 0.75
FRAME_ATTR = "frame"  # the other site a frame element belongs to; absent on the page's own
PRESENT_FLOOR = 0.45  # below: clearly not there; between this and .62: cannot tell
DIFFERENT_NUMBERS_CAP = 0.4

_ROLE_CLASSES: tuple[frozenset[str], ...] = (
    frozenset({"button", "link", "menuitem", "tab", "clickable"}),
    frozenset({"textbox", "searchbox", "combobox", "spinbutton"}),
    frozenset({"checkbox", "switch"}),
    frozenset({"listbox", "combobox"}),
    frozenset({"slider", "spinbutton"}),
    frozenset({"menuitem", "menuitemcheckbox", "menuitemradio", "option"}),
    frozenset({"cell", "gridcell", "columnheader", "rowheader"}),
    frozenset({"dialog", "alertdialog"}),
    frozenset({"status", "alert"}),
    frozenset({"table", "grid"}),
)

# A nameless container ("the table") binds only when it is the one of its kind, and only for reads.
_CONTAINER_ROLES = frozenset({"table", "grid", "list", "listbox", "tablist", "tree", "group", "radiogroup", "form",
                              "region", "navigation", "dialog", "alertdialog", "main"})

# Words that reverse an action. Used only when two names differ.
_ANTONYMS: tuple[tuple[str, str], ...] = (
    ("accept", "reject"), ("accept", "decline"), ("allow", "deny"), ("allow", "block"), ("enable", "disable"),
    ("on", "off"), ("now", "later"), ("keep", "cancel"), ("confirm", "cancel"), ("subscribe", "unsubscribe"),
    ("follow", "unfollow"), ("add", "remove"), ("add", "delete"), ("show", "hide"), ("yes", "no"), ("buy", "sell"),
    ("save", "delete"), ("archive", "delete"), ("keep", "delete"), ("keep", "remove"), ("increase", "decrease"),
    ("next", "previous"), ("open", "close"), ("lock", "unlock"), ("mute", "unmute"), ("block", "unblock"),
    ("oui", "non"), ("ja", "nein"), ("accepter", "refuser"), ("akzeptieren", "ablehnen"), ("aceptar", "rechazar"),
)

# Parenthesised counters ("Cart (2)") change on their own and are not identity.
_COUNTER = re.compile(r"\(\s*\d+\s*\)")
_WORD = re.compile(r"\w+")


def fold(text: str | None) -> str:
    """Case-, width- and punctuation-insensitive form of a label."""

    return " ".join(_WORD.findall(unicodedata.normalize("NFKC", text or "").casefold()))


def _grams(text: str) -> set[str]:
    padded = f"  {text} "
    return {padded[i : i + 3] for i in range(len(padded) - 2)}


def numbers(text: str) -> Counter[str]:
    return Counter(re.findall(r"\d+", _COUNTER.sub(" ", text)))


def lexical(a: str | None, b: str | None) -> float:
    """Token Jaccard or trigram Dice, whichever is higher; exact only when equal.

    Different numbers cap the similarity below :data:`PRESENT_FLOOR`: two times,
    rows or order ids are different things, not "almost the same".
    """

    fa, fb = fold(a), fold(b)
    if not fa or not fb:
        return 1.0 if fa == fb else 0.0
    if fa == fb:
        return 1.0
    ta, tb = set(fa.split()), set(fb.split())
    jaccard = len(ta & tb) / len(ta | tb)
    ga, gb = _grams(fa), _grams(fb)
    dice = 2 * len(ga & gb) / (len(ga) + len(gb))
    score = min(0.99, max(jaccard, dice))
    if numbers(a or "") != numbers(b or ""):
        return min(score, DIFFERENT_NUMBERS_CAP)
    return score


def antonyms(a: str | None, b: str | None) -> bool:
    ta, tb = set(fold(a).split()), set(fold(b).split())
    only_a, only_b = ta - tb, tb - ta
    return any((x in only_a and y in only_b) or (y in only_a and x in only_b) for x, y in _ANTONYMS)


def role_compatible(a: str, b: str) -> bool:
    return a == b or any(a in group and b in group for group in _ROLE_CLASSES)


def compatible_roles(role: str) -> frozenset[str]:
    """Every role that can stand for ``role``."""

    return frozenset({role}).union(*(group for group in _ROLE_CLASSES if role in group))


def same_frame_site(a: ElementDescriptor, b: ElementDescriptor) -> bool:
    return a.attrs.get(FRAME_ATTR) == b.attrs.get(FRAME_ATTR)


def identity_target(descriptor: ElementDescriptor) -> str | None:
    """A link or form action, else the field's own stable identifier."""

    if descriptor.target:
        return f"url:{descriptor.target}"
    attrs = descriptor.attrs
    for key in ("data-testid", "data-test", "name", "id"):
        if attrs.get(key):
            return f"{key}:{attrs[key]}:{attrs.get('type', '')}"
    if attrs.get("autocomplete") not in (None, "off", "on"):
        return f"autocomplete:{attrs['autocomplete']}"
    return None


def target_similarity(a: str | None, b: str | None) -> float | None:
    """1 for the same target, .8 for the same path, else token overlap; None if neither."""

    if a is None and b is None:
        return None
    if a is None or b is None:
        return 0.0
    if a == b:
        return 1.0
    kind_a, _, value_a = a.partition(":")
    kind_b, _, value_b = b.partition(":")
    if kind_a != kind_b:
        return 0.0
    if value_a.split("?")[0] == value_b.split("?")[0] and numbers(value_a) == numbers(value_b):
        return 0.8
    ta, tb = set(_WORD.findall(value_a.lower())), set(_WORD.findall(value_b.lower()))
    score = 0.6 * len(ta & tb) / max(len(ta | tb), 1)
    return min(score, 0.3) if numbers(value_a) != numbers(value_b) else score


def context_similarity(old: ElementDescriptor, new: ElementDescriptor) -> float | None:
    parts: list[tuple[float, float]] = []
    if old.region:
        parts.append((0.3, 1.0 if old.region == new.region else lexical(old.region, new.region) * 0.8))
    if old.row_key:
        parts.append((0.6, lexical(old.row_key, new.row_key)))
    if old.near:
        a, b = {fold(x) for x in old.near}, {fold(x) for x in new.near}
        parts.append((0.1, len(a & b) / max(len(a | b), 1)))
    if not parts:
        return None
    return sum(weight * value for weight, value in parts) / sum(weight for weight, _ in parts)


def similarity(old: ElementDescriptor, new: ElementDescriptor) -> float:
    """The doc's weighted score after the row-key gate and the opposite-pair veto."""

    if not role_compatible(old.role, new.role) or not same_frame_site(old, new):
        return 0.0
    if old.row_key and lexical(old.row_key, new.row_key) < ROW_KEY_GATE:
        return 0.0
    old_target, new_target = identity_target(old), identity_target(new)
    target = target_similarity(old_target, new_target) if old_target is not None else None
    name: float | None = None
    if old.name:
        name = lexical(old.name, new.name)
        if fold(old.name) != fold(new.name) and (target is None or target < 0.8) and antonyms(old.name, new.name):
            return 0.0
    context = context_similarity(old, new)
    parts = {"name": name, "target": target, "context": context}
    present = {key: value for key, value in parts.items() if value is not None}
    if not present:
        return 0.0
    weights = element_score(float("name" in present), float("target" in present), float("context" in present))
    score = element_score(*(present.get(key, 0.0) for key in ("name", "target", "context"))) / weights
    if name is None and target is None:
        return min(score, PRESENT_FLOOR)  # context alone never names an element
    return min(1.0, score)


@dataclass(frozen=True)
class Match:
    index: int | None  # None: abstain
    best: float
    margin: float
    ranked: tuple[tuple[int, float], ...]  # (candidate index, score), best first
    reason: str


def _write_allowed(old: ElementDescriptor, new: ElementDescriptor, targets: Counter[str]) -> bool:
    if old.name and fold(old.name) == fold(new.name):
        return True
    if antonyms(old.name, new.name):
        return False
    target = identity_target(new)
    return target is not None and target == identity_target(old) and targets[target] == 1


def bind(old: ElementDescriptor, candidates: Sequence[ElementDescriptor], *, write: bool) -> Match:
    """Bind ``old`` to one candidate, or abstain (below score, or inside margin)."""

    if old.name is None and identity_target(old) is None and old.row_key is None:
        only = [i for i, c in enumerate(candidates) if c.role == old.role and (old.region in (None, c.region))
                and same_frame_site(old, c)]
        if not write and old.role in _CONTAINER_ROLES and len(only) == 1:
            return Match(only[0], 0.7, 0.7, ((only[0], 0.7),), "the only container of its kind")
        return Match(None, 0.0, 0.0, (), "a role alone names nothing")
    targets = Counter(t for t in (identity_target(c) for c in candidates) if t)
    scored = sorted(((similarity(old, c), i) for i, c in enumerate(candidates)), key=lambda p: (-p[0], p[1]))
    ranked = tuple((i, round(s, 4)) for s, i in scored[:5] if s > 0)
    if not scored or scored[0][0] <= 0:
        return Match(None, 0.0, 0.0, ranked, "no candidate passes the gates")
    best, index = scored[0]
    second = scored[1][0] if len(scored) > 1 else 0.0
    margin = best - second
    if write and not _write_allowed(old, candidates[index], targets):
        return Match(None, best, margin, ranked, "a write needs the same name or an identical, unshared target")
    if not meets_binding_threshold(best, second, write=write):
        needed = constants.BIND_SCORE_WRITE if write else constants.BIND_SCORE_READ
        reason = "ambiguous: two candidates are too close" if best >= needed else "below the binding threshold"
        return Match(None, best, margin, ranked, reason)
    return Match(index, best, margin, ranked, "bound")


def presence(old: ElementDescriptor, candidates: Sequence[ElementDescriptor]) -> float:
    """How clearly ``old`` is on the page: the best score, role alone allowed."""

    if old.name is None and identity_target(old) is None and old.row_key is None:
        matching = [c for c in candidates if role_compatible(old.role, c.role) and same_frame_site(old, c)
                    and (old.region is None or (c.region or "").endswith(old.region.split(" > ")[-1]))]
        return 1.0 if matching else 0.0
    return max((similarity(old, c) for c in candidates), default=0.0)
