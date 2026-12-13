# Public Setup Usability Design

**Goal:** Make Hydra usable for public testers with one setup command after installation.

**Design:** Keep `hydra-connect install` and `hydra-connect verify` as the auditable low-level primitives, and add a higher-level setup orchestrator over them. `hydra-connect setup` installs Hydra into one or more supported harness configs, while `hydra-setup` is a direct console alias for that setup flow. Verification remains opt-out through `--no-verify` because first-run smoke checks are valuable, but public docs use `--no-verify` for config-only setup followed by an explicit harness verify command.

**Supported Harnesses:** Codex, Claude Code, Cursor, Cline, Windsurf, Gemini CLI, Antigravity, OpenCode, and OpenClaw through the existing harness renderers.

**Public Flow:**

```bash
pip install -e .
playwright install chromium
hydra-setup --all --no-verify
hydra-connect verify codex --session-smoke
```

**Safety:** The setup command writes each harness independently and reports per-harness status. One malformed or unsupported config does not hide the state of other integrations. Advanced capabilities still require explicit `--authorize` or separate `hydra-authorize`.

**Reversibility:** Public testing is now reversible through `hydra-connect uninstall <harness>`. The command removes only Hydra's MCP server entry from Codex TOML, shared `.mcp.json`, Gemini/Antigravity settings, OpenCode config, or OpenClaw agent config while preserving unrelated servers and harness settings. This gives testers and agents a clean loop: detect, setup/install, verify, uninstall, then reinstall with explicit `--config`, `--python`, or `--scope` when needed.
