# Contributing to Hydra

Welcome, and thank you for considering a contribution to **Hydra** — the open
Agent–Computer Interface (ACI) that lets any agent control any website with a
single line of code.  
Hydra is licensed under `AGPL-3.0-only` and community-driven. Contributions of
all kinds are welcome: bug fixes, new adapters, tests, docs, and architecture
improvements.

---

## 1. Getting Oriented

Before writing code, spend a few minutes reading the lay of the land:

| Resource | What it covers |
|---|---|
| [`README.md`](README.md) | Project overview and quick-start |
| [`docs/architecture.md`](docs/architecture.md) | Kernel + 8 Heads deep-dive |
| [`AGENTS.md`](AGENTS.md) | Project conventions that all contributors (and agents) must follow |
| Production-readiness plan | Tracked in the repo's GitHub Issues / project board — this is the best place to find work that is actively needed |

The **good places to start** are tagged **`good first issue`** on the issue
tracker. High-impact work is organized by the root [`plan.md`](plan.md), with
focused issues used to claim a reviewable slice.

---

## 2. Dev Environment Setup

### Prerequisites

- Python 3.9 through 3.13 (the current CI matrix; see `plan.md` for the planned 3.11+ release baseline)
- Git

### Steps

```bash
# 1. Clone
git clone https://github.com/Suraj1235/Hydra-aci.git
cd Hydra-aci

# 2. Create and activate a virtual environment
python -m venv .venv
# Linux / macOS
source .venv/bin/activate
# Windows (PowerShell)
.venv\Scripts\Activate.ps1

# 3. Install the project in editable mode with dev dependencies
pip install -e ".[dev]"

# 4. Install Chromium for Playwright (required for browser tests)
playwright install chromium
```

### Optional extras

Install only the extras you need for the area you are working on:

```bash
# LLM adapters (langchain-core, anthropic, google-generativeai)
pip install -e ".[adapters]"

# MCP support
pip install -e ".[mcp]"

# Vector / embedding support
pip install -e ".[vector]"

# Everything at once
pip install -e ".[dev,adapters,mcp,vector]"
```

---

## 3. Running Tests and Checks Locally

**Mirror CI exactly before pushing** — this avoids the "it passed locally"
surprise.

### Syntax / compile check

CI verifies that every core module compiles cleanly.  Run the same check
locally against any file you edited:

```bash
python -m py_compile hydra_aci/sdk.py
python -m py_compile hydra_aci/kernel.py
# ... repeat for any file you changed, or run the full list from ci.yml
```

### Tests

```bash
python -m pytest tests/ --tb=short -q
```

`asyncio_mode` is set to **`strict`** in `pyproject.toml`, so every async test
function must be decorated with `@pytest.mark.asyncio`.  Missing the decorator
will cause the test to be collected but not awaited, producing a false pass or
a confusing error.

### Lint

```bash
pip install ruff   # if not already installed
ruff check hydra_aci/ tests/ --ignore=E501,W291,W293 --select=E,F,W
```

The ignored rules (E501 line length, W291/W293 trailing whitespace) are
intentional project-wide exceptions — do not introduce new suppressions without
discussion.

All three checks (compile, pytest, ruff) must be green before a PR is opened.

---

## 4. Project Conventions (from AGENTS.md)

These rules are mandatory, not advisory:

1. **Single-responsibility Heads** — Each of the 8 Heads (`hydra_aci/heads/`) owns
   exactly one concern.  Do not add cross-cutting logic to a Head.  If a
   feature genuinely spans multiple Heads, coordinate through the Kernel.

2. **Deterministic FSM transitions** — The Orchestration Kernel manages browser
   sessions as a formal finite state machine.  Every state transition must be
   explicit and tracked.  Do not introduce untracked or implicit state changes
   in the Kernel or any Head.

3. **Secrets through the Vault only** — Sensitive tokens and credentials must
   be processed exclusively through **Head 6 (Vault)** and injected via browser
   DevTools/DOM.  They must never appear in LLM prompts, log output, or traces.
   No exceptions.

4. **Camouflage for external domains** — **Head 5 (Camouflage)** must be used
   for all active browser navigation and human-paced input when interacting with
   external domains.  This is a security and anti-detection requirement, not an
   optimisation.

