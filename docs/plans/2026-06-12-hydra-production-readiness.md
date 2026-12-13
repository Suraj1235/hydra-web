# Hydra Production-Readiness Plan

**Date:** 2026-06-12
**Author:** Suraj Kuncham (Suraj1235)
**Status:** Draft v1

---

## Executive Summary

Hydra (internal version 2.0.0-dev) is a compelling late prototype of an Agent–Computer Interface that synthesizes typed, callable tools from live websites via accessibility-tree compilation and API discovery. The core architectural ideas — the eight-Head kernel, JIT schema generation, and multi-adapter support — are functional at a demo level. What separates the project from a credible 1.0 is a cluster of security vulnerabilities that would cause real harm if deployed (ephemeral encryption keys, unencrypted cookie storage, a JS "sandbox" that is not one), architectural debt that makes the codebase fragile and hard to extend (~70% adapter duplication, repeated browser lifecycle boilerplate), absent quality gates (no coverage measurement, no static analysis, all browser code mocked), a missing compliance layer required by the project's own authorized-use positioning, and developer-experience gaps that make adoption difficult. This plan addresses all of those concerns in a sequenced, dependency-aware order across six phases (P0–P5), culminating in a Definition of Done checklist that gates an honest 1.0 release.

---

## Current State Assessment

Hydra's kernel FSM, WebSocket JSON-RPC/MCP interface, and adapter surface are functional enough to run end-to-end demos. The eight Heads are coded and wired. However, the project ships with exploitable security defects (data loss on restart, unencrypted session cookies, a JavaScript filter trivially bypassed by any junior attacker), architectural patterns that guarantee bugs as the codebase grows (string-keyed session states, ad-hoc page lifecycle in five places, no shared adapter base), no measurable test coverage, and no robots.txt compliance despite a "default-safe" positioning claim. The version string "2.0.0-dev" overstates maturity; the codebase should carry a 0.x label until the 1.0 bar below is met.

### Known Issues — Severity Summary

| ID | Area | File(s) | Severity |
|----|------|---------|----------|
| P0-1 | Vault ephemeral key → data loss | `head6_vault.py:18-26,47-52` | Critical |
| P0-2 | Cookies stored unencrypted | `head6_vault.py:52` | Critical |
| P0-3 | JS "sandbox" bypassable blocklist | `action_executor.py:314-327` | Critical |
| P0-4 | Head 7 token injection | `head7_router.py:243-256` | High |
| P0-5 | Head 3 broken + dual-use credential capture | `head3_sniffer.py:36,97,99-123` | High |
| P0-6 | Secrets leak via dataclass repr | `config.py:76` | High |
| P0-7 | Unconditional `--no-sandbox` in browser launch | `enclave.py:83` | High |
| P0-8 | Hardcoded password + broken import in demo | `demo.py:3,29` | Medium |
| P1-1 | ~70% adapter duplication + arity/key/shape bugs | `hydra_aci/adapters/*` | High |
| P1-2 | Page lifecycle boilerplate repeated 5× | `sdk.py:336-447` | High |
| P1-3 | Bare-string session states (no enum) | `kernel.py:22` | Medium |
| P1-4 | Untyped `page` params | `action_executor.py`, `enclave.py` | Medium |
| P1-5 | Hardcoded timeout/size values | `action_executor.py:130,247`; `kernel.py:191` | Medium |
| P1-6 | Thread-unsafe SDK singleton | `sdk.py:549` | Medium |
| P1-7 | Invalid MCP version `"latest"` | `mcp.py:18,24` | Medium |
| P1-8 | CrewAI monkeypatch fragility; LangChain async crash | `crewai.py:124`; `langchain_tools.py:73,107` | Medium |
| P2-1 | JSON-RPC always returns -32603 | `kernel.py:144` | Medium |
| P2-2 | VectorStore connection leak | `head8_archive.py:29` | Medium |
| P2-3 | MCP session-delete leak | `mcp_server.py:139-143` | Medium |
| P2-4 | Unbounded archive growth (no TTL/eviction) | `head8_archive.py` | Medium |
| P2-5 | Structured-log secret redaction missing; silent `except` | `kernel.py:49` | Medium |
| P3-1 | No coverage measurement | CI config | High |
| P3-2 | No static analysis (mypy/pyright) | CI config | Medium |
| P3-3 | Flaky networked test fires real HTTP in CI | `test_case_077` | High |
| P3-4 | Optional extras not installed in CI; matrix gaps | CI config | Medium |
| P3-5 | Split-brain `requirements.txt` vs `pyproject.toml` | repo root | Medium |
| P3-6 | No real-browser integration test | test suite | High |
| P3-7 | Dockerfile hardening gaps | `Dockerfile` | Medium |
| P3-8 | Test DB file not gitignored | `.gitignore` | Low |
| P4-1 | No robots.txt parsing/respect | Head 1 / Kernel | Critical |
| P4-2 | No global or per-domain rate limiting | Kernel / Head 1 | High |
| P4-3 | No authorized-use gating for Head 7 / capture paths | `head7_router.py`; `head3_sniffer.py` | High |
| P4-4 | No AUP.md or SECURITY.md | repo root | High |
| P5-1 | No API reference docs | `docs/` | Medium |
| P5-2 | No real usage examples | `docs/` | Medium |
| P5-3 | Version string overstates maturity; no CHANGELOG; no PyPI CI | `pyproject.toml` | Medium |
| P5-4 | README hero images point at wrong repo | `README.md` | Low |
| P5-5 | Stale v2 plan doc (CAPTCHA marked PENDING, actually done) | `docs/plans/` | Low |

