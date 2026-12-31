"""
Tests for ``hydra_aci.core.documents.provenance``.
"""

from __future__ import annotations

import pytest


def test_provenance_is_frozen_and_has_expected_fields():
    from hydra_aci.core.documents.provenance import Provenance

    prov = Provenance(method="static", source_url="https://example.com/", fetched_at=1.0, status=200, engine="httpx")
    assert prov.method == "static"
    assert prov.source_url == "https://example.com/"
    assert prov.status == 200
    assert prov.engine == "httpx"

    with pytest.raises(Exception):
        prov.method = "browser"  # frozen — mutation must raise


def test_provenance_method_is_one_of_the_five_rungs():
    from hydra_aci.core.documents.provenance import Provenance

    for method in ("cache", "replay", "api", "static", "browser"):
        prov = Provenance(method=method, source_url="https://example.com/", fetched_at=0.0)
        assert prov.method == method


def test_attach_provenance_adds_key_without_disturbing_existing_keys():
    from hydra_aci.core.documents.provenance import Provenance, attach_provenance

    result = {"url": "https://example.com/", "markdown": "# Hello"}
    prov = Provenance(method="api", source_url="https://example.com/api", fetched_at=2.0, status=200, engine="discovered-api")
    out = attach_provenance(result, prov)

    assert out is result
    assert result["markdown"] == "# Hello"
    assert result["provenance"]["method"] == "api"
    assert result["provenance"]["source_url"] == "https://example.com/api"
    assert result["provenance"]["status"] == 200


def test_attach_provenance_never_overwrites_other_keys():
    from hydra_aci.core.documents.provenance import Provenance, attach_provenance

    result = {"provenance_note": "unrelated", "links": ["https://example.com/a"]}
    prov = Provenance(method="static", source_url="https://example.com/", fetched_at=3.0)
    out = attach_provenance(result, prov)

    assert out["provenance_note"] == "unrelated"
    assert out["links"] == ["https://example.com/a"]
    assert out["provenance"]["method"] == "static"


def test_provenance_as_dict_is_json_safe():
    import json
    from hydra_aci.core.documents.provenance import Provenance

    prov = Provenance(method="browser", source_url="https://example.com/", fetched_at=1.5, status=200, engine="chromium")
    payload = prov.as_dict()
    # round-trips through json without raising and without losing fields
    reloaded = json.loads(json.dumps(payload))
    assert reloaded == payload
    assert reloaded["method"] == "browser"
    assert reloaded["fetched_at"] == 1.5


def test_make_provenance_uses_injected_clock_for_determinism():
    from hydra_aci.core.documents.provenance import make_provenance

    prov = make_provenance(
        "replay",
        "https://example.com/replayed",
        status=304,
        engine="h8-replay",
        now=lambda: 42.0,
    )
    assert prov.method == "replay"
    assert prov.source_url == "https://example.com/replayed"
    assert prov.status == 304
    assert prov.engine == "h8-replay"
    assert prov.fetched_at == 42.0


def test_make_provenance_defaults_to_wall_clock_when_no_clock_given():
    import time
    from hydra_aci.core.documents.provenance import make_provenance

    before = time.time()
    prov = make_provenance("static", "https://example.com/")
    after = time.time()
    assert before <= prov.fetched_at <= after
    assert prov.status is None
    assert prov.engine is None


def test_acquisition_tier_ladder_is_monotonic_by_method():
    """P3.9: the §2A.1a acquisition ladder is now an explicit, testable Tier
    mapped from the provenance method -- monotonic (cheap->expensive), so
    escalation only ever moves FORWARD, and an unknown method ranks as the
    most-expensive BROWSER tier (never mistaken for a cheaper rung)."""
    from hydra_aci.core.documents.provenance import Tier, tier_for_method
    assert (
        tier_for_method("cache")
        < tier_for_method("api")
        < tier_for_method("static")
        < tier_for_method("reader_proxy")
        < tier_for_method("browser")
    )
    assert tier_for_method("replay") == tier_for_method("cache")  # both warm
    assert tier_for_method("something_unknown") == Tier.BROWSER    # conservative
    # the enum values themselves are strictly increasing in ladder order
    assert [Tier.CACHE, Tier.STRUCTURED, Tier.STATIC, Tier.PROXY, Tier.BROWSER] == sorted(
        [Tier.BROWSER, Tier.CACHE, Tier.PROXY, Tier.STRUCTURED, Tier.STATIC]
    )


def test_provenance_method_includes_the_reader_proxy_rung():
    from hydra_aci.core.documents.provenance import Provenance

    # Must construct without the type contract and the emitting code disagreeing.
    p = Provenance(method="reader_proxy", source_url="https://x.test", fetched_at=0.0)
    assert p.method == "reader_proxy"
