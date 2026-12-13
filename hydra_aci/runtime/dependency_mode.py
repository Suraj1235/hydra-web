"""hydra_aci.runtime.dependency_mode — the self-contained-runtime execution
contract (plan.md Task 3A, lines 1289-1411).

``DependencyMode.BUILTIN`` is the immutable default: in this mode Hydra
rejects specialized vendor credentials (captcha solvers, hosted-browser
vendors), blocks known solver/search/extraction/hosted-browser API egress,
and every artifact records which mode served it. ``DependencyMode.AUGMENTED``
may enable deliberately configured accelerators, but ONLY via an explicit
opt-in -- merely finding a vendor key (e.g. ``CAPSOLVER_API_KEY``) anywhere
in the environment or config must never flip the mode.

This module is pure stdlib + dataclasses/enum -- zero heavy imports -- so it
is safe to import from the structured/API-only lazy-import path.
"""

from __future__ import annotations

import os
import urllib.parse
from enum import Enum
from typing import Optional


class DependencyMode(str, Enum):
    """The two execution modes Hydra can run in."""

    BUILTIN = "builtin"
    AUGMENTED = "augmented"


class BuiltinModeBlockedVendorError(RuntimeError):
    """Raised when BUILTIN mode refuses an explicit specialized-vendor
    credential/component (e.g. Browserbase). Names the offending component
    but NEVER the secret value itself.
    """


class DependencyClass(str, Enum):
    """Classification bucket for every env var / config field / optional
    package that can require a non-LLM service (plan.md Task 3A step 1).

    ``core_local``
        Local-only, no service/credential (e.g. the bundled Playwright
        engine, an in-tree stdlib parser).
    ``hydra_asset``
        A Hydra-managed, signed/versioned release asset downloaded lazily
        via :mod:`hydra_aci.runtime.assets` (browser bundles, Docling model
        weights, PaddleOCR/ONNX models, H7 challenge models).
    ``destination_auth``
        A secret for the DESTINATION website being automated -- owned
        exclusively by H6, JIT, never cached/logged here. No entry in this
        table represents one directly (they are per-site and dynamic); the
        tag exists so H6 code can classify against the same enum.
    ``optional_accelerator``
        A specialized vendor/service or heavy optional package that Hydra
        can (and in BUILTIN mode, must) run entirely without. Absence must
        never disable the core, on-by-default route.
    ``llm_provider``
        The configured LLM/harness boundary (Gemini/OpenAI/Anthropic key or
        a self-hosted ``HYDRA_LLM_BASE_URL``). Required for LLM-driven
        planning but neither a destination secret nor a degradable
        accelerator -- its own tag keeps it out of both buckets.
    """

    CORE_LOCAL = "core_local"
    HYDRA_ASSET = "hydra_asset"
    DESTINATION_AUTH = "destination_auth"
    OPTIONAL_ACCELERATOR = "optional_accelerator"
    LLM_PROVIDER = "llm_provider"