---

## Phased Plan

### Phase P0 — Security & Correctness (blocking for any deployment)

---

#### P0-1 — Vault: stable key derivation and durable-key enforcement

**What:** Replace the per-process ephemeral AES key with a key derived from `HYDRA_VAULT_KEY` (PBKDF2 or Argon2id). If the env var is absent and there is existing ciphertext, refuse to start with a loud `CRITICAL` log and non-zero exit. If absent and there is no ciphertext, generate a key but write it to a user-controlled keyfile (with chmod 600) and warn loudly that it must be preserved.

**Why it matters:** Today every process restart silently renders all persisted secrets unreadable (`InvalidTag`). A vault that loses its data on restart is worse than no vault; it also hides credential errors under a confusing exception.

**Where:** `head6_vault.py:18-26, 47-52`

**Acceptance criteria:**
- `HYDRA_VAULT_KEY` set → round-trip encrypt/decrypt survives process restart.
- Absent key + existing ciphertext → non-zero exit + log at CRITICAL level.
- Absent key + fresh vault → keyfile created, warning emitted, test confirms round-trip.
- Unit test covers all three branches.

**Effort:** M
**Depends on:** —

---

#### P0-2 — Encrypt session cookies in Vault

**What:** Pipe session cookies through the same AES-256-GCM path used for secrets. Remove the plain-JSON cookie write at `head6_vault.py:52`.

**Why it matters:** Session cookies are bearer tokens equivalent in sensitivity to passwords; storing them as plain JSON alongside encrypted secrets defeats the point of the Vault.

**Where:** `head6_vault.py:52`

**Acceptance criteria:**
- Cookie values are encrypted at rest; a raw filesystem read returns ciphertext, not cookie strings.
- Round-trip (store → restart → load) returns original cookie values when vault key is stable (P0-1 done).
- Unit test confirms plain-text is absent from the stored file.

**Effort:** S
**Depends on:** P0-1

---

#### P0-3 — Replace JS "sandbox" with real isolation or remove the claim

**What:** The substring blocklist in `action_executor.py:314-327` (blocking `"fetch("`, `"eval("` etc.) is trivially bypassed via `window['fetch']` and many other patterns. Either: (a) execute untrusted JS in a Playwright isolated world with a Content-Security-Policy that disallows network and blocks the Fetch API, and drop the substring filter; or (b) remove the sandboxed claim entirely, gate `_evaluate_js` behind `HYDRA_AUTHORIZED_USE=1`, and document it as "arbitrary JS execution — caller is responsible."

**Why it matters:** Claiming sandbox isolation that does not exist gives downstream callers a false sense of security; it is a correctness bug with security consequences.

**Where:** `action_executor.py:314-327`

**Acceptance criteria:**
- Option (a): integration test confirms `window['fetch']('https://example.com')` throws inside the isolated world.
- Option (b): calling `_evaluate_js` without the flag raises `AuthorizationError`; no mention of "sandbox" remains in docs or comments.
- Chosen path documented in SECURITY.md (P4-4).

**Effort:** M
**Depends on:** —

---

#### P0-4 — Parameterize page.evaluate in Head 7 (token injection)

**What:** Replace the f-string interpolation of the solver token into `page.evaluate(f"...")` with `page.evaluate(fn_body, token)`, passing the token as a Playwright argument so it never touches the JS source string.

**Why it matters:** Any solver token containing JS metacharacters (quotes, semicolons, backticks) can break out of the intended expression and execute arbitrary code in the page context.

**Where:** `head7_router.py:243-256`

**Acceptance criteria:**
- Existing Head 7 tests pass with parameterized form.
- New unit test: token value `"'); alert(1); //"` does not produce a JS syntax error or unexpected behavior.

