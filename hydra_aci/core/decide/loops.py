"""The loop chooser (§13.3.1, SPN-19/21): which of the seven loops a node enters.

Why rules: the choice must take under 100 ms before anything runs, and each
choice has a one-line reason the person reads on the run's first line. It weighs
what is asked (one value, a comparison, a write and its class), how familiar the
site is (saved commands, their health, the profile's age) and may pick a harder
loop than the words imply ("cheapest flight to Lisbon" names no site, so it is
research before it is a procedure).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime, timezone

from ..ports import LoopChoice
from ..schema import Capability, FormBinding, Loop, OfferLevel, OperationVerb, SideEffect, SiteProfile, constants
from .intent import Intent, goal_intent
from .lexicon import english_terms
from .text import content_terms, fold, similarity

_BUILD = re.compile(r"(?<![a-z])(?:(?:make|create|build|teach|record|save)\s+(?:a |an |me a |this as a |it as a )?"
                    r"(?:new )?(?:command|workflow|shortcut|routine|tool|recipe)|automate|crea un atajo|"
                    r"erstelle einen befehl)(?![a-z])")
_COMPARE = re.compile(r"(?<![a-z])(?:cheapest|best|compare|comparison|versus|vs|which (?:is|of)|across|any site|"
                      r"anywhere|mas barat[oa]|comparar|compara|moins chere?|comparer|gunstigste[ns]?|vergleiche?n?|"
                      r"piu economic[oa]|confronta|mais barat[oa])(?![a-z])|सबसे सस्त|तुलना|最安|比較|最便宜|比较|비교")
_URL_HOST = re.compile(r"https?://([^/\s:]+)")
_DOMAIN = re.compile(r"(?<![\w@./])(?:[a-z0-9-]+\.)+(?:com|org|net|io|ch|de|fr|es|it|uk|in|jp|cn|app|dev|example|"
                     r"test|co|ai|info|shop|store|travel)(?![\w-])")
_WIZARD = re.compile(r"(?<![a-z])(?:apply|application|fill (?:in|out)|sign up|register|enrol|enroll|onboard|claim|"
                     r"file a|step by step|wizard)(?![a-z])")
_ONE_VALUE = re.compile(r"(?<![a-z])(?:what(?:'s| is| time| does)|how much|how many|is .{1,60}? (?:in stock|open|"
                        r"available)|status of|when (?:is|does)|where is|cuanto|cuantos|cual es|a que hora|combien|"
                        r"a quelle heure|wie viel|wie viele|wann|quanto|quanti|que horas)(?![a-z])"
                        r"|कितन|कब|いくら|何時|いつ|多少|什么时候|几点|怎么样|如何|どう|얼마|언제")
_FORM_VERBS = frozenset({OperationVerb.CREATE, OperationVerb.SUBMIT})  # a saved command that can fill the form
_FORM_WORDS = frozenset({"apply", "application", "register", "sign", "up", "fill", "form", "claim", "file"})
_STAKES = frozenset({SideEffect.FINANCIAL, SideEffect.IDENTITY})


def _named_sites(goal: str, commands: Sequence[Capability], profile: SiteProfile | None) -> set[str]:
    """Sites the goal points at: links, domains, or a saved site's own name."""

    folded = fold(goal)
    found = set(_URL_HOST.findall(goal)) | set(_DOMAIN.findall(goal.casefold()))
    for site in {c.site for c in commands} | ({profile.site} if profile else set()):
        label = site.split(".")[0]
        if len(label) >= 4 and re.search(rf"(?<!\w){re.escape(label)}(?!\w)", folded):
            found.add(site)
    return found


def _relevant(goal: str, commands: Sequence[Capability]) -> list[Capability]:
    wanted = content_terms(goal) | content_terms(" ".join(english_terms(goal)))
    scored = []
    for command in commands:
        text = f"{command.name} {command.description} {command.op_key.entity} {' '.join(command.intent_tags)}"
        text = text.replace("_", " ")
        overlap = len(wanted & content_terms(text))
        if overlap or any(tag and fold(tag) in fold(goal) for tag in command.intent_tags):
            scored.append((overlap + similarity(goal, text), command))
    return [c for _, c in sorted(scored, key=lambda pair: (-pair[0], pair[1].name))]


def choose_loop(goal: str, *, profile: SiteProfile | None, commands: Sequence[Capability],
                now: datetime | None = None, ranked: Sequence[Capability] | None = None,
                intent: Intent | None = None) -> LoopChoice:
    """``ranked`` (the retriever's best commands) stands in for word overlap when given."""

    now = now or datetime.now(timezone.utc)
    text = fold(goal)
    intent = intent or goal_intent(goal)
    writes = intent.requested
    sites = _named_sites(goal, commands, profile)
    compare = bool(_COMPARE.search(text))
    if _BUILD.search(text):
        return LoopChoice(Loop.BUILD, "building a new command, as you asked")
    if compare and len(sites) >= 2:
        return LoopChoice(Loop.RESEARCH, "researching: comparing several sites")
    if compare and not sites and profile is None and not writes:
        return LoopChoice(Loop.RESEARCH, "researching: no site is named, so sources are compared first")
    if profile is None and not commands:
        return LoopChoice(Loop.EXPLORE, "exploring: this site has not been seen before")
    matching = list(ranked[:3]) if ranked else _relevant(goal, commands)[:3]
    if not matching:
        return LoopChoice(Loop.EXPLORE, "exploring: no saved command covers this yet")
    levels = [c.validation.offer_level(now) for c in matching]
    if all(level in (OfferLevel.DEMOTED, OfferLevel.RETIRED) or c.validation.health < constants.HEALTH_DEMOTE_BELOW
           for c, level in zip(matching, levels, strict=True)):
        return LoopChoice(Loop.REPAIR, "repairing: the saved command stopped working")
    validated = [c for c, level in zip(matching, levels, strict=True) if level is OfferLevel.VALIDATED]
    if not validated and profile is not None and profile.is_stale(now):
        return LoopChoice(Loop.EXPLORE, "exploring: what was saved about this site is old")
    # A publisher's own write is a routine already (L4), and so is the site's own form, prepared and paused by
    # the write protocol: both are planned, never stepped through.
    covered_writes = {c.side_effect for c in validated} | {
        c.side_effect for c, level in zip(matching, levels, strict=True)
        if (c.source.is_published or isinstance(c.binding, FormBinding))
        and level not in (OfferLevel.DEMOTED, OfferLevel.RETIRED)}
    asked = content_terms(goal) - _FORM_WORDS
    form = _WIZARD.search(text) and not any(
        c.side_effect.is_write and c.op_key.verb in _FORM_VERBS
        and asked & content_terms(f"{c.name} {c.op_key.entity}".replace("_", " ")) for c in validated)
    if form or (writes and not writes & covered_writes and writes & _STAKES):
        return LoopChoice(Loop.NEGOTIATE, "working through the site's form step by step: no saved routine yet")
    if not writes and _ONE_VALUE.search(text) and not compare:
        return LoopChoice(Loop.PROBE, "reading one value with a saved command" if validated
                          else "checking one value with an unvalidated command")
    if validated:
        return LoopChoice(Loop.PROCEDURE, "running your saved routine for this site")
    return LoopChoice(Loop.PROCEDURE, "running an unvalidated routine; any change will ask you first")
