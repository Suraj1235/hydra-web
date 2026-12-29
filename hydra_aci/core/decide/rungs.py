"""Route and rung (§12.6, §13.5.1): the highest rung that may carry the step.

Why rules: §13.5.10 runs route and rung on the site profile and the store's
state. A rung is offered only when its binding may be used now; going down
happens on a failed feasibility check (``failed``), never by guessing. When no
rung is left, pixels need a model with eyes, and otherwise the person.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from ..ports import Snapshot, WebMcpTool
from ..schema import (Availability, Binding, Capability, ComponentBinding, DriftLevel, GraphQlBinding, HttpBinding,
                      Layout, McpBinding, OfferLevel, PageBinding, Rung, SiteProfile, Trust, UcpBinding, Use,
                      ValidationRecord, WebMcpBinding, origin_of)

Route = Literal["mcp", "webmcp", "api", "command", "component", "page", "pixels", "person"]


@dataclass(frozen=True)
class RungChoice:
    rung: Rung | None  # None: nothing can carry it; pause for the person
    route: Route
    reason: str
    binding: Binding | None = None
    check_first: bool = False  # unvalidated: run the feasibility check before trusting it


@dataclass(frozen=True)
class _Option:
    rung: Rung
    route: Route
    binding: Binding | None
    record: ValidationRecord
    layout: Layout | None = None


def choose_rung(capability: Capability | None, *, now: datetime, profile: SiteProfile | None = None,
                page: Snapshot | None = None, webmcp_tools: Sequence[WebMcpTool] = (),
                failed: Collection[Rung] = (), reads_images: bool = False,
                found_in_this_run: bool = False) -> RungChoice:
    """The highest usable rung for ``capability`` (None: a bare human step)."""

    if capability is not None and capability.availability is not Availability.RETIRED:
        layout = page.layout if page else None
        for option in sorted(_options(capability, layout), key=lambda o: -o.rung.level):
            if option.rung in failed:
                continue
            choice = _usable(option, capability, now, profile, page, webmcp_tools, found_in_this_run)
            if choice is not None:
                return choice
    human = capability is not None and any(s.human is not None for s in capability.steps)
    if page is not None and Rung.L1 not in failed:
        reason = "following the recorded steps on the page" if human else "acting on the page's own controls"
        return RungChoice(Rung.L1, "page", reason, check_first=True)
    if reads_images and page is not None and Rung.L0 not in failed:
        return RungChoice(Rung.L0, "pixels", "no page control fits; looking at the picture of the page")
    return RungChoice(None, "person", "nothing on this site can carry the step; asking you")


def _options(capability: Capability, layout: Layout | None) -> list[_Option]:
    options = []
    if capability.binding is not None:
        options.append(_Option(capability.rung, _route(capability.binding, capability.rung), capability.binding,
                               capability.validation))
    for alternate in capability.alternate_bindings:
        if layout is None or alternate.layout is None or alternate.layout.same_page_as(layout):
            options.append(_Option(alternate.rung, _route(alternate.binding, alternate.rung), alternate.binding,
                                   alternate.validation, alternate.layout))
    entries = capability.layouts if layout is None else tuple(filter(None, [capability.layout_binding(layout)]))
    for entry in entries:
        rung = Rung.L2 if isinstance(entry.binding, ComponentBinding) else Rung.L1
        options.append(_Option(rung, "component" if rung is Rung.L2 else "page", entry.binding, entry.validation,
                               entry.layout))
    return options


def _route(binding: Binding, rung: Rung) -> Route:
    if isinstance(binding, McpBinding):
        return "mcp"
    if isinstance(binding, WebMcpBinding):
        return "webmcp"
    if isinstance(binding, ComponentBinding):
        return "component"
    if isinstance(binding, PageBinding):
        return "page"
    if isinstance(binding, (HttpBinding, GraphQlBinding, UcpBinding)) and rung is Rung.L4:
        return "api"
    return "command"


def _usable(option: _Option, capability: Capability, now: datetime, profile: SiteProfile | None,
            page: Snapshot | None, webmcp_tools: Sequence[WebMcpTool],
            found_in_this_run: bool) -> RungChoice | None:
    level = option.record.offer_level(now)
    if level in (OfferLevel.RETIRED, OfferLevel.DEMOTED) or _broken(capability, option, profile):
        return None
    check = level is not OfferLevel.VALIDATED
    binding = option.binding
    if isinstance(binding, McpBinding):
        if profile is None or binding.server not in profile.admitted_mcp:
            return None
        return RungChoice(Rung.L4, "mcp", "the site's admitted MCP server does this", binding, check)
    if isinstance(binding, WebMcpBinding):
        registered = page is not None and origin_of(page.url) == binding.origin and any(
            t.name == binding.tool and not t.third_party and t.origin in ("", binding.origin) for t in webmcp_tools)
        return RungChoice(Rung.L4, "webmcp", "the page itself registered this tool", binding, check) \
            if registered else None
    if isinstance(binding, (PageBinding, ComponentBinding)):
        if page is None:
            return None
        if option.route == "component":
            return RungChoice(Rung.L2, "component", "operating the recognised control", binding, check)
        return RungChoice(Rung.L1, "page", "following the recorded steps on the page", binding, check)
    if option.rung is Rung.L4:
        if capability.trust not in (Trust.PUBLISHED, Trust.ADMITTED):
            return None
        return RungChoice(Rung.L4, "api", "using the interface the site publishes", binding, check)
    write = capability.side_effect.is_write
    use = Use.PREPARE_WRITE if write else Use.READ_SAME_RUN if found_in_this_run else Use.READ
    if not capability.may_use(use, found_in_this_run=found_in_this_run):
        return None
    return RungChoice(option.rung, "command", "running the saved request", binding, check)


def _broken(capability: Capability, option: _Option, profile: SiteProfile | None) -> bool:
    """The latest drift check of this command on this layout says broken."""

    if profile is None:
        return False
    checks = [c for c in profile.drift_checks if c.capability == capability.id
              and (c.layout is None or option.layout is None or c.layout.same_page_as(option.layout))]
    return bool(checks) and max(checks, key=lambda c: c.at).level is DriftLevel.BROKEN