**Effort:** S
**Depends on:** —

---

#### P0-5 — Reframe Head 3 as schema-inference only; gate credential capture

**What:** Remove the logic that attempts to re-extract scrubbed headers (it returns `"[SCRUBBED]"` anyway — it is both broken and a dual-use risk). Head 3's public contract should be: infer API schemas from XHR/fetch traffic. Any credential forwarding or capture path must be removed from the default code path and, if retained at all, placed behind `HYDRA_AUTHORIZED_USE=1` + per-domain allowlist (P4-3).

**Why it matters:** The current code signals intent to forward captured credentials; that the scrubbing makes it non-functional today is an implementation accident, not a design guarantee.

**Where:** `head3_sniffer.py:36, 97, 99-123`

**Acceptance criteria:**
- No credential-forwarding logic present in default code path.
- Head 3 unit tests verify only schema-inference output.
- If gated capture path is retained, it requires authorized-use flag and is covered by AUP (P4-4).

**Effort:** M
**Depends on:** P4-3

---

#### P0-6 — Redact secrets from Config repr

**What:** Add `field(repr=False)` (or a custom `__repr__`) to `vault_key`, `capsolver_api_key`, `twocaptcha_api_key`, and any other credential fields in the Config dataclass.

**Why it matters:** `repr()` output (used in logs, tracebacks, debugger displays) will print credentials in plain text.

**Where:** `config.py:76`

**Acceptance criteria:**
- `repr(config_instance)` does not contain the value of any credential field.
- Unit test asserts `"HYDRA_VAULT_KEY_VALUE"` absent from `repr(Config(vault_key="HYDRA_VAULT_KEY_VALUE"))`.

**Effort:** S
**Depends on:** —

---

#### P0-7 — Conditional `--no-sandbox` in browser launch

**What:** Only pass `--no-sandbox` when running inside a container or when an explicit `HYDRA_NO_SANDBOX=1` flag is set (detect via `/proc/1/cgroup`, `/.dockerenv`, or a CI env var). Otherwise omit the flag.

**Why it matters:** `--no-sandbox` disables Chromium's primary renderer isolation. On non-container hosts it meaningfully expands the attack surface for malicious pages.

**Where:** `enclave.py:83`

**Acceptance criteria:**
- Non-container test environment launches Chromium without `--no-sandbox`.
- Container CI environment still passes (flag applied when detected).
- Function `is_containerized()` is unit-tested.

**Effort:** S
**Depends on:** —

---

#### P0-8 — Remove hardcoded password and fix demo import

**What:** Replace the hardcoded demo password in `demo.py:29` with a prompt or env-var read. Fix the broken relative import at `demo.py:3` so `python demo.py` works from the repo root.

**Why it matters:** Hardcoded passwords end up in git history and mislead users into thinking credential embedding is acceptable. A broken demo import blocks onboarding.

**Where:** `demo.py:3, 29`

**Acceptance criteria:**
- `python demo.py --help` runs without ImportError.
- No literal password string in `demo.py`.
- README demo instructions updated to match.

**Effort:** S
**Depends on:** —

---

### Phase P1 — Architecture

---

#### P1-1 — BaseAdapter refactor + fix arity/key/shape bugs

**What:** Extract a `BaseAdapter` (or `AdapterMixin`) in `hydra_aci/adapters/base.py` covering: tool-listing, tool-call dispatch, schema refresh, and error-response shaping. Migrate all 11 adapters to inherit from it. As part of the refactor, fix: (a) `mcp.py:111` calls `refresh_schemas` with 1 arg where the signature takes 2; (b) `hermes.py:46` uses key `tool_name` where the contract expects `name`; (c) `hermes.py`, `kimiclaw.py`, `mcp.py` return error shapes inconsistent with the other eight adapters.

**Why it matters:** ~70% duplication means every protocol-level fix must be applied 11 times; the existing bugs demonstrate this is already happening incorrectly.

**Where:** `hydra_aci/adapters/*`, `mcp.py:111`, `hermes.py:46`

**Acceptance criteria:**
- All 11 adapters subclass `BaseAdapter`.
- `refresh_schemas` has a single consistent signature called uniformly.
- All adapters return error responses in a documented, uniform shape.
- Adapter test suite passes with no regressions.

**Effort:** L
**Depends on:** —

---

#### P1-2 — `_with_page()` context manager in SDK

**What:** Extract the repeated create→start→goto→work→close browser lifecycle in `sdk.py:336-447` into a single `_with_page(url)` async context manager. Replace the five inline copies.