#: Every env var / config field / optional package inventoried for Task 3A
#: step 1. A module-level completeness check (``assert_classified``) fails
#: loudly when the tree references a name absent from this table -- feeding
#: the "CI fails on unclassified dependency" requirement.
DEPENDENCY_CLASSIFICATION: dict[str, DependencyClass] = {
    # Specialized captcha/challenge-solver vendor credentials (env vars /
    # HydraConfig attributes) -- blocked entirely in BUILTIN mode.
    "CAPSOLVER_API_KEY": DependencyClass.OPTIONAL_ACCELERATOR,
    "capsolver_api_key": DependencyClass.OPTIONAL_ACCELERATOR,
    "CAPMONSTER_API_KEY": DependencyClass.OPTIONAL_ACCELERATOR,
    "capmonster_api_key": DependencyClass.OPTIONAL_ACCELERATOR,
    "ANTICAPTCHA_API_KEY": DependencyClass.OPTIONAL_ACCELERATOR,
    "anticaptcha_api_key": DependencyClass.OPTIONAL_ACCELERATOR,
    "TWOCAPTCHA_API_KEY": DependencyClass.OPTIONAL_ACCELERATOR,
    "twocaptcha_api_key": DependencyClass.OPTIONAL_ACCELERATOR,
    "NOPECHA_API_KEY": DependencyClass.OPTIONAL_ACCELERATOR,
    "nopecha_api_key": DependencyClass.OPTIONAL_ACCELERATOR,
    # Hosted-browser vendor -- explicit constructor param only today (no env
    # var is parsed for it anywhere in config.py).
    "BROWSERBASE_API_KEY": DependencyClass.OPTIONAL_ACCELERATOR,
    "browserbase_api_key": DependencyClass.OPTIONAL_ACCELERATOR,
    # Optional self-hosted search vendor (goal-only discovery fallback).
    "HYDRA_SEARXNG_BASE_URL": DependencyClass.OPTIONAL_ACCELERATOR,
    "searxng_base_url": DependencyClass.OPTIONAL_ACCELERATOR,
    # Optional/remote browser backends -- never silently selected without
    # their own explicit configuration.
    "HYDRA_CDP_ENDPOINT": DependencyClass.OPTIONAL_ACCELERATOR,
    "cdp_endpoint": DependencyClass.OPTIONAL_ACCELERATOR,
    "HYDRA_LIGHTPANDA_URL": DependencyClass.OPTIONAL_ACCELERATOR,
    "lightpanda_url": DependencyClass.OPTIONAL_ACCELERATOR,
    "proxy_pool": DependencyClass.OPTIONAL_ACCELERATOR,
    # The configured LLM/harness boundary.
    "GEMINI_API_KEY": DependencyClass.LLM_PROVIDER,
    "OPENAI_API_KEY": DependencyClass.LLM_PROVIDER,
    "ANTHROPIC_API_KEY": DependencyClass.LLM_PROVIDER,
    "HYDRA_LLM_BASE_URL": DependencyClass.LLM_PROVIDER,
    # Core local browser engine -- H5's baseline navigation engine; already
    # a direct dependency of the 'browser' extra, not a specialized vendor.
    "playwright": DependencyClass.CORE_LOCAL,
    # Local YAML parser for Head 1's OpenAPI/Swagger spec discovery and Head
    # 2's aria_snapshot parsing. A base `dependencies` entry, no service and
    # no credential -- and NOT an optional accelerator: without it the
    # majority-YAML OpenAPI ecosystem is unreadable, which is a wall, not a
    # degraded mode.
    "pyyaml": DependencyClass.CORE_LOCAL,
    "yaml": DependencyClass.CORE_LOCAL,
    # Optional stealth navigation engines (Task 4A staged adoption).
    "patchright": DependencyClass.OPTIONAL_ACCELERATOR,
    "camoufox": DependencyClass.OPTIONAL_ACCELERATOR,
    # Heavy content/document/OCR/challenge-model upstream adoptions -- all
    # 'not_activated' in upstreams.lock.json; present but dormant.
    "docling": DependencyClass.OPTIONAL_ACCELERATOR,
    "paddleocr": DependencyClass.OPTIONAL_ACCELERATOR,
    "paddlepaddle": DependencyClass.OPTIONAL_ACCELERATOR,
    "onnxruntime": DependencyClass.OPTIONAL_ACCELERATOR,
    "opencv-python": DependencyClass.OPTIONAL_ACCELERATOR,
    "opencv": DependencyClass.OPTIONAL_ACCELERATOR,
    "crawl4ai": DependencyClass.OPTIONAL_ACCELERATOR,
    "trafilatura": DependencyClass.OPTIONAL_ACCELERATOR,
    "scrapling": DependencyClass.OPTIONAL_ACCELERATOR,
}


def assert_classified(name: str) -> DependencyClass:
    """Return *name*'s classification; raise if unclassified.

    Feeds the CI "fail on unclassified dependency" requirement: any new
    env var/config field/optional package must be added to
    :data:`DEPENDENCY_CLASSIFICATION` before it is referenced elsewhere in
    the tree.
    """
    try:
        return DEPENDENCY_CLASSIFICATION[name]
    except KeyError as exc:
        raise AssertionError(
            f"{name!r} is not present in "
            "hydra_aci.runtime.dependency_mode.DEPENDENCY_CLASSIFICATION -- "
            "classify it as core_local/hydra_asset/destination_auth/"
            "optional_accelerator/llm_provider before using it (plan.md "
            "Task 3A step 1)."
        ) from exc


