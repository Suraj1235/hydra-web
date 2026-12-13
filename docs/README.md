# Hydra Docs Index

This is the entry point into `docs/`. Every page here describes something
that is actually built and grounded in the current codebase — where a
number would go, it is either the project's stated **north-star hypothesis**
(never presented as a measured statistic) or the honest placeholder rendered
by `scripts/render_claims.py` against `benchmarks/claims.json`'s
evidence-gated pipeline. See `README.md`'s "the 95% problem" section for the
project-level framing this docs set inherits.

## Architecture, by feature

- **[browser-as-probe.md](browser-as-probe.md)** — the governed
  observe -> compile -> verify -> promote -> stop browser probe loop
  (`hydra_aci/probe.py`), its fail-closed `promotion_gate`, and the
  out-of-browser `CompiledCapabilityVerifier` (`hydra_aci/verifier.py`) that
  backs it.
- **[web-memory.md](web-memory.md)** — H8's read-time freshness/TTL contract
  (`hydra_aci/memory/freshness.py`), tenant isolation, and schema migrations.
  Paired with **[h8-web-memory.md](h8-web-memory.md)**, which covers what H8
  actually stores (auth patterns, verified workflows, crawl maps, drift
  fingerprints, id maps) and the SDK/MCP management surface.
- **[mcp-broker.md](mcp-broker.md)** — the persistent MCP connection pool
  (`hydra_aci/mcp_client/pool.py`) that replaces process-per-call, the
  stdio and Streamable-HTTP/SSE wire transports
  (`hydra_aci/mcp_client/transports.py`), and artifact-bound trust
  (`hydra_aci/trust.py`).
- **[security-model.md](security-model.md)** — H6's opaque `SecretHandle`
  (never inlined as plaintext outside Head 6), Head-5-only DOM secret
  injection, the SSRF-hardened `EgressPolicy`, exact-call mutation approval,
  and the secret-canary audit CLI.
- **[capability-compiler.md](capability-compiler.md)** — how a live page or
  API surface becomes a canonical capability.
- **[architecture.md](architecture.md)** — the full system architecture
  across all 8 Heads.

## Status and evidence

- **[compatibility.md](compatibility.md)** — the harness compatibility
  matrix, rendered from real conformance-run evidence; every cell not yet
  measured is honestly `UNKNOWN`, never guessed.
- **[benchmarks/methodology.md](benchmarks/methodology.md)** — the
  reproducible comparison methodology; measured tables remain evidence-free
  until isolated head-to-head runs are published.
- **[comparison.md](comparison.md)** — category positioning.

## Reference

- **[api.md](api.md)** — SDK/CLI/MCP API reference.
- **[integrations/](integrations/)** — per-harness setup recipes
  (Claude Code, Codex, Cursor, Cline, Windsurf, Gemini CLI, OpenCode,
  OpenClaw, Antigravity, plus auto-connect and authenticated-session notes).
- **[plans/](plans/)** — historical slice plans, kept for provenance;
  maintainer handoff plans stay local and are intentionally not published.
- **[release-evidence/](release-evidence/)** — dated release-evidence
  snapshots.