**Why it matters:** Five copies means five places where lifecycle bugs (page not closed on exception, missing teardown) must be fixed. This is the source of likely resource leaks under error conditions.

**Where:** `sdk.py:336-447`

**Acceptance criteria:**
- Single `_with_page` implementation; five call-sites use it.
- Exception in the body still closes the page (test via mock that raises inside the `async with` block).
- No behavioral regression in existing SDK tests.

**Effort:** M
**Depends on:** —

---

#### P1-3 — Enum for kernel session states

**What:** Replace bare string literals for FSM states (`"init"`, `"discovering"`, etc.) in `kernel.py:22` with a `SessionState(str, Enum)` so invalid transitions are caught by type-checkers and produce clear errors at runtime.

**Why it matters:** String state machines are a common source of subtle bugs (typos, state comparison with `==` vs `is`, impossible transitions that silently no-op).

**Where:** `kernel.py:22`

**Acceptance criteria:**
- `SessionState` enum exported from `hydra_aci.kernel`.
- All state comparisons and assignments in `kernel.py` use enum members.
- mypy/pyright (P3-2) passes over the module with no state-related errors.

**Effort:** S
**Depends on:** —

---

#### P1-4 — Type-annotate `page` parameters

**What:** Add `playwright.async_api.Page` type annotations to every function in `action_executor.py` and `enclave.py` that currently accepts `page` as an untyped parameter.

**Why it matters:** Untyped `page` params mean static analysis cannot catch wrong arguments (e.g., passing a `BrowserContext` instead of a `Page`).

**Where:** `action_executor.py`, `enclave.py`

**Acceptance criteria:**
- mypy/pyright (P3-2) reports zero `page`-related type errors in these two files.
- No runtime behavior changes.

**Effort:** S
**Depends on:** P3-2

---

#### P1-5 — Config-drive hardcoded values

**What:** Move hardcoded timeout, retry count, and WebSocket `max_size`/`ping_interval` values from `action_executor.py:130,247` and `kernel.py:191` into the `Config` dataclass with documented defaults.

**Why it matters:** Hardcoded values cannot be tuned without source edits; they also make testing flaky because tests cannot set a short timeout.

**Where:** `action_executor.py:130,247`; `kernel.py:191`

**Acceptance criteria:**
- Values are fields in `Config` with defaults matching current behavior.
- At least one test overrides a timeout value via `Config` and confirms the override is respected.

**Effort:** S
**Depends on:** —

---

#### P1-6 — Thread-safe SDK singleton

**What:** Protect the SDK singleton construction in `sdk.py:549` with a `threading.Lock` (or convert to a module-level `asyncio.Lock` for async callers).

**Why it matters:** Concurrent initialization races can produce two SDK instances sharing state, leading to undefined behavior in multi-threaded or multi-coroutine hosts.

**Where:** `sdk.py:549`

**Acceptance criteria:**
- Stress test: 50 threads simultaneously call `get_sdk()` → exactly one instance created (assert via constructor call count mock).

**Effort:** S
**Depends on:** —

---

#### P1-7 — Fix invalid MCP version string

**What:** Replace `"latest"` with a dated semver string (e.g., `"2024-11-05"`) in `mcp.py:18,24`, conforming to the MCP specification's version format.

**Why it matters:** `"latest"` is not a valid MCP version; peers that validate the field will reject the handshake.

**Where:** `mcp.py:18,24`

**Acceptance criteria:**
- Version string matches the MCP spec format.
- MCP adapter handshake test (or new unit test) asserts the exact version string.

**Effort:** S
**Depends on:** —

---

#### P1-8 — Fix CrewAI monkeypatch and LangChain async crash

**What:** Replace the `_run` monkeypatch in `crewai.py:124` with a proper subclass or protocol-compliant override. Fix the event-loop crash in `langchain_tools.py:73,107` when Hydra is used inside an already-running async host (e.g., FastAPI, Jupyter) — use `asyncio.get_event_loop().run_until_complete` conditionally or expose async variants.

**Why it matters:** The CrewAI monkeypatch breaks on any CrewAI internal refactor. The LangChain crash blocks a common integration pattern.

**Where:** `crewai.py:124`; `langchain_tools.py:73,107`

**Acceptance criteria:**
- CrewAI adapter uses a documented extension point, not `__dict__` patching.
- LangChain adapter's sync wrapper detects a running loop and uses `nest_asyncio` or an async-first API.
- Both adapters have passing tests that run in an async host context.

**Effort:** M
**Depends on:** P1-1

---

### Phase P2 — Reliability & Observability

---

#### P2-1 — JSON-RPC error taxonomy

