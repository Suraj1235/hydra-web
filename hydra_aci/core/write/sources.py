"""Every written value comes from a source its parameter allows (§14.7, §17.3).

Why a table: "a value with no source is never invented". The plan check refuses
unsourced fields before a plan runs; this is the second, independent check at
the write, on the values actually about to be sent.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from jsonschema import Draft202012Validator

from ..ports import BoundArg
from ..schema import Caller, Capability, SourcePolicy, is_credential_name, jsonable, thaw_json
from .errors import NeedsValue, UnsourcedValue

__all__ = ["ALLOWED", "check_sources", "one_time_secret"]

_S = SourcePolicy
# Parameter policy -> the sources an argument may claim. A stronger source than the
# policy asks for is fine (the person's own answer); a weaker one never is.
ALLOWED: Mapping[SourcePolicy, frozenset[SourcePolicy]] = {
    _S.GOAL: frozenset({_S.GOAL, _S.CALLER, _S.PERSON_ASK}),
    _S.PAGE_OPTION: frozenset({_S.PAGE_OPTION, _S.GOAL, _S.CALLER, _S.PERSON_ASK, _S.PERSON_SAVED}),
    _S.PERSON_SAVED: frozenset({_S.PERSON_SAVED, _S.PERSON_ASK, _S.GOAL, _S.CALLER}),
    _S.PERSON_ASK: frozenset({_S.PERSON_ASK, _S.GOAL, _S.CALLER}),
    _S.MODEL_CHOICE: frozenset(_S),
    _S.CALLER: frozenset({_S.CALLER, _S.GOAL, _S.PERSON_ASK}),
}
_ONE_TIME = re.compile(r"(^|_)(otp|one_time_code|mfa|totp|pin|cvv|cvc|verification_code|security_code)($|_)", re.I)


def one_time_secret(name: str) -> bool:
    """A code only the person holds: never from a goal, a caller or a page."""

    return _ONE_TIME.search(re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)) is not None


def _empty(arg: BoundArg) -> bool:
    return arg.handle is None and (arg.value is None or arg.value == "")


def check_sources(capability: Capability, args: Mapping[str, BoundArg], asked_by: Caller, *,
                  trusted: frozenset[str] = frozenset()) -> None:
    """Raise unless every argument is allowed and every required one present.

    ``trusted`` names arguments Hydra took from its own ledger and read-back
    (an order id for the cancel that undoes it), which no parameter policy describes.
    """

    params = {p.name: p for p in capability.params}
    unknown = sorted(set(args) - set(params))
    if unknown:
        raise UnsourcedValue(f"{capability.name} takes no {', '.join(unknown)}; nothing extra is sent")
    missing = tuple(p.name for p in capability.params if p.required and (p.name not in args or _empty(args[p.name])))
    if missing:
        raise NeedsValue(missing)
    for name, arg in args.items():
        param = params[name]
        if arg.handle is None and arg.value is not None and is_credential_name(name):
            raise UnsourcedValue(f"{name} is a secret and is passed only as a vault handle")
        if name in trusted:
            continue
        if arg.source is _S.CALLER and not asked_by.outside:
            raise UnsourcedValue(f"{name} claims a caller, but you asked")
        if arg.source is _S.GOAL and asked_by.outside:
            raise UnsourcedValue(f"{name} comes from {asked_by.caller}'s goal, not your words")
        if arg.source is _S.PAGE_OPTION and not arg.evidence:
            raise UnsourcedValue(f"{name} is a page option with no record of the page offering it")
        # A row the model chose from what the site offers is still an offered option (SAF-112); the
        # card says the model chose it (SAF-114).
        offered = arg.source is _S.MODEL_CHOICE and param.source_policy is _S.PAGE_OPTION and arg.evidence
        # A tool program, fixed from the person's words, may fill a field from a result (plan/script.py holds
        # destinations to the person's words or a source they name); the write pauses showing where from.
        planned = arg.planned and bool(arg.evidence) and param.source_policy is not _S.PERSON_ASK
        if not (offered or planned) and arg.source not in ALLOWED[param.source_policy]:
            raise UnsourcedValue(f"{name} must come from {param.source_policy.value}, not {arg.source.value}")
        if one_time_secret(name) and arg.source is not _S.PERSON_ASK:
            raise UnsourcedValue(f"{name} is a code only you can give")
        if arg.handle is None and arg.value is not None:
            errors = list(Draft202012Validator(thaw_json(param.ty)).iter_errors(jsonable(arg.value)))
            if errors:
                raise UnsourcedValue(f"{name} does not fit what the command takes: {errors[0].message[:200]}")
