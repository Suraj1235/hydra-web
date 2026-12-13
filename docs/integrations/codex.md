# Using Hydra with Codex

Hydra ships a Codex Desktop plugin and a portable stdio MCP fallback. Both
paths start the same MCP engine, operator skill, and canonical capability
catalog.

## Prerequisites

Hydra requires Python 3.11-3.13. From a source checkout:

```bash
python -m pip install -e ".[browser,mcp]"
python -m hydra_aci install-browser
```

A vault key is optional. Without one, destination credentials stay in memory
and disappear when the MCP process exits. Never commit a vault key to a plugin
manifest or project config.

## Codex Desktop Plugin

From the Hydra repository root, register the local marketplace and install the
shared plugin:

```bash
codex plugin marketplace add .
codex plugin add hydra-aci@hydra-aci
```

The marketplace entry resolves `claude-plugin/`. Its `.codex-plugin` manifest,
operator skill, `.mcp.json`, and shell-free launcher are versioned together.
Restart Codex Desktop or open a new task after installation.

## Stdio MCP Fallback

Use the fallback when a Codex build does not load plugins, or when you only
want the MCP server. Add this to `~/.codex/config.toml`:

```toml
[mcp_servers.hydra]
command = "python"
args = ["-m", "hydra_aci.mcp_server"]
```

For project scope, use `.codex/config.toml` in a Codex-trusted repository.
The console script is equivalent when it is on the PATH visible to Codex:

```toml
[mcp_servers.hydra]
command = "hydra-mcp"
```

The CLI and Hydra installer can write the same entry:

```bash
codex mcp add hydra -- python -m hydra_aci.mcp_server
hydra-connect install codex --scope user
```

## Verify the Effective Process

Run verification from the Python environment used by Codex:

```bash
hydra-connect doctor --json
hydra-connect verify codex --session-smoke --json
```

Hydra distinguishes `configured`, `launchable`, `protocol_ready`, and
`session_ready`. A config file by itself is not reported as ready. The doctor
also detects the obsolete `hydra.mcp_server` module path and provides a repair
without replacing unrelated TOML settings.

After a successful handshake, Codex should expose `hydra_run`, `hydra_mount`,
`hydra_call_tool`, `hydra_refresh`, and mounted-site tools. `hydra_run` accepts a
goal without requiring a URL; destination resolution selects and verifies a
candidate before answering.

## Live Preview and Human Handoff

Mounted browser sessions expose `hydra_open_preview`, `hydra_preview_status`,
and `hydra_close_preview`. MCP Apps-capable Codex builds can render the local
component. Other builds receive a short-lived `127.0.0.1` link. The bearer
credential is component-only metadata, frames never leave loopback, and every
click, key, scroll, and resize is applied through H5. Cookies, destination HTML,
payment details, and typed values do not enter model-visible MCP output.

## Notes

- Pass the optional `session` key to maintain independent mounts. Omitting it
  keeps the simple default-session workflow.
- Hydra emits `tools/list_changed` and resource-update notifications after
  mount, navigation, and refresh. Clients that do not consume them may need a
  new task to refresh their tool view.
- Private, loopback, and cloud-metadata destinations are denied by default.
  Explicitly allow local test hosts with `HYDRA_EGRESS_ALLOW_HOSTS`.
- Advanced challenge and fingerprint capabilities require the one-time Hydra
  authorization. That grant is separate from a vault key.

References: [Codex MCP](https://developers.openai.com/codex/mcp) and
[Codex configuration](https://developers.openai.com/codex/config-reference).
Last checked: 2026-07-28.