**What:** Map kernel exceptions to the correct JSON-RPC error codes (`-32700` parse error, `-32600` invalid request, `-32601` method not found, `-32602` invalid params, `-32603` internal). Currently `kernel.py:144` returns `-32603` for all errors.

**Where:** `kernel.py:144`

**Acceptance criteria:**
- Unit tests for each error code confirm correct code is returned for each condition.
- Clients parsing the error code can distinguish protocol errors from application errors.

**Effort:** S
**Depends on:** —

---

#### P2-2 — Fix VectorStore connection leak

**What:** Wrap the VectorStore client in `head8_archive.py:29` in a context manager (`__enter__`/`__exit__` or async equivalents) and call `close()` in teardown. Register cleanup in the kernel's `teardown` state.

**Where:** `head8_archive.py:29`

**Acceptance criteria:**
- Mock-based test confirms `close()` is called even when an exception is raised during archive access.

**Effort:** S
**Depends on:** P1-2

---

#### P2-3 — Fix MCP session-delete resource leak

**What:** Ensure `mcp_server.py:139-143` properly cleans up session resources (browser context, Head instances) when a session is deleted, including under error conditions.

**Where:** `mcp_server.py:139-143`

**Acceptance criteria:**
- After session delete, no open file handles or browser processes remain (test via resource-count assertions or mocks tracking `close()` calls).

**Effort:** S
**Depends on:** —

---

#### P2-4 — Archive TTL and eviction policy

**What:** Add configurable TTL (default: 7 days) and max-row-count eviction to `site_profiles` and `execution_traces` tables in `head8_archive.py`. Run eviction on startup and on a background schedule.

**Where:** `head8_archive.py`

**Acceptance criteria:**
- Row inserted with timestamp older than TTL is absent after eviction run.
- Config fields `archive_ttl_days` and `archive_max_traces` documented with defaults.

**Effort:** M
**Depends on:** P1-5

---

#### P2-5 — Structured log redaction and fix silent except

**What:** (a) Add a log filter/formatter that redacts known secret patterns (vault key, API keys, tokens) from all structured log output. (b) Replace `except: pass` at `kernel.py:49` with `except Exception as e: logger.warning(...)` at minimum.

**Where:** `kernel.py:49`; logging configuration

**Acceptance criteria:**
- Test: log output for a request containing a mock API key does not include the key value.
- No bare `except: pass` blocks remain in `hydra_aci/` (enforced by a flake8/ruff rule in CI).

**Effort:** S
**Depends on:** —

---

### Phase P3 — Quality Gates

---

#### P3-1 — Add pytest-cov with minimum threshold

**What:** Add `pytest-cov` to dev dependencies; configure `--cov=hydra --cov-fail-under=70` in `pyproject.toml`. Set `70%` as the initial gate, raising it as coverage improves.

**Where:** CI config, `pyproject.toml`

**Acceptance criteria:**
- CI fails if coverage drops below threshold.
- Coverage report artifact uploaded in CI.

**Effort:** S
**Depends on:** —

---

#### P3-2 — Add mypy/pyright to CI

**What:** Add `mypy` (or `pyright`) to the CI lint step. Start with `--ignore-missing-imports` and `--no-strict` to establish a clean baseline, then tighten incrementally.

**Where:** CI config, `pyproject.toml`

**Acceptance criteria:**
- CI step `lint:types` passes on `main`.
- P1-3 and P1-4 items verified clean by this step.

**Effort:** S
**Depends on:** —

---

#### P3-3 — Fix flaky networked test

**What:** Patch/mock the CapSolver HTTP call in `test_case_077` *before* the module under test is imported, so the mock is in place when the call fires. Use `unittest.mock.patch` at the correct import path.

**Where:** `test_case_077`

**Acceptance criteria:**
- `test_case_077` passes with network blocked (run under `pytest-socket` with `--disable-socket`).
- No real HTTP traffic in CI test runs.

**Effort:** S
**Depends on:** —

---

#### P3-4 — Expand CI matrix and install optional extras

**What:** Add Python 3.10 and 3.12 to the test matrix (joining existing 3.9/3.11/3.13). Install `hydra[adapters,mcp,vector]` in the CI environment so optional-dependency code paths are exercised.

**Where:** CI config

**Acceptance criteria:**
- CI matrix shows 5 Python versions.
- At least one test exercises an adapter import guarded by an optional extra.

**Effort:** S
**Depends on:** P3-5

---

#### P3-5 — Unify `requirements.txt` and `pyproject.toml`

