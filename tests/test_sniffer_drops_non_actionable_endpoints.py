"""H3 must not offer static assets, image HEADs and trackers as callable tools.

`_handle_request` records every xhr/fetch, and `to_api_tools` turned all of them
into `api_call` tools. Measured on a live LinkedIn job-search mount: **76 sniffed
endpoints, of which exactly one is useful** --
`/jobs-guest/jobs/api/jobPosting/4441298571`. The rest are static JS/CSS bundles
under `static.licdn.com/aero-v1/sc/h/...` (~55 of them), `media.licdn.com/dms/image`
HEADs, `/li/track`, `/litms/api/events/tms-load`, `/jobs-guest/api/ingraphs/gauge`,
`accounts.google.com/gsi/status` and `dpm.demdex.net/id`.

Three concrete harms, all observed rather than predicted:
  1. The mounted menu was 45 `api_*` tools against 16 real page tools, with names
     like `api_getaero_v1_sc_h_1mbz49mpng9yvv8gqs11n7dk` that tell a driver nothing.
  2. Head 4 hit its 4000-token budget and DROPPED 11 tools to fit that noise, so
     junk actively evicts real affordances.
  3. `route_plan.primary` came back `api_postapi_v2_msft` -- a telemetry POST chosen
     as the primary capability for a job-search goal. Noise reaching the planner is
     worse than noise in the menu.

Filtering lives in `to_api_tools` because `compile_capabilities` calls it, so one
gate fixes both the tool menu and the route-plan candidate set.

Deliberately a DENYLIST of things that cannot be actionable, not an allowlist of
things that look like APIs. The tempting generic rule -- drop anything whose
response was `non-json` -- would also drop LinkedIn's `jobPosting` guest endpoint,
which serves an HTML fragment. A spurious tool costs token budget; a dropped real
tool costs capability. When unsure, keep it.
"""
from __future__ import annotations

from hydra_aci.heads.head3_sniffer import NetworkSniffer

# Verbatim from the live LinkedIn mount.
_JUNK = [
    ("GET", "https://static.licdn.com/aero-v1/sc/h/1mbz49mpng9yvv8gqs11n7dkx"),
    ("HEAD", "https://static.licdn.com/aero-v1/sc/h/gh5k0x35y5fe72z9s458etww"),
    ("HEAD", "https://media.licdn.com/dms/image/v2/D4E0BAQFTzIu4EjfO7Q/company-logo_100_100/0/1"),
    ("POST", "https://www.linkedin.com/li/track"),
    ("POST", "https://www.linkedin.com/litms/api/events/tms-load"),
    ("POST", "https://www.linkedin.com/litms/api/events/ext-tag-load"),
    ("POST", "https://www.linkedin.com/jobs-guest/api/ingraphs/gauge"),
    ("GET", "https://accounts.google.com/gsi/status?client_id=990339570472-k6nqn1.apps.googleusercontent.com"),
    ("GET", "https://dpm.demdex.net/id?d_visid_ver=5.1.1&d_fieldgroup=MC&d_rtbd=json"),
]

# The one that MUST survive: an HTML-fragment API, so a non-json rule would kill it.
_REAL = ("GET", "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4441298571?refId=abc")


def _sniffer_with(calls):
    import urllib.parse

    s = NetworkSniffer()
    for method, url in calls:
        s.intercepted_calls.append({
            "url": url,
            "path": urllib.parse.urlparse(url).path,
            "method": method,
            "headers": {},
            "post_data": None,
            "request_body_schema": None,
            "response": {"status": 200, "body_schema": "non-json", "headers": {}},
        })
    return s


def _names(tools):
    return [str(t.get("name") or (t.get("function") or {}).get("name") or "") for t in tools]


def test_static_assets_and_trackers_are_not_offered_as_tools():
    """9 junk endpoints -> at most the 2 documented residuals.

    Honest boundary rather than a zero: `/litms/api/events/tms-load` and
    `ext-tag-load` still survive, because the only thing separating them from a real
    events API is that their final segment is an instrumentation verb. Bare `/events`
    is NOT in the denylist on purpose -- `/api/events/123` and `/api/events/summer-sale`
    are plausible real resources, and dropping a real endpoint is the costlier error.
    Two junk tools cost a few tokens; the fix took the other 7 out, and the ~55
    `static.*` bundles that dominated the live sample go with the host-prefix rule.
    Tightening this further needs a real signal (response shape, or observing that
    calling it returns nothing useful), not a longer denylist -- see the module
    docstring.
    """
    tools = _sniffer_with(_JUNK).to_api_tools()
    names = _names(tools)
    assert len(tools) <= 2, f"expected at most the 2 documented residuals, got {names}"
    assert all("litms" in n for n in names), (
        f"an UNDOCUMENTED junk endpoint survived the filter: {names}"
    )


def test_the_one_real_api_survives():
    """Guard on the filter: it must not become an allowlist that drops real APIs."""
    tools = _sniffer_with([_REAL]).to_api_tools()
    assert len(tools) == 1, f"the real jobPosting API was filtered out: {_names(tools)}"


def test_real_api_survives_alongside_the_noise():
    """The live shape: 1 useful endpoint buried in junk. It must still be offered."""
    tools = _sniffer_with([*_JUNK, _REAL]).to_api_tools()
    names = _names(tools)
    assert any("jobposting" in n.lower() for n in names), (
        f"the one useful endpoint was filtered out: {names}"
    )
    assert len(tools) <= 3, f"noise not reduced (1 real + 2 documented residuals): {names}"


def test_an_ordinary_json_api_is_untouched():
    """No regression for the normal case every other class depends on."""
    tools = _sniffer_with([
        ("GET", "https://api.github.com/repos/python/cpython"),
        ("POST", "https://example.com/api/v1/search"),
    ]).to_api_tools()
    assert len(tools) == 2, _names(tools)
