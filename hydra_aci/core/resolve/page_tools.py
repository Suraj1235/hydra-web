"""WebMCP tools the page registered, as L4 drafts (§12.1.3, §12.1.4).

Why: page tools are page code, not a server: no admission, but their words are
quoted only, their hints only add care, third-party tools are not offered, and
a tool is run as a read only where the page's hint *and* Hydra's reading agree.
Both annotation spellings are read (Chrome's ``readOnlyHint``/
``consequentialHint`` and the draft's ``effectHint``).
"""

from __future__ import annotations

from collections.abc import Sequence

from ..ports import SideEffectClassifier, WebMcpTool
from ..schema import (IdentityMode, McpArg, SideEffect, Source, WebMcpBinding, constants, origin_of, site_key,
                      stricter, tool_pin)
from .effects import classify
from .mcp_servers import output_from_schema, params_from_schema
from .names import derive_operation
from .records import Draft
from .text import NAME_MAX, clean, strip_instructions, words


def page_tool_drafts(tools: Sequence[WebMcpTool], *, page_url: str, identity: IdentityMode = IdentityMode.AGENT,
                     classifier: SideEffectClassifier | None = None,
                     ) -> tuple[list[Draft], dict[str, str], list[str]]:
    """``(drafts, name -> pin, problems)`` for the tools one page registered."""

    drafts: list[Draft] = []
    pins: dict[str, str] = {}
    problems: list[str] = []
    for tool in list(tools)[: constants.WEBMCP_TOOLS_PER_PAGE]:
        try:
            _page_tool(tool, page_url, identity, classifier, drafts, pins, problems)
        except (ValueError, TypeError, KeyError, AttributeError) as error:  # one tool, not the page
            problems.append(f"webmcp:{clean(tool.name, 80)}: {clean(error, 200)}")
    return drafts, pins, problems


def _page_tool(tool: WebMcpTool, page_url: str, identity: IdentityMode, classifier: SideEffectClassifier | None,
               drafts: list[Draft], pins: dict[str, str], problems: list[str]) -> None:
    name = tool.name
    if not name or len(name) > NAME_MAX or name != clean(name, NAME_MAX):
        problems.append(f"webmcp: unusable tool name {clean(name, 80)!r}")
        return
    annotations = dict(tool.annotations or {})
    if annotations.get("debugging"):
        problems.append(f"webmcp:{name}: a debugging tool is never offered")
        return
    try:
        origin = origin_of(tool.origin or page_url)
        third_party = tool.third_party or site_key(origin) != site_key(page_url)
        pin = tool_pin(origin, name, tool.input_schema, tool.description)
    except ValueError as error:
        problems.append(f"webmcp:{name}: {clean(error, 200)}")
        return
    if third_party:
        problems.append(f"webmcp:{name}: registered by another origin, not offered")
        return
    description, flagged = strip_instructions(tool.description)
    params = params_from_schema(tool.input_schema, lambda key: McpArg(name=key))
    if params is None:
        problems.append(f"webmcp:{name}: asks for a credential as an argument")
        return
    # "readOnlyHint: false" is MCP's "may destroy" rule; WebMCP has no destructiveHint, so it is not passed on.
    hints = {k: v for k, v in annotations.items() if not (k == "readOnlyHint" and v is False)}
    own = classify(classifier, name=name, text=description, params=[p.name for p in params], hints=hints)
    hint = annotations.get("effectHint")
    says_read = annotations.get("readOnlyHint") is True or hint == "none"
    effect = own if own.is_write or says_read else SideEffect.REVERSIBLE
    if hint == "modifies":
        effect = stricter(effect, SideEffect.REVERSIBLE)
    consequential = annotations.get("consequentialHint") is True or hint == "consequential"
    if consequential:  # the site asks that the person decide: a class that always pauses
        effect = stricter(effect, SideEffect.SEND)
    untrusted = annotations.get("untrustedContentHint") or annotations.get("outputTrustHint") == "untrusted"
    tags = tuple(tag for tag, on in (("untrusted-output", untrusted), ("consequential", consequential),
                                     ("flagged-description", flagged)) if on)
    verb, entity, variant = derive_operation(name, write=effect.is_write, filtered=bool(params),
                                             inputs=tuple(p.name for p in params))
    pins[name] = pin
    personal = words(name)[:1] == ["my"]
    drafts.append(Draft(
        source=Source.WEBMCP, name=name, verb=verb, entity=entity, side_effect=effect, location=page_url,
        description=description, params=params,
        output=output_from_schema(annotations.get("outputSchema")),
        binding=WebMcpBinding(origin=origin, tool=name, declarative=tool.declarative),
        identity=IdentityMode.PERSON_SESSION if personal else identity,
        origins=(origin,), tags=tags, variant=variant, pin=pin,
    ))