**What:** Make `pyproject.toml` the single source of dependency truth. Move `websockets` into `pyproject.toml` dependencies. Add `pydantic` to `pyproject.toml`. Regenerate `requirements.txt` from `pyproject.toml` (or remove it in favor of `pip install -e .[dev]`).

**Where:** `requirements.txt`, `pyproject.toml`

**Acceptance criteria:**
- `pip install -e .[dev]` from a clean virtualenv succeeds and all tests pass.
- No dependency exists only in `requirements.txt`.

**Effort:** S
**Depends on:** —

---

#### P3-6 — Add real-browser integration test

**What:** Add at least one integration test that launches a real Chromium instance via Playwright (not mocked), exercises `Protocol Scout` on a locally-served static HTML fixture, and asserts that at least one tool is synthesized. Gate it with a `@pytest.mark.integration` marker and a `HYDRA_INTEGRATION_TESTS=1` env guard.

**Where:** `tests/integration/`

**Acceptance criteria:**
- Test passes in CI when `HYDRA_INTEGRATION_TESTS=1` and Playwright browsers are installed.
- `BrowserEnclave.start()` and `Scout.scout()` have at least one non-mocked test path.

**Effort:** L
**Depends on:** P0-7, P1-2

---

#### P3-7 — Dockerfile hardening

**What:** (a) Add a non-root `hydra` user and `USER hydra` directive. (b) Add `HEALTHCHECK CMD ...`. (c) Resolve the `EXPOSE 8080` vs stdio MCP mismatch — document which transport the image serves and expose the right port (or remove the expose for stdio). (d) Fix layer ordering so dependency installation is cached before source copy.

**Where:** `Dockerfile`

**Acceptance criteria:**
- `docker run` starts as non-root (`id` returns uid≠0).
- `docker inspect` shows a `HEALTHCHECK` entry.
- Layer cache is not invalidated by source-only changes.

**Effort:** S
**Depends on:** —

---

#### P3-8 — Gitignore the test database

**What:** Add `test_hydra_cases_archive.db` (and `*.db` in the test directory) to `.gitignore`.

**Where:** `.gitignore`

**Acceptance criteria:**
- `git status` does not show the file after a test run.

**Effort:** S
**Depends on:** —

---

### Phase P4 — Compliance Layer

---

#### P4-1 — robots.txt parsing and respect

**What:** Before any HEAD request or navigation to a domain, fetch and parse `robots.txt` using a library such as `protego` or `robotparser`. Cache per domain (respect `Cache-Control`). Refuse navigation if `User-agent: *` (or the Hydra user-agent) disallows the path. Make this behavior configurable via `Config.respect_robots_txt` (default: `True`).

**Where:** Head 1 (`head1_scout.py`), Kernel navigation path

**Acceptance criteria:**
- Test with a locally-served `robots.txt` that disallows `/admin` → navigation to `/admin` raises `RobotsDisallowedError`.
- `respect_robots_txt=False` bypasses check (logged at WARNING level with a note requiring `HYDRA_AUTHORIZED_USE=1`).
- robots.txt result is cached; second navigation to same domain does not re-fetch.

**Effort:** M
**Depends on:** —

---

#### P4-2 — Rate limiting (global and per-domain)

**What:** Add a token-bucket rate limiter applied before every browser navigation and every API call emitted by Head 3. Defaults: 1 req/s global, 0.5 req/s per domain. Configurable via `Config.rate_limit_rps` and `Config.per_domain_rate_limit_rps`.

**Where:** Kernel navigation path, `head3_sniffer.py`

**Acceptance criteria:**
- Integration test: 10 rapid calls to the same domain are spaced ≥ 2 s apart (per-domain 0.5 rps).
- Rate-limit events logged at DEBUG level.

**Effort:** M
**Depends on:** P1-5

---

#### P4-3 — Authorized-use gating for Head 7 and capture paths

**What:** Wrap Head 7 (HITL/CAPTCHA auto-solve) and any retained credential-capture path (P0-5) in a guard that checks `HYDRA_AUTHORIZED_USE=1` and that the target domain appears in an explicit `HYDRA_AUTHORIZED_DOMAINS` allowlist. Fail loudly (raise `AuthorizationError`, non-zero exit) if either condition is unmet.

**Where:** `head7_router.py`; `head3_sniffer.py` (post P0-5)

**Acceptance criteria:**
- Calling Head 7 without the flag raises `AuthorizationError` with a message pointing to AUP.md.
- With the flag but domain absent from allowlist → same error.
- Unit tests for both conditions.

**Effort:** M
**Depends on:** P0-5, P4-4

---

#### P4-4 — Ship AUP.md and SECURITY.md