#: Hosts a signed Hydra release asset may be downloaded from (GitHub
#: Releases for this repo, including the redirect host GitHub's release CDN
#: uses). Kept here (not in runtime.assets) so dependency_mode.py stays the
#: single source of truth allowed_egress_hosts()/the egress recorder consult.
HYDRA_ASSET_HOSTS: frozenset[str] = frozenset(
    {"github.com", "objects.githubusercontent.com", "raw.githubusercontent.com"}
)

_PERSISTED_KEY = "dependency_mode"
_ENV_VAR = "HYDRA_DEPENDENCY_MODE"


def resolve_mode(config: object = None) -> DependencyMode:
    """Resolve the effective :class:`DependencyMode`.

    BUILTIN unless an EXPLICIT opt-in is present. Precedence (highest
    wins):

    1. ``HYDRA_DEPENDENCY_MODE`` env var (either direction -- can force
       back to ``builtin`` even if something else opted in).
    2. An explicit ``dependency_mode="augmented"`` attribute on *config*.
    3. The persisted settings file's ``"dependency_mode"`` key (written
       only by ``hydra-setup --augmented`` / ``configure_dependency_mode``).
    4. ``BUILTIN`` default.

    Merely finding ``CAPSOLVER_API_KEY`` (or any other vendor key) in the
    environment never influences this function's return value.
    """
    env_value = os.environ.get(_ENV_VAR)
    if env_value:
        normalized = env_value.strip().lower()
        if normalized == "augmented":
            return DependencyMode.AUGMENTED
        if normalized == "builtin":
            return DependencyMode.BUILTIN

    configured = getattr(config, "dependency_mode", None)
    if isinstance(configured, str) and configured.strip().lower() == "augmented":
        return DependencyMode.AUGMENTED

    try:
        from .. import config as _config_module

        persisted = _config_module.load_persisted_settings().get(_PERSISTED_KEY)
        if isinstance(persisted, str) and persisted.strip().lower() == "augmented":
            return DependencyMode.AUGMENTED
    except Exception:
        pass

    return DependencyMode.BUILTIN


def is_builtin(config: object = None) -> bool:
    """Convenience: ``True`` unless :func:`resolve_mode` returns AUGMENTED."""
    return resolve_mode(config) is DependencyMode.BUILTIN


def blocked_hosts_for_builtin() -> frozenset[str]:
    """Known solver/hosted-browser vendor hosts BUILTIN mode must never
    contact -- the exact set challenges/providers.py's default provider
    chain and enclave.py's Browserbase branch could otherwise reach."""
    return frozenset(
        {
            "capsolver.com",
            "capmonster.cloud",
            "anti-captcha.com",
            "2captcha.com",
            "api.nopecha.com",
            "api.browserbase.com",
        }
    )


def _url_host(value: str) -> Optional[str]:
    try:
        candidate = value if "//" in value else f"//{value}"
        host = urllib.parse.urlsplit(candidate).hostname
        return host.lower() if host else None
    except Exception:
        return None


def allowed_egress_hosts(config: object = None) -> frozenset[str]:
    """Non-destination hosts a built-in run is allowed to contact: the
    configured LLM host plus the Hydra asset host. Destination traffic
    itself is intentionally NOT included here -- it is allowed by
    definition and checked separately by the egress recorder.
    """
    hosts: set[str] = set()

    llm_base = os.environ.get("HYDRA_LLM_BASE_URL") or getattr(config, "llm_base_url", None)
    if llm_base:
        host = _url_host(str(llm_base))
        if host:
            hosts.add(host)
    else:
        if os.environ.get("GEMINI_API_KEY") or getattr(config, "gemini_api_key", None):
            hosts.add("generativelanguage.googleapis.com")
        if os.environ.get("OPENAI_API_KEY") or getattr(config, "openai_api_key", None):
            hosts.add("api.openai.com")
        if os.environ.get("ANTHROPIC_API_KEY") or getattr(config, "anthropic_api_key", None):
            hosts.add("api.anthropic.com")

    hosts |= HYDRA_ASSET_HOSTS
    return frozenset(hosts)
