# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased] — 0.2.0

### One engine (breaking)

The first Hydra engine is removed, with its camouflage, stealth, fingerprinting
and CAPTCHA-solving code. Everything runs on `hydra_aci.core`. Entries further
down that describe the first engine are history.

#### Fixed

- A question about a site that refuses a plain request (HTTP 403) is read in
  Hydra's own browser, which says what it is. A browser refused too, or a rate
  limit, still stops the run.
- Nothing is clicked or typed in a check that asks whether a person is there
  (reCAPTCHA, Turnstile, hCaptcha and the like), framed or not.
- A page's own Cloudflare browser check may send its requests, so one that
  clears by itself can clear.
- A search a site sends by POST, as the agent and signed in to nothing, is a
  read and asks no one.
- Read batches sent to a GraphQL gateway address load, so pages that need them
  show their data.
- A page's analytics posts stay unsent on a question and ask no one.
- A filter the task names must be visibly applied before an answer is called
  verified.
- A page refused with 403 sends the step agent to look for the content elsewhere
  on the site; rate limits are waited out.
- Totals: dates in list answers, price times a stated count, sums across tables
  and other figures, written dates in filters, one list named once per page.
- "The week of 18 January" is the whole week; "Jan 12:" is a date.
- Cards show what is charged now and a button's own price; commands are not named
  after a price.
- The next page of a form, a review page or a link that opens a form is a step, not
  an unconfirmed change; a "Yes, move it" question is answered; "renew every loan"
  renews each one.
- A sign-in that returns to a page missing a value still counts.
- A plan comparing a site by its address matches the name the task gives it.
- A "no" that says why lets one corrected change be shown on a new card; a plain or
  second "no" ends the changing. After any "no", every further change is shown.
- A payment's card shows the price in the pressed button's row when the page has
  no total.
- A step-by-step run interrupted and resumed no longer stops at its call budget,
  and is told what it already sent.
- A send whose reply shows nothing can be confirmed by the line where the site
  lists it, which must be new and point at that send twice.
- A change much like one already made, on another site, is shown to the person
  instead of refused; the same button on the same site is still refused.
- A plan that takes the first list entry that fits is refused when the task asks
  for the cheapest or another extreme.
- A table with no header row adds its first row too.
- The web UI and the terminal take a reason with a "no".
- A page that answers 429 is waited for and asked again; a long wait is reported.
- A question about a site behind a check the browser passes by itself is read from
  its pages; "how to add ..." is a question.
- A question about how to do something is not taken as a request to do it.
- The step-by-step agent can run a read script on a page: gather a long list from all
  its pages, filter and add up exactly. The script has its own world, may only GET
  from that page's site, and reads no cookie, stored data, password or card number.
- A tool that changes something may take a password you typed in the task. The
  model sees only its vault handle; the value goes to that tool's server alone, is
  shown on no card and is scrubbed from the reply. The goal filter also catches
  "set the password to ...".
- A finished question leaves the browser at what the answer was read from: the
  figures it was worked out from, not the words the task itself used, and a date
  as the page writes it.
- AWS WAF's silent browser challenge may hand in its answer, so it can clear; its
  puzzle stays for a person.

#### Changed

- `hydra run` uses the new engine. `--core` is accepted and does nothing. A url
  is required: a goal alone no longer finds a site.
- `hydra-mcp` (the same as `hydra mcp`) serves the new engine's tools and needs
  a model (`HYDRA_LLM_BASE_URL`, `HYDRA_LLM_API_KEY`). `--compat` serves the
  first Hydra's 29 tool names; some of them now refuse.
- `hydra connect` and `hydra setup` only detect, write and remove harness MCP
  configs. A config grants no site until you pass `--site`.
- MCP support is part of the base install. The `mcp` extra is empty.
- `from hydra_aci import RunResult, RunStatus` now gives the new result types,
  which have other fields.
- Unknown command-line flags are errors.

#### Removed: commands

- Programs: `hydra-daemon`, `hydra-mcp-http` (use `hydra mcp --http`),
  `hydra-authorize`.
- `hydra` subcommands: `archive`, `call`, `changelog`, `close`, `compare`,
  `compile`, `crawl`, `diff`, `doctor`, `execute`, `extract`, `identity`,
  `inspect`, `map`, `mount`, `navigate`, `pin`, `probe`, `recall`, `refresh`,
  `scrape`, `serve`, `stealth`, `tools`, `wayback`. Where `hydra mcp --compat`
  serves a tool of the same purpose, it remains available to MCP clients.
- `hydra watch <url>...` (checking a list of pages for changes). `hydra watch`
  reruns goals and collections.
- `hydra connect` subcommands `doctor`, `mcp-apps` and `verify`.
- Reading a local file by path or `file://` address.
- Forgetting a site's stored pages (`hydra_memory` is refused). The page archive
  is one file; delete it to remove them.

#### Removed: Python API

- `HydraSDK`, `execute`, `OrchestrationKernel`, `RunRequest`,
  `setup_structured_logging`, `StructuredJsonFormatter`, `log_structured`.
  Use `Hydra` or `run` with `model_from_env()`.
