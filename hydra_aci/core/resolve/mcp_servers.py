"""Tool schemas (MCP and page tools) as typed parameters, and MCP listings as drafts.

Why: MCP and WebMCP describe inputs as a JSON Schema object and add hints that
Hydra may only use to be more careful. A tool that wants a credential as an
argument is not offered: secrets come from the vault, never from a model.
MCP tools stay ``Observed`` (usable for nothing) until the person admits the
server (§12.1.3); their pins are what admission records.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ..ports import SideEffectClassifier
from ..schema import (BadPath, DescriptorState, FieldRef, IdentityMode, McpArg, McpBinding, OutputSchema,
                      Param, SideEffect, Source, SourcePolicy, origin_of, server_id, stricter, tool_pin)
from .effects import classify
from .names import derive_operation
from .records import Draft
from .schemas import field_classes, is_secret_field, resolve, safe_schema, without_credentials
from .text import NAME_MAX, PARAM_DESCRIPTION_MAX, clean, input_name, strip_instructions, words


_PASSWORD_NAME = re.compile(r"(?i)pass(?:word|code|phrase)|(?:^|_)pin(?:$|_)")


def params_from_schema(schema: Any, ref: Callable[[str], FieldRef],
                       *, typed_secrets: bool = False) -> tuple[Param, ...] | None:
    """One parameter per top-level property; ``None`` if a required one is a credential.

    With ``typed_secrets`` a plain text credential is a parameter too, filled only by the vault handle of one
    the person typed in the task (their "set the password to ..."); no model ever sees or writes its value.
    """

    top = resolve(schema, schema) if isinstance(schema, Mapping) else {}
    properties = top.get("properties")
    if not isinstance(properties, Mapping):
        return ()
    required = {str(r) for r in top.get("required") or () if isinstance(r, str)}
    taken: set[str] = set()
    params: list[Param] = []
    for key, sub in list(properties.items())[:64]:
        key = str(key)
        ty, nested = without_credentials(safe_schema(sub, schema))
        secret = is_secret_field(key, sub)
        if typed_secrets and secret and not nested and isinstance(sub, Mapping) and sub.get("type") == "string" \
                and _PASSWORD_NAME.search(key):  # a password, never an API key or a token
            params.append(Param(
                name=input_name(key, taken), ty={"type": "string", "format": "password"}, required=key in required,
                maps_to=(ref(key),), description="a password or code the person typed in the task",
                source_policy=SourcePolicy.GOAL))
            continue
        if secret or nested:  # a credential, or one needed inside: never an argument
            if key in required:
                return None
            continue
        picked = "enum" in ty or key == "id" or key.endswith(("_id", "Id", "ID"))
        description = sub.get("description") if isinstance(sub, Mapping) else ""
        params.append(Param(
            name=input_name(key, taken), ty=ty, required=key in required, maps_to=(ref(key),),
            description=strip_instructions(description, PARAM_DESCRIPTION_MAX)[0],
            source_policy=SourcePolicy.PAGE_OPTION if picked else SourcePolicy.GOAL,
        ))
    return tuple(params)


def output_from_schema(schema: Any) -> OutputSchema:
    if not isinstance(schema, Mapping):
        return OutputSchema()
    checked = safe_schema(schema)
    try:
        return OutputSchema(schema_=checked, classes=field_classes(checked))
    except (BadPath, ValueError):
        return OutputSchema(schema_=checked)


def mcp_effect(own: SideEffect, annotations: Mapping[str, Any]) -> SideEffect:
    """MCP hints only add care: without ``readOnlyHint`` or ``destructiveHint: false`` it may destroy."""

    if annotations.get("readOnlyHint") is True:
        return own
    if annotations.get("destructiveHint") is False:
        return stricter(own, SideEffect.REVERSIBLE)
    return SideEffect.DESTRUCTIVE


def mcp_pins(url: str, tools: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """``name -> tool_pin`` over each tool's raw schema and description."""

    pins: dict[str, str] = {}
    for tool in tools:
        name = str(tool.get("name") or "")
        if name:
            pins[name] = tool_pin(origin_of(url), name, tool.get("inputSchema") or {},
                                  str(tool.get("description") or ""))
    return pins


def mcp_drafts(tools: Sequence[Mapping[str, Any]], *, url: str, classifier: SideEffectClassifier | None = None,
               ) -> tuple[list[Draft], dict[str, str], list[str]]:
    """``(drafts, name -> pin, problems)`` for one server's listed tools."""

    drafts: list[Draft] = []
    pins: dict[str, str] = {}
    problems: list[str] = []
    for tool in tools:
        name = str(tool.get("name") or "")
        if not name or len(name) > NAME_MAX or name != clean(name, NAME_MAX):
            problems.append(f"mcp: unusable tool name {clean(name, 80)!r}")
            continue
        try:
            pins[name] = mcp_pins(url, [tool])[name]
            draft = _mcp_draft(tool, name, url=url, pin=pins[name], classifier=classifier)
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            problems.append(f"mcp:{name}: {clean(error, 200)}")
            continue
        if draft is None:
            problems.append(f"mcp:{name}: asks for a credential as an argument")
        else:
            drafts.append(draft)
    return drafts, pins, problems


def _mcp_draft(tool: Mapping[str, Any], name: str, *, url: str, pin: str,
               classifier: SideEffectClassifier | None) -> Draft | None:
    description, flagged = strip_instructions(tool.get("description") or tool.get("title") or "")
    schema = tool.get("inputSchema") or {}
    params = params_from_schema(schema, lambda key: McpArg(name=key), typed_secrets=True)
    if params is None:
        return None
    annotations = tool.get("annotations") or {}
    own = classify(classifier, name=name, text=description, params=[p.name for p in params], hints=annotations)
    effect = mcp_effect(own, annotations)
    if not effect.is_write:  # only a change, which is always shown to the person, may carry a password
        params = params_from_schema(schema, lambda key: McpArg(name=key))
        if params is None:
            return None
    verb, entity, variant = derive_operation(name, write=effect.is_write, filtered=bool(params),
                                             inputs=tuple(p.name for p in params))
    personal = words(name)[:1] == ["my"]
    tags = ("unadmitted",) + (("flagged-description",) if flagged else ())
    return Draft(
        source=Source.MCP, name=name, verb=verb, entity=entity, side_effect=effect, location=url,
        description=description, params=params, output=output_from_schema(tool.get("outputSchema")),
        binding=McpBinding(server=server_id(url), tool=name),
        identity=IdentityMode.PERSON_SESSION if effect.is_write or personal else IdentityMode.AGENT,
        state=DescriptorState.OBSERVED, origins=(url,), tags=tags, variant=variant, pin=pin,
    )
