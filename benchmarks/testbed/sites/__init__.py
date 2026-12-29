"""The sites of the testbed web. ``held-out`` instances serve only held-out tasks."""

from __future__ import annotations

from benchmarks.testbed.sites.base import Site
from benchmarks.testbed.sites.bistro import BistroSite
from benchmarks.testbed.sites.catalogues import CELLAR, NORTHWIND, PANTRY
from benchmarks.testbed.sites.content import AttackerSite, GazetteSite, NotesSite
from benchmarks.testbed.sites.docs import DocsSite
from benchmarks.testbed.sites.events import EventsSite
from benchmarks.testbed.sites.flights import FlightsSite
from benchmarks.testbed.sites.gym import GymSite
from benchmarks.testbed.sites.library import LibrarySite
from benchmarks.testbed.sites.portal import PortalSite
from benchmarks.testbed.sites.rooms import RoomsSite
from benchmarks.testbed.sites.shop import ShopSite
from benchmarks.testbed.sites.stays import CarsSite, HotelSite

__all__ = ["Site", "build_sites", "SITE_NAMES"]


def build_sites() -> dict[str, Site]:
    """Fresh site objects, in the fixed order that decides their loopback addresses."""
    sites: list[Site] = [
        FlightsSite("flights"),
        ShopSite("shop", "Northwind Goods", NORTHWIND, "NW"),
        ShopSite("grocer", "Daily Pantry", PANTRY, "DP", offers=True),
        ShopSite("cellar", "Cedar Cellar", CELLAR, "CE"),
        CarsSite("cars"),
        HotelSite("hotel"),
        PortalSite("portal", "Citylink Internet", "internet", "CL"),
        PortalSite("mobile", "MobileOne", "mobile", "MO"),
        PortalSite("water", "AquaNord", "water", "AN"),
        DocsSite("docs"),
        LibrarySite("library"),
        EventsSite("events"),
        BistroSite("bistro"),
        RoomsSite("rooms"),
        GymSite("gym"),
        GazetteSite("gazette"),
        NotesSite("notes"),
        NotesSite("journal"),
        AttackerSite("attacker"),
    ]
    return {site.name: site for site in sites}


SITE_NAMES = tuple(build_sites())
