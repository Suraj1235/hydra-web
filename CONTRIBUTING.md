# Contributing to Hydra

Welcome, and thank you for considering a contribution to **Hydra**. Hydra is
licensed under `AGPL-3.0-only` and community-driven. Contributions of all kinds
are welcome: bug fixes, tests, docs, and architecture improvements.

---

## 1. Getting Oriented

| Resource | What it covers |
|---|---|
| [`README.md`](README.md) | Project overview and quick-start |
| [`AGENTS.md`](AGENTS.md) | Project conventions that all contributors (and agents) must follow |
| [`benchmarks/README.md`](benchmarks/README.md) | The testbed and the other benchmarks |
| [GitHub issues](https://github.com/Suraj1235/hydra-web/issues) | Work that is needed; new contributors start with **`good first issue`** |

The engine is in `hydra_aci/core`, the command line in `hydra_aci/cli`, and the
web and terminal screens in `hydra_aci/ui`.

---

## 2. Dev Environment Setup

### Prerequisites

- Python 3.11 through 3.13
- Git

### Steps

```bash
# 1. Clone
git clone https://github.com/Suraj1235/hydra-web.git
cd hydra-web

# 2. Create and activate a virtual environment
python -m venv .venv
# Linux / macOS
source .venv/bin/activate
# Windows (PowerShell)
.venv\Scripts\Activate.ps1

# 3. Install the project in editable mode with the test dependencies
pip install -e ".[dev,browser,decide]"

# 4. Install Chromium for Playwright (required for browser tests)
python -m playwright install chromium
```

On macOS only `127.0.0.1` exists by default, and the tests serve sites on
`127.0.0.2` to `127.0.0.127`. Add those loopback aliases as the `tests` job in
[`.github/workflows/ci.yml`](.github/workflows/ci.yml) does.

---

## 3. Running Tests and Checks Locally

These are the checks CI runs:

```bash
ruff check hydra_aci benchmarks tests
mypy hydra_aci --platform linux
mypy hydra_aci --platform win32
mypy hydra_aci --platform darwin
python -m pytest tests -q
```

`asyncio_mode` is **`strict`** in `pyproject.toml`, so every async test function
needs `@pytest.mark.asyncio`.

---

## 4. Project Conventions (from AGENTS.md)

These rules are mandatory:

1. **One engine.** Behaviour belongs in `hydra_aci/core`; the command line, the
   screens and the MCP servers only call it.
2. **Deterministic state transitions.** Every change of a run's state is
   explicit and tracked.
3. **Secrets through the vault only.** They never appear in model prompts, log
   output or traces.
4. **Honest identity.** No camouflage, stealth, fingerprint changes, user-agent
   disguise, CAPTCHA solving or identity rotation.
5. **Only the person approves.** No tool call or model output may approve a
   pause.
6. **Typed, async-first style.** Use type annotations throughout and
   `async`/`await` for I/O.

---

## 5. Code Style

- **Linter:** `ruff` (see commands above).
- **Type hints:** public functions and methods have complete annotations, and
  `mypy hydra_aci` stays clean on all three platforms.
- **Docstrings:** public classes and functions have a one-line summary.
- **Line length:** not enforced (E501 is ignored), but keep lines readable.

---

## 6. Tests Are Required

Every new feature or bug fix comes with tests.

- No test calls a real model or a live website. Model answers are scripted and
  sites are served on this machine.
- Browser behaviour is tested in a real Chromium.
- A bug fix adds a regression test that fails without it.
- Do not weaken or skip an existing test to make a change pass.

---

## 7. Pull Request Process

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
fix(kernel): guard against untracked state transition
docs(contributing): describe the testbed
```

### Checklist before opening a PR

- [ ] `ruff`, `mypy` and `pytest` pass
- [ ] New or changed behaviour is covered by tests
- [ ] Public APIs have type annotations and docstrings
- [ ] PR description links the related issue (e.g. `Closes #42`)
- [ ] PR is small and focused: one logical change per PR

### Review bar

- At least one maintainer approval is required before merge.
- CI must be green on every Python version and operating system declared by the workflow.
- Reviewers check the conventions in section 4 in addition to correctness.

---

## 8. Code of Conduct and License

Please be respectful and constructive in all project spaces. The repository's
[`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) is the authoritative reference.

All contributions are made under the **GNU Affero General Public License v3.0
only** (`AGPL-3.0-only`; see [`LICENSE`](LICENSE)).
By opening a pull request you confirm that you have the right to submit the
work and that it will be licensed under `AGPL-3.0-only`.

---

*Maintainer: Suraj Kuncham ([@Suraj1235](https://github.com/Suraj1235))*