5. **Typed, async-first style** — Use Python type annotations throughout.
   Prefer `async`/`await` for all I/O.  Avoid synchronous blocking calls in
   async contexts.

---

## 5. Code Style

- **Formatter / linter:** `ruff` (see commands above).  No other linter is
  required.
- **Type hints:** All public functions and methods must have complete type
  annotations on parameters and return values.
- **Docstrings:** Public classes and functions should have a one-line summary
  docstring.  Use plain prose; no specific docstring format is enforced yet.
- **Async/await:** All I/O — network, file, browser — must be `async`.  Do not
  call `asyncio.run()` inside library code.
- **Line length:** Not enforced (E501 is ignored), but keep lines readable.
  Splitting long function signatures across lines is encouraged.

---

## 6. The Adapter Pattern

Adapters live in `hydra_aci/adapters/`.  Each adapter wraps a specific LLM SDK or
agent framework and exposes Hydra's tools to it.

All adapters inherit from the shared `BaseAdapter` contract. Framework-specific
code must remain limited to schema/result translation; discovery, planning,
execution, authentication, verification, and persistence belong to the core
runtime.

When adding a new adapter:

- Add the new file to `hydra_aci/adapters/<name>.py`.
- Add a corresponding `python -m py_compile` line in
  `.github/workflows/ci.yml`.
- Add unit tests in `tests/` using mocks (see section 7).
- If the adapter requires a new optional dependency, add an extras group to
  `pyproject.toml`.

---

## 7. Tests Are Required

Every new feature or bug fix must include tests.  The bar is:

- **Unit tests only in the `tests/` directory** — no real network calls, no
  real browser launches, no external services.
- **Use mocks** to simulate the browser.  The existing test suite uses
  `MockPage` and similar mock objects — follow those patterns.
- **Test the state machine** (Kernel FSM transitions), SDK entry points, and
  any new Head or adapter logic.
- If you are fixing a bug, add a regression test that would have caught it.

If a test genuinely requires a live browser or network (e.g. an integration
test), place it in a separate directory or mark it so it is excluded from the
default `pytest` run.  Do not gate CI on live-network tests.

---

## 8. Pull Request Process

### Branch naming

```
feat/<short-description>
fix/<short-description>
docs/<short-description>
refactor/<short-description>
test/<short-description>
```

### Commits

Use [Conventional Commits](https://www.conventionalcommits.org/) style:

```
feat(vault): add key rotation support
fix(kernel): guard against untracked FSM transition in idle state
docs(contributing): add adapter pattern section
```

### Checklist before opening a PR

- [ ] All three local checks pass: `py_compile`, `pytest`, `ruff`
- [ ] New or changed behaviour is covered by tests
- [ ] Public APIs have type annotations and docstrings
- [ ] If adding an adapter: `ci.yml` compile step updated, extras group added
      if needed
- [ ] PR description links the related issue (e.g. `Closes #42`)
- [ ] PR is small and focused — one logical change per PR

### Review bar

- At least one maintainer approval is required before merge.
- CI must be green on every Python version and operating system declared by the workflow.
- Reviewers will check architecture compliance (section 4) in addition to
  correctness.

---

## 9. Good First Issues / Where Help Is Most Wanted

The production-readiness plan (see project board) is the definitive list, but
the following areas are actively seeking contributors right now:

- **Canonical adapter contracts** — add framework integrations that consume
  the shared capability descriptor without duplicating runtime behavior.
- **Test coverage** — many Heads and adapter paths have minimal test coverage.
  Adding tests with the existing mock patterns is a great first PR.
- **Documentation** — `docs/architecture.md` and per-Head docstrings can always
  be improved.  No code changes required.
- **Benchmark adapters** — add isolated category baselines and reproducible
  site-task evidence under the published methodology.
- **New adapters** — if your favourite LLM SDK or agent framework is not yet
  supported, an adapter contribution is very welcome (see section 6).

---

## 10. Code of Conduct and License

Please be respectful and constructive in all project spaces. The repository's
[`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) is the authoritative reference.

All contributions are made under the **GNU Affero General Public License v3.0
only** (`AGPL-3.0-only`; see [`LICENSE`](LICENSE)).
By opening a pull request you confirm that you have the right to submit the
work and that it will be licensed under `AGPL-3.0-only`.

---

*Maintainer: Suraj Kuncham ([@Suraj1235](https://github.com/Suraj1235))*
