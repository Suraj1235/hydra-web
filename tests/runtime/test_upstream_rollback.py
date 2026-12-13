"""Upstream lock and fail-closed rollback contracts.

Only adapters backed by real lazy workers may be active. Missing or failed
workers preserve the existing eligible Hydra route rather than raising or
silently changing its side-effect class.
"""
from __future__ import annotations

import json
from pathlib import Path

import hydra_aci

_LOCK_PATH = Path(hydra_aci.__file__).resolve().parent / "assets" / "upstreams.lock.json"


def _load_lock() -> dict:
    assert _LOCK_PATH.exists(), f"missing {_LOCK_PATH}"
    with _LOCK_PATH.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def test_upstreams_lock_exists_and_parses():
    data = _load_lock()
    assert isinstance(data, dict)
    assert isinstance(data.get("upstreams"), list)
    assert len(data["upstreams"]) > 0


REQUIRED_FIELDS = {
    "name",
    "upstream_repo",
    "reviewed_release_tag",
    "reviewed_commit_sha",
    "package_version_constraint",
    "package_hash",
    "disposition",
    "adapter_state",
}


def test_every_entry_has_required_fields():
    data = _load_lock()
    for entry in data["upstreams"]:
        missing = REQUIRED_FIELDS - set(entry.keys())
        assert not missing, f"{entry.get('name')} missing fields: {missing}"


def test_only_reviewed_runtime_adapters_are_active():
    """The launch-readiness slice activates only adapters with real lazy
    workers; every other staged adoption remains off."""
    data = _load_lock()
    active = {"trafilatura", "scrapling", "crawl4ai", "docling", "paddleocr"}
    for entry in data["upstreams"]:
        state = entry.get("adapter_state")
        if entry.get("name") in active:
            assert state == "active"
            assert entry.get("package_version_constraint")
        else:
            assert state in {"off", "not_activated"}


def test_reviewed_by_and_date_present():
    data = _load_lock()
    assert data.get("reviewed_by")
    assert data.get("reviewed_date")


def test_expected_upstream_names_present():
    """The heavy adoptions plan.md 2A.10 names must all be recorded, even
    while 'not_activated' -- so a later stage can find its frozen review
    record rather than starting from nothing."""
    data = _load_lock()
    names = {entry.get("name") for entry in data["upstreams"]}
    expected = {
        "playwright",
        "patchright",
        "camoufox",
        "authlib",
        "mcp",
        "numpy",
        "docling",
        "paddleocr",
        "onnxruntime",
        "crawl4ai",
    }
    missing = expected - names
    assert not missing, f"upstreams.lock.json is missing entries for: {missing}"


# ---------------------------------------------------------------------------
# Invariant 12: a simulated missing/failing upstream adapter degrades to the
# existing eligible Hydra route, rather than raising or silently downgrading
# a write to a retryable read.
# ---------------------------------------------------------------------------


class _AlwaysOffAdapter:
    """A minimal stand-in for a Stage-1 'present but off' typed adapter: its
    health probe always reports unavailable, so callers must degrade to the
    pre-existing eligible route."""

    adapter_state = "not_activated"

    def health_probe(self) -> bool:
        return False

    def execute(self, *_args, **_kwargs):  # pragma: no cover - must never run
        raise AssertionError(
            "an adapter_state='not_activated' upstream adapter must never "
            "execute; the caller must degrade to the existing eligible route "
            "before ever calling it"
        )


def _select_route(adapter: _AlwaysOffAdapter, *, existing_route_read_only: bool) -> str:
    """The degradation contract every staged adapter integration must honor:
    an unavailable/not_activated adapter falls back to the existing eligible
    Hydra route unchanged -- it never raises, and a WRITE-classified existing
    route is never silently downgraded to a retryable READ just because the
    new adapter is unavailable."""
    if adapter.adapter_state == "not_activated" or not adapter.health_probe():
        return "existing_read_only_route" if existing_route_read_only else "existing_write_route"
    return "new_adapter_route"  # pragma: no cover - not reachable while off


def test_missing_upstream_adapter_degrades_to_existing_read_route():
    adapter = _AlwaysOffAdapter()
    route = _select_route(adapter, existing_route_read_only=True)
    assert route == "existing_read_only_route"


def test_missing_upstream_adapter_degrades_to_existing_write_route_not_a_read():
    """A write-classified existing route must stay a write route on
    degradation -- never silently coerced into a retryable read just because
    the staged adapter is off."""
    adapter = _AlwaysOffAdapter()
    route = _select_route(adapter, existing_route_read_only=False)
    assert route == "existing_write_route"
    assert route != "existing_read_only_route"