**What:** Write `AUP.md` (acceptable-use policy covering: authorized domains, prohibited uses, operator responsibility, liability disclaimer) and `SECURITY.md` (vulnerability reporting contact, response SLA [TODO: confirm], disclosure policy). Both placed at repo root.

**Where:** `AUP.md`, `SECURITY.md` (new files)

**Acceptance criteria:**
- Both files exist at repo root.
- `SECURITY.md` contains a contact method for vulnerability disclosure.
- `AUP.md` is referenced from `README.md` and from the `AuthorizationError` message (P4-3).

**Effort:** M
**Depends on:** —

---

### Phase P5 — DX & Release

---

#### P5-1 — API reference documentation

**What:** Generate API reference docs from docstrings using `pdoc` or `mkdocs` + `mkdocstrings`. Cover at minimum: `HydraSDK`, `Config`, `BaseAdapter`, `KernelState`, and all eight Head public interfaces. Host under `docs/api/`.

**Where:** `docs/api/` (new), CI

**Acceptance criteria:**
- `make docs` (or equivalent) generates HTML without errors.
- All public SDK methods have docstrings (enforced by `pydocstyle` or `ruff` rule).

**Effort:** M
**Depends on:** P1-1, P1-3

---

#### P5-2 — Real usage examples

**What:** Add `examples/` directory with at least three worked examples: (1) synthesize tools from an internal dashboard and call them via the OpenAI adapter, (2) use Hydra as an MCP server with a compatible client, (3) run Hydra in authorized mode with Head 7 against a locally-hosted test form. Each example must be runnable with `python examples/<name>.py` after `pip install -e .`.

**Where:** `examples/` (new)

**Acceptance criteria:**
- All three examples run to completion in CI (mocking external services where needed).
- `README.md` links to each example.

**Effort:** M
**Depends on:** P0-8, P4-3

---

#### P5-3 — Honest versioning, CHANGELOG, release CI, PyPI publish

**What:** (a) Reset version to `0.9.0-dev` (or similar 0.x) in `pyproject.toml` until the 1.0 DoD below is met. (b) Add `CHANGELOG.md` following Keep a Changelog format with an `[Unreleased]` section. (c) Add a GitHub Actions release workflow: tag `v*` → build sdist/wheel → publish to PyPI (or TestPyPI) via trusted publishing. (d) Update `pyproject.toml` metadata (homepage, description, classifiers).

**Where:** `pyproject.toml`, `.github/workflows/release.yml` (new), `CHANGELOG.md` (new)

**Acceptance criteria:**
- `importlib.metadata.version("hydra-aci")` returns a `0.x` string before 1.0 gate is passed.
- Release workflow runs successfully on a test tag push.
- `CHANGELOG.md` exists at repo root.

**Effort:** M
**Depends on:** P3-5

---

#### P5-4 — Fix README hero images

**What:** Replace the hero image URLs that currently point at the `open-dynamic-workflows` repository with assets hosted in this repo or an appropriate CDN path under `github.com/Suraj1235/Hydra-aci`.

**Where:** `README.md`

**Acceptance criteria:**
- All images in `README.md` render correctly when viewed at `github.com/Suraj1235/Hydra-aci`.
- No external repository is referenced for project assets.

**Effort:** S
**Depends on:** —

---

#### P5-5 — Update stale v2 plan doc

**What:** Update `docs/plans/2026-06-11-hydra-v2-completion.md` to reflect that CAPTCHA auto-solve is fully implemented in `head7_router.py:100-237` (not PENDING as currently marked). Add a note that the authoritative forward-looking plan is this document.

**Where:** `docs/plans/2026-06-11-hydra-v2-completion.md`

**Acceptance criteria:**
- The stale doc no longer marks CAPTCHA auto-solve as PENDING.
- A cross-reference to this plan document is added.

**Effort:** S
**Depends on:** —

---

## Definition of Done for 1.0

The following items are **all required** before tagging a `v1.0.0` release:

- [ ] **P0 complete:** All six security/correctness items (P0-1 through P0-8) resolved and verified by tests.
- [ ] **Vault durability:** Round-trip encrypt/decrypt survives process restart with a stable key.
- [ ] **No false sandbox claim:** `_evaluate_js` is either genuinely isolated or gated behind authorized-use flag.
- [ ] **Compliance layer live:** robots.txt respected by default (P4-1); rate limiting active (P4-2); authorized-use gating enforced (P4-3); AUP.md and SECURITY.md present (P4-4).
- [ ] **Test coverage ≥ 70%** measured by pytest-cov on CI; threshold enforced.
- [ ] **Static analysis passes:** mypy/pyright clean on `main` with no ignored errors.
- [ ] **No real-network calls in unit tests:** `test_case_077` and all others pass with `--disable-socket`.
- [ ] **At least one real-browser integration test** exercises Scout and BrowserEnclave end-to-end.
- [ ] **BaseAdapter refactor complete:** all 11 adapters subclass it; no known arity/key/shape bugs.
- [ ] **Dockerfile runs as non-root** with a HEALTHCHECK.
- [ ] **CHANGELOG.md present** and populated.
- [ ] **Version is honest 0.x** until this checklist is fully cleared; then bump to `1.0.0`.
- [ ] **README images render** from the correct repository.
- [ ] **AUP.md and SECURITY.md at repo root**, referenced from README.

