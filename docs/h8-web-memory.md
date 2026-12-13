# H8 Web Memory

H8 is becoming Hydra's durable memory for the web, not just a cache. It stores
redaction-safe records that mounted sessions can consult during mount, refresh,
replay, and drift handling.

## Stored Records

- `h8_auth_patterns`: login-flow shape such as field roles, hashed labels,
  redirect-chain hashes, and cookie names. Secret values are rejected.
- `h8_verified_workflows`: stable workflow ids mapped to verifier-backed
  capability sequences, preconditions, and postconditions.
- `h8_crawl_maps`: per-domain route graphs built from sitemaps, discovered
  links, and observed app routes.
- `h8_drift_fingerprints`: per-capability fingerprints keyed by `schema_hash`,
  `output_schema_hash` (also the structured-capability response-shape
  fingerprint — there is no separate `response_shape_hash` key), `source_type`,
  `side_effect`, `verifier_hash`, `identity_hash`, and `dom_path_hash` (hashed
  from `identity.tree_path`, falling back to `identity.selector`), plus stale
  markers.
- `h8_id_maps`: old capability ids mapped to current ids after compatible
  refresh or drift repair.

The existing H8 profile tables still store compiled tools, canonical
capabilities, route plans, probe memory, content snapshots, and replay traces.

## Live Mount Use

`HydraSDK` now hydrates H8 web memory into mounted sessions under
`session["h8_memory"]` and exposes compact counts as `h8_memory_summary` on
`mount()` / `export_dynamic_tools()` results. This gives H1/H5/H6/H4-facing
paths a redaction-safe place to read auth-flow shapes, verified workflows, crawl
maps, drift fingerprints, and id maps without fetching raw secrets.

Capability sync also writes deterministic per-capability drift fingerprints to
H8. Cache hits compare cached capability shapes against those fingerprints
before accepting the cached catalog; stale cached capabilities are rejected and
Hydra falls back to live launch/recompile.

## Public Management

SDK:

```python
sdk.memory.stats(domain=None)
sdk.memory.export(domain)
sdk.memory.import_(bundle)
sdk.memory.forget(domain)
```

MCP:

`hydra_memory` supports `stats`, `export`, and `forget`. Import is intentionally
SDK-only in this foundation so MCP payload bounds can be designed before remote
clients send large memory bundles.

## Redaction

H8 rejects web-memory payloads that contain redaction sentinels, canary secret
markers, bearer tokens, API-key-looking values, or scalar values under
secret-looking keys such as `password_value`, `authorization`, `api_key`,
`secret`, or `token`. Descriptor fields such as `field_type="password"` and
`cookie_names=["sessionid"]` are allowed because they describe shape, not secret
values.

## What Remains

Auth-pattern replay and verified-workflow route-planner preference are now
wired into the live SDK path: `HydraSDK._maybe_replay_auth_pattern` (calling
`hydra_aci/auth_replay.py`, which drives the existing H5 `BiometricCamouflage` and
H6 `SecurityVault` primitives) runs during `_compile()` once credentials and a
stored auth pattern are both present, and `HydraSDK._verified_workflow_capabilities`
feeds stored workflows into `plan_route()` so a matching verified workflow
outranks regular capabilities; `HydraSDK._replay_verified_workflow` resolves
each step's capability id through `archive.current_capability_id` before
dispatch, so a workflow survives underlying capability drift. See
`tests/test_auth_replay.py` and the workflow-replay tests in `tests/test_sdk.py`
for coverage, including canary-secret redaction checks. Still remaining:

- Browser-as-probe writes crawl maps and observed workflow candidates after H3
  compiles new network capabilities.
