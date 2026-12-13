# S7-G Chaos Suite

## Intent

Hydra should fail in known, inspectable ways. Public users will forgive a site that cannot be operated; they will not forgive hidden state mutation, secret leakage, or a hung browser loop. This slice adds a deterministic chaos classification layer and tests for the failure scenarios named in S7-G.

## Files Touched

- `hydra_aci/chaos.py`
- `tests/test_chaos_suite.py`
- `docs/architecture.md`
- `docs/capability-compiler.md`
- `docs/plans/2026-07-09-s7g-chaos-suite.md`

## Scenarios Covered

- H1 timeout during discovery.
- H3 partial network capture during ingestion.
- H5 browser crash mid-probe.
- H6 decrypt failure during execution.
- H7 false-positive challenge during execution.
- H8 storage full during archive/teardown.
- Partial network responses during discovery.
- Robots policy changing mid-session.

## Contract

Each scenario declares the affected head, failure class, fallback reason,
graceful degradation outcome, expected Kernel start state, expected Kernel next
state, and whether the result is terminal. The helper refuses impossible FSM
edges by reading `hydra_aci.kernel.VALID_TRANSITIONS`.

## Redaction Check

Chaos reports carry bounded error class/message metadata only. The tests inject
a canary into exception text and assert the report never echoes it.

## Rollback

The helper is additive and does not alter SDK runtime behavior. If later live
chaos injection is added, it should consume this scenario table rather than
inventing a second failure taxonomy.
