# S7-G Cross-Head Contract Tests

## Intent

Hydra's public promise depends on the eight heads composing cleanly. A site can only become a stable tool catalog if H1/H2/H3 discovery artifacts survive H4 normalization, H5-governed browser observation can feed H3 without credential leakage, H7 challenge outcomes move through the Kernel FSM, H8 memory can hydrate SDK sessions safely, and H6 request signing can reach the executor without exposing secrets. This slice turns those boundaries into executable contracts.

## Files Touched

- `hydra_aci/contracts.py`
- `tests/test_head_pair_contracts.py`
- `docs/architecture.md`
- `docs/capability-compiler.md`
- `docs/plans/2026-07-09-s7g-cross-head-contracts.md`

## Test Strategy

Add focused pytest coverage for the required S7-G pairs:

- H1 -> H4: structured API descriptor keeps source, schema, identity, and redaction policy.
- H2 -> H4: DOM descriptor keeps selector identity but redacts selector details from the canonical telemetry surface.
- H3 -> H4: observed XHR capability stays `observed_xhr` and does not leak query secrets.
- H5 -> H3: observed request events from a governed browser path are accepted only as redaction-safe summaries.
- H7 -> Kernel: challenge blocks must transition through the Kernel FSM, not mutate state ad hoc.
- H8 -> SDK: hydrated memory summaries must be bounded and redaction-safe.
- H6 -> Executor: request signing must be domain-locked and safe to serialize.

## Redaction Check

Every contract validator call scans the artifact for canary values and secret-shaped keys before it returns success. The tests include explicit canary values in headers, cookies, selectors, memory payloads, and signer outputs.

## Rollback

The validator is additive and does not change runtime routing. If a contract is too strict for a future head, update the validator and its focused tests together rather than weakening redaction or shape guarantees at the call site.
