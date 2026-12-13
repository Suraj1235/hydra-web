# Public Readiness Doctor

## Intent

Hydra is close enough for early public testing, but fresh users need one command
that answers "is my local install usable, and what do I do next?" The existing
`hydra-connect doctor` only checked a few imports. This slice turns it into a
first-run readiness report without changing the lower-level setup and verify
commands.

## Design

Keep `hydra-connect doctor` as the public entrypoint and expand
`hydra_aci.harness.doctor()` into a layered report:

- core import checks for SDK, MCP server/engine, and required dependencies
- stdio MCP launch fallback check using `python -m hydra_aci.mcp_server`
- console-script discovery for `hydra-connect`, `hydra-setup`, `hydra-mcp`, and
  `hydra-authorize`
- harness config detection summary from the same path resolver used by
  `hydra-connect detect`
- authorization posture from `hydra_aci.authorization.authorization_status()`
- public-testing booleans separating package health, harness readiness, and
  advanced-feature authorization
- remediation and next-step text suitable for copy/paste

## Tests

Add focused tests in `tests/test_harness_broker.py` for the richer report shape,
no-harness remediation, configured-harness readiness, and CLI `doctor --json`
with `--home` / `--cwd` overrides.

## Redaction

The report must not include secrets. It only exposes paths, command names,
importability, authorization booleans, and harness config metadata already
available from detection.

## Rollback

The change is additive. Existing callers still receive `ok`, `python`,
`checks`, and `supported_harnesses`; the CLI exit code remains tied to package
health rather than optional harness setup.