- The packages `adapters` (Anthropic, Antigravity, AutoGen, Bedrock, CrewAI,
  Gemini, Hermes, KimiClaw, LangChain, MCP, OpenAI, OpenClaw), `heads`,
  `runtime`, `challenges`, `data`, `auth`, `mcp_client`, `preview`, `memory`,
  `observability` and `audit`, and the other first-engine modules.

#### Removed: settings and dependencies

- `HYDRA_AUTHORIZED_USE`, `HYDRA_AUTHORIZED_DOMAINS`, `HYDRA_STEALTH_MODE`,
  `HYDRA_RESPECT_ROBOTS` and the other first-engine settings. Provider keys such
  as `GEMINI_API_KEY` or `ANTHROPIC_API_KEY` no longer select a model.
- Extras `adapters`, `challenge-models`, `document`, `frameworks`, `ocr`,
  `remote`, `solvers`, `stealth`, `tui` and `vector`. `websockets` is a test
  dependency only.
- The first engine's examples, documentation, benchmarks and tests.
- The first engine's site memory is not read. An existing page archive
  (`archive.db`) stays readable through `hydra mcp --compat`.

This release represents the **production-hardening pass** (M1–M3 of the
2026-06-12 production-readiness plan). The headline theme is: *fix real
security issues, tighten the architecture, add compliance, and ship honest
developer tooling*.

### Licensing

- **GNU AGPL v3.0 only:** Starting with this release, Hydra's project-owned
  source and distributions are provided under `AGPL-3.0-only`. Package
  metadata, contributor terms, public documentation, and snapshot messaging
  now use the same SPDX expression. Versions previously distributed under a
  different license retain the terms under which recipients received them.

### Security

- **Only the person approves (MCP):** `hydra_approve` can no longer approve a
  financial or destructive pause by itself; the person approves on a one-time
  loopback page (or cancels/denies). Page tools on the paused session are
  refused meanwhile. `HydraSDK.resume` and the CLI are unchanged.
- **HTTP MCP server:** with a token set, every request needs it, loopback
  included; `Host` and `Origin` must match exactly (`--allow-host`,
  `--allow-origin`).
- **Egress:** the browser User-Agent escalation is removed; hosts sharing an IP
  share no cookies or connections; cross-origin redirects forward only an
  allow-list of headers; the freshness probe obeys egress policy.
- **Path parameters** that are empty, `.`, `..`, or contain slashes or control
  characters are refused.
- **Vault file:** secrets are bound to their name and scope; atomic 0600 writes.
  Older files are upgraded on load and can't be read by older versions.
- **Vault key lifecycle (P0-1, P0-2):** Replaced the per-process ephemeral
  AES key with a stable key derived from `HYDRA_VAULT_KEY` (PBKDF2/Argon2id).
  Session cookies are now encrypted through the same AES-256-GCM path as other
  secrets.  Process restarts no longer silently corrupt persisted vault data.
- **Honest JS-evaluation gating (P0-3):** Removed the substring-blocklist
  "sandbox" that was trivially bypassed via `window['fetch']`.  `_evaluate_js`
  now requires `HYDRA_AUTHORIZED_USE=1` and is documented as arbitrary JS
  execution under caller responsibility.  No false sandbox claim remains.
- **Parameterized CAPTCHA token injection (P0-4):** Head 7 now passes the
  solver token as a Playwright argument (`page.evaluate(fn, token)`) rather
  than interpolating it into the JS source string, eliminating a JS injection
  vector for solver tokens containing metacharacters.
- **Gated credential capture (P0-5):** Removed the dual-use credential capture
  path from the default Head 3 code path. Schema inference from XHR/fetch
  traffic is the only default behaviour. Any retained capture path is gated
  behind `HYDRA_AUTHORIZED_USE=1` and an explicit domain allowlist.
- **Config repr redaction (P0-6):** `vault_key`, `capsolver_api_key`, and
  `twocaptcha_api_key` fields in `HydraConfig` are now marked `repr=False`
  so credentials never appear in log output or tracebacks.
- **Conditional `--no-sandbox` (P0-7):** Chromium is no longer launched with
  `--no-sandbox` unconditionally. The flag is only applied inside detected
  container environments or when `HYDRA_NO_SANDBOX=1` is set explicitly.
- **Hardcoded demo password removed (P0-8):** `demo.py` no longer contains a
  literal password string. The credential is read from `HYDRA_DEMO_PASSWORD`
  environment variable (defaults to empty string). The broken relative import
  `from .hydra_aci.sdk import execute` is replaced with the correct absolute import
  `from hydra_aci.sdk import HydraSDK`.

### Changed

- **BaseAdapter refactor (P1-1):** Extracted `BaseAdapter` / `AdapterMixin`
  in `hydra_aci/adapters/base.py`. All 11 adapters now inherit from it,
  eliminating ~70 % code duplication. Fixed `mcp.py` `refresh_schemas` arity
  bug, `hermes.py` `tool_name` key error, and inconsistent error-response
  shapes across adapters.
