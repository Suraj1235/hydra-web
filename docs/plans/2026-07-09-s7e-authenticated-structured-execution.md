# Authenticated Structured Execution Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Let `scrape`, `crawl`, and `extract` reuse an authenticated session through Head 6 without exposing cookies, bearer tokens, or API keys to the LLM-visible result surface.

**Architecture:** Add a domain-locked `RequestSigner` owned by Head 6 and a `SecurityVault.use_credentials(scope, callback)` entry point that passes the signer, not raw secret values, to structured execution code. The SDK keeps existing browser-backed scrape/crawl/extract behavior, but when `authenticated=True` it asks the vault to attach credentials internally, records only redaction-safe metadata, and propagates the option through crawl/extract.

**Tech Stack:** Python async/await, existing `SecurityVault`, existing SDK data API, existing `redact_secrets`, pytest.

---

### Task 1: Vault RequestSigner Contract

**Files:**
- Modify: `hydra_aci/heads/head6_vault.py`
- Test: `tests/test_vault_hardening.py`

**Step 1: Write failing tests**

Add tests that:
- create a scoped cookie/header secret;
- call `vault.use_credentials({"url": "https://example.com/private"}, callback)`;
- assert the callback receives a signer, not plaintext;
- assert `signer.sign_headers("https://example.com/private")` returns usable request headers;
- assert cross-domain signing raises `SecretScopeError`.

**Step 2: Verify red**

Run:

```bash
python -m pytest tests\test_vault_hardening.py::TestAuthenticatedRequestSigner -q
```

Expected: fails because `RequestSigner` / `use_credentials` do not exist.

**Step 3: Implement minimal vault code**

Add:
- `RequestSigner` class;
- `SecurityVault.use_credentials(scope, callback)`;
- scoped header/cookie attachment using existing `get_secret` and `_assert_secret_scope`;
- `redacted_metadata()` for SDK event/result use.

**Step 4: Verify green**

Run the same focused test and ensure it passes.

### Task 2: SDK Authenticated Scrape

**Files:**
- Modify: `hydra_aci/sdk.py`
- Test: `tests/test_data_api.py`

**Step 1: Write failing tests**

Add tests that:
- `scrape(..., authenticated=True)` routes through `vault.use_credentials`;
- the returned result includes redaction-safe auth metadata;
- raw cookie/token values never appear in the result.

**Step 2: Verify red**

Run:

```bash
python -m pytest tests\test_data_api.py::test_authenticated_scrape_uses_h6_cookies tests\test_data_api.py::test_authenticated_scrape_never_exposes_cookie_to_caller -q
```

Expected: fails because `scrape` does not accept `authenticated`.

**Step 3: Implement minimal SDK wiring**

Add `authenticated: bool = False` to `scrape`. When true, wrap page extraction with `self.vault.use_credentials({"url": full_url, "session": session_id}, callback)` and record only `auth: {"authenticated": true, "source": "H6", ...}` metadata.

**Step 4: Verify green**

Run the focused tests.

### Task 3: Crawl And Extract Propagation

**Files:**
- Modify: `hydra_aci/sdk.py`
- Test: `tests/test_data_api.py`

**Step 1: Write failing tests**

Add tests that:
- `crawl(..., authenticated=True)` still respects robots/rate gates and passes `authenticated=True` to each `scrape`;
- `extract(..., authenticated=True)` uses authenticated scrape in the LLM-backed dict-schema path.

**Step 2: Verify red**

Run:

```bash
python -m pytest tests\test_data_api.py::test_authenticated_crawl_respects_compliance_gates tests\test_data_api.py::test_authenticated_extract_uses_authenticated_scrape -q
```

Expected: fails because `crawl` / `extract` do not accept or propagate `authenticated`.

**Step 3: Implement minimal propagation**

Add `authenticated: bool = False` to `crawl` and `extract`. Pass the flag into internal `scrape` calls. Keep default behavior byte-compatible.

**Step 4: Verify green**

Run the focused tests.

### Task 4: Docs And Slice Verification

**Files:**
- Modify: `docs/integrations/authenticated-sessions.md`
- Modify: `docs/architecture.md`
- Modify: `docs/api.md`
- Modify: `docs/capability-compiler.md`
- Modify: `docs/comparison.md`

**Step 1: Document behavior**

Document that authenticated structured execution is opt-in, domain-locked, and redaction-safe.

**Step 2: Verify**

Run:

```bash
python -m pytest tests\test_vault_hardening.py::TestAuthenticatedRequestSigner tests\test_data_api.py -q
python -m py_compile hydra\heads\head6_vault.py hydra\sdk.py
git diff --check
```

If the machine can handle it, also run:

```bash
python -m pytest tests\ -q
```

**Step 3: Commit**

```bash
git add hydra\heads\head6_vault.py hydra\sdk.py tests\test_vault_hardening.py tests\test_data_api.py docs\plans\2026-07-09-s7e-authenticated-structured-execution.md docs\integrations\authenticated-sessions.md docs\architecture.md docs\api.md docs\capability-compiler.md docs\comparison.md
git commit -m "feat(auth): add authenticated structured execution [§7-E]"
```
