# S7-G Structured Logging Schema

## Intent

Hydra needs one machine-readable event shape for head operations, kernel transitions, MCP event streams, H8 memory events, and public debugging. This is not a replacement for Python logging; it is a constrained helper on top of the existing JSON formatter so every component can emit the same safe contract.

## Required Event Fields

- `head`: owning Hydra component, such as `H1`, `H3`, `H8`, or `kernel`.
- `op`: short operation name, such as `compile`, `probe`, `call_tool`, or `transition`.
- `session_id`: current Hydra session or mount id.
- `capability_id`: optional stable capability id when the event concerns a compiled tool.
- `outcome`: operation result, such as `success`, `fallback`, `blocked`, or `error`.
- `duration_ms`: non-negative operation duration in milliseconds.
- `redacted`: always `true` for events emitted through the helper.

## Guardrails

- Empty required strings are rejected before logging.
- Negative or non-numeric durations are rejected before logging.
- Caller extras remain supported but pass through the existing recursive redactor.
- The helper never accepts raw secrets as named contract fields.

## Public-Use Value

This gives agents and users a stable trail for why Hydra chose structured APIs, browser probing, browser fallback, or replay. Later S7-G work can route this event shape into H8 event storage and MCP `hydra_inspect_session` resources without changing the log contract again.