- **`_with_page()` context manager (P1-2):** SDK browser lifecycle (create →
  start → navigate → work → close) is now handled by a single
  `_with_page(url)` async context manager replacing five inline copies.
  Pages are reliably closed even when exceptions occur inside the body.
- **Kernel session-state enum (P1-3):** Bare string FSM state literals
  (`"init"`, `"discovering"`, …) replaced with `SessionState(str, Enum)`.
  Invalid transitions are now caught by type checkers and produce clear errors
  at runtime.
- **MCP version string (P1-7):** Fixed invalid `"latest"` MCP version to
  the spec-conformant date string `"2024-11-05"`.
- **Version reset to 0.x (P5-3):** the package version is now `0.2.0`
  to accurately reflect pre-1.0 maturity. The 1.0 Definition of Done checklist
  must be cleared before a `1.0.0` tag is applied.

### Added

- **Compliance layer — robots.txt (P4-1):** Head 1 fetches and caches
  `robots.txt` before any navigation. Disallowed paths raise
  `RobotsDisallowedError`. Bypass requires `HYDRA_AUTHORIZED_USE=1` and is
  logged at WARNING level.
- **Compliance layer — rate limiting (P4-2):** Token-bucket rate limiter
  applied before every browser navigation and every API call emitted by
  Head 3. Defaults: 1 req/s global, 0.5 req/s per-domain. Configurable via
  `Config.rate_limit_rps` and `Config.per_domain_rate_limit_rps`.
- **Authorized-use gating (P4-3):** Head 7 (HITL/CAPTCHA auto-solve) and
  retained capture paths require `HYDRA_AUTHORIZED_USE=1` and a non-empty
  `HYDRA_AUTHORIZED_DOMAINS` allowlist. Violations raise `AuthorizationError`
  with a pointer to `AUP.md`.
- **AUP.md and SECURITY.md (P4-4):** Both files are present at the repo root.
  `SECURITY.md` documents the vulnerability disclosure channel and response
  SLA. `AUP.md` defines acceptable use, prohibited uses, operator
  responsibility, and liability disclaimer.
- **CI coverage reporting (P3-1):** `pytest-cov` is installed and reports
  coverage. A blocking threshold remains part of the launch-hardening plan.
- **Static analysis baseline (P3-2):** `mypy` runs with
  `--ignore-missing-imports` as a visible, currently non-blocking CI job.
- **CI Python matrix (P3-4):** Test matrix extended to Python 3.10, 3.11,
  3.12, 3.13 (was 3.9/3.11/3.13 only). Optional extras `[adapters,mcp,vector]`
  are installed in CI.
- **Dependency unification (P3-5):** `pyproject.toml` is the single source of
  dependency truth. `websockets` and `pydantic` moved into `pyproject.toml`.
  `requirements.txt` regenerated from `pip-compile` output.
- **Structured log redaction (P2-5):** Log filter redacts vault key, API key,
  and token patterns from all structured output. Bare `except: pass` blocks
  replaced with named `except Exception` with a `logger.warning` call.
- **Usage examples (P5-2):** `examples/` directory added with:
  - `quickstart.py` — README one-liner, runnable after `pip install -e .`
  - `langchain_agent.py` — LangChain ReAct agent using Hydra tools,
    guarded against missing langchain install
  - `mcp_usage.md` — How to wire the MCP server into Claude Desktop, Cursor,
    or a custom Python MCP client
- **CHANGELOG.md (P5-3):** This file.
- **CODE_OF_CONDUCT.md:** Contributor Covenant 2.1 adopted.

### Fixed

- `demo.py` relative import (`from .hydra_aci.sdk import execute`) caused
  `ImportError` when running `python demo.py` from the repo root (P0-8).
- JSON-RPC error taxonomy (P2-1): Kernel now maps exceptions to the correct
  error codes (`-32700`, `-32600`, `-32601`, `-32602`, `-32603`) instead of
  returning `-32603` for all errors.
- VectorStore connection leak (P2-2): `head8_archive.py` wraps the client in
  a context manager; `close()` is called in kernel teardown state.
- MCP session-delete resource leak (P2-3): Session deletion now cleanly closes
  browser context and Head instances.
- Flaky networked test `test_case_077` (P3-3): CapSolver HTTP call patched
  before module import; passes under `pytest-socket --disable-socket`.

### Deprecated

- Direct instantiation of individual Head classes without going through
  `HydraSDK` is not supported and will raise a deprecation warning. Use
  `HydraSDK` as the public entry point.

---

## [0.1.0] — 2026-05-01

Initial prototype release.

- Eight-Head kernel FSM: Scout, Compiler, Sniffer, Schema, Camouflage, Vault,
  HITL Router, Archive.
- JIT tool-schema generation from accessibility tree and API traffic.
- Adapters: OpenAI, Anthropic, Bedrock, Gemini, LangChain, CrewAI, AutoGen,
  Hermes, KimiClaw, MCP, Antigravity.
- WebSocket JSON-RPC server.
- Docker image.
- Demo script.

[Unreleased]: https://github.com/Suraj1235/hydra-web/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/Suraj1235/hydra-web/releases/tag/v0.1.0
