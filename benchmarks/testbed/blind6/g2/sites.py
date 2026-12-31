"""The group's sites."""

from __future__ import annotations

from benchmarks.testbed.blind6.g2.clinic import ClinicSite
from benchmarks.testbed.blind6.g2.ferry import FerrySite
from benchmarks.testbed.blind6.g2.market import MarketSite
from benchmarks.testbed.blind6.g2.music import MusicSchoolSite
from benchmarks.testbed.blind6.g2.toollib import ToolLibrarySite
from benchmarks.testbed.blind6.g2.utility import UtilitySite
from benchmarks.testbed.sites.base import Site


def build() -> list[Site]:
    return [FerrySite("obersee"), ClinicSite("lindquist"), UtilitySite("waldacker"),
            ToolLibrarySite("werkhof"), MusicSchoolSite("tonleiter"), MarketSite("fundgrube")]