---

## Sequencing / Milestones

### M1 — Security & Correctness

**Goal:** Safe to share externally for evaluation; no exploitable defects or false capability claims.

**Includes:** P0-1 through P0-8 (all P0), P2-5 (log redaction / silent except), P4-4 (AUP + SECURITY docs)

**Order:** P0-6 and P0-8 first (trivial, unblock demos). P0-1 → P0-2 (key before cookies). P0-3, P0-4, P0-7 in parallel. P0-5 → P4-4. P2-5 alongside P0 work.

**Relative effort:** ~7 S-items + 3 M-items ≈ medium sprint.

---

### M2 — Architecture, Quality Gates & Reliability

**Goal:** Codebase is maintainable, testable, and measurably correct; CI enforces standards.

**Includes:** All P1 (architecture), all P2 (reliability/observability), all P3 (quality gates)

**Order:** P3-5 (unify deps) first — unblocks matrix expansion (P3-4). P1-1 (BaseAdapter) and P1-2 (`_with_page`) are the anchor items; others depend on or are unblocked by them. P3-1 (coverage) and P3-2 (types) early to drive quality-gate enforcement of later work. P3-3 (flaky test) and P3-8 (gitignore) are quick wins. P3-6 (integration test) and P1-8 (async fixes) are the largest items in the milestone.

**Relative effort:** ~12 S-items + 6 M-items + 2 L-items ≈ two medium sprints.

---

### M3 — Compliance, DX & Release

**Goal:** Ready for public launch: compliant, documented, properly versioned, on PyPI.

**Includes:** P4-1 through P4-3 (compliance), P5-1 through P5-5 (DX + release)

**Order:** P4-1 and P4-2 (robots + rate limiting) in parallel. P4-3 depends on P0-5 and P4-4. P5-3 (versioning) early to establish honest semver baseline. P5-1 (API docs) and P5-2 (examples) depend on M2 architecture being stable. P5-4 and P5-5 are quick cleanup tasks.

**Relative effort:** ~5 S-items + 6 M-items ≈ one medium sprint.

---

## Out of Scope / Explicitly Deferred

| Item | Rationale |
|------|-----------|
| New Head implementations (beyond the 8 existing) | Scope freeze until 1.0 is stable |
| Additional LLM adapter integrations beyond current 11 | Post-1.0 |
| GUI or visual dashboard | Not part of ACI core; evaluate post-1.0 |
| Kubernetes / Helm deployment manifests | Operator concern; out of scope for library |
| Persistent multi-tenant session management | Architectural extension; deferred |
| Fine-tuned model for AX-tree parsing | Research item; deferred |
| Paid CAPTCHA-solve service integrations beyond CapSolver/2Captcha | Post-1.0, requires AUP update |

---

## Risks

| Risk | Likelihood | Impact | Mitigation |
|------|-----------|--------|------------|
| robots.txt compliance (P4-1) introduces latency visible to end users | Medium | Medium | Cache per-domain with appropriate TTL; async fetch on first visit only |
| BaseAdapter refactor (P1-1) causes adapter regressions | Medium | High | Feature-flag the new base class; run old and new adapters in parallel in CI until full migration confirmed |
| Real-browser integration test (P3-6) is flaky in CI due to timing | High | Medium | Use Playwright's built-in auto-wait and add explicit retry with `pytest-rerunfailures` |
| Authorized-use gating (P4-3) breaks existing users who rely on Head 7 without the flag | High | Medium | Provide a clear migration notice in CHANGELOG; grace period with a deprecation warning before hard enforcement |
| VectorStore dependency (P2-2) API differs across supported versions | Low | Medium | Pin the VectorStore dependency version in `pyproject.toml` extras; test against the pinned version |
| AUP.md legal review required before 1.0 | Medium | High [TODO: confirm] | Engage legal review during M2 so M3 is not blocked |
| PyPI name `hydra-aci` may be taken | Low | Medium [TODO: confirm] | Check name availability early in M3; reserve with a placeholder package if needed |
