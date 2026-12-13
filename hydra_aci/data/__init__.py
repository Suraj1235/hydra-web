"""
hydra_aci.data — the data-plane package (Task 13).

Houses the structured-first fetch ladder, provenance tagging, and
extraction schema-validation primitives shared by ``HydraSDK.scrape``,
``HydraSDK.extract``, ``HydraSDK.map``, and ``HydraSDK.crawl``.

This package is additive: the public ``HydraSDK`` surface in
``hydra_aci.sdk`` is unchanged; these modules are internal primitives the
SDK composes with (or, per-wave, delegates to).
"""
