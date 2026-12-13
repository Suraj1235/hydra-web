# Using Hydra with Claude Code

Hydra ships one plugin bundle for Claude Code and Codex Desktop, plus a
portable stdio MCP fallback. Both routes use the same runtime and operator
skill.

## Prerequisites

Hydra requires Python 3.11-3.13. From a source checkout:

```bash
python -m pip install -e ".[browser,mcp]"
python -m hydra_aci install-browser
```

A persistent H6 vault key is optional. Without one, destination credentials
remain in memory and disappear when the server exits. Keep that value in the
host environment, never in a committed plugin manifest.

## Shared Plugin Bundle

Point Claude Code's plugin marketplace or plugin loader at `claude-plugin/`.
The directory contains `.claude-plugin/plugin.json`, the shared `.mcp.json`, a
shell-free relative launcher, and the `hydra-operator` skill. Restart Claude
Code after installation and approve the project plugin when prompted.

## Stdio MCP Fallback

Claude Code flags must precede the server name; the child command follows `--`:

```bash
# Local scope
claude mcp add --transport stdio hydra -- python -m hydra_aci.mcp_server

# Project scope
claude mcp add --transport stdio --scope project hydra -- python -m hydra_aci.mcp_server

# User scope
claude mcp add --scope user --transport stdio hydra -- python -m hydra_aci.mcp_server

# Installed console-script alternative
claude mcp add --transport stdio hydra -- hydra-mcp
```

The equivalent project `.mcp.json` is:

```json
{
  "mcpServers": {
    "hydra": {
      "type": "stdio",
      "command": "python",
      "args": ["-m", "hydra_aci.mcp_server"]
    }
  }
}
```

On Windows, use the absolute Python path when Claude Code cannot resolve the
environment where Hydra is installed.

## Verify the Effective Process

```bash
claude mcp list
claude mcp get hydra
hydra-connect verify claude-code --session-smoke --json
```

Open `/mcp` inside Claude Code to inspect connectivity. Hydra reports a harness
ready only after the exact configured process initializes MCP and lists tools;
configuration presence alone is not enough.

The main tools are `hydra_run`, `hydra_mount`, `hydra_call_tool`, and
`hydra_refresh`. `hydra_run` accepts a goal without a URL. Generated site tools
share the same canonical IR as imported MCP apps.

## Live Preview and Human Handoff

`hydra_open_preview` exposes a mounted browser through an MCP Apps component
where supported, with a short-lived loopback link as the fallback. Preview
frames and user input stay on `127.0.0.1`; direct input is routed through H5,
and credentials or payment details never enter model-visible tool output.

## Notes

- `--` is mandatory in `claude mcp add` commands, and flag order matters.
- Project MCP servers require a one-time approval. Reset a rejected choice with
  `claude mcp reset-project-choices`.
- Pass Hydra's optional `session` key for independent mounted contexts; omit it
  for the default-session path.
- Set `MCP_TIMEOUT` before starting Claude Code when a slow machine needs a
  longer initial process deadline.
- Advanced challenge and fingerprint capabilities require the separate,
  one-time Hydra authorization.

References: [Claude Code MCP](https://code.claude.com/docs/en/mcp) and
[MCP quickstart](https://code.claude.com/docs/en/mcp-quickstart).
Last checked: 2026-07-28.
