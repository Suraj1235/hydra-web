# Using Hydra with OpenCode

Connect Hydra's browser-automation MCP server to OpenCode for AI-driven web interactions from your terminal.

## Prerequisites

1. Clone and install Hydra:
   ```bash
   git clone https://github.com/Suraj1235/Hydra-aci
   cd Hydra-aci
   pip install -e .
   playwright install chromium
   ```

2. (Optional but recommended) Generate a persistent credential vault key and set it in your environment:
   ```bash
   # Generate a base64-encoded 32-byte key
   python -c "import os, base64; print(base64.b64encode(os.urandom(32)).decode())"
   # Then export it:
   export HYDRA_VAULT_KEY=<your-generated-key>
   ```
   Without `HYDRA_VAULT_KEY`, the vault runs in-memory and credentials are lost when the server process exits.

## Configure

OpenCode supports two config scopes:

- **Project-scope** (recommended for per-repo use): `opencode.json` (or `opencode.jsonc`) in your project root.
- **Global scope** (available in all projects): `~/.config/opencode/opencode.json` on Linux/macOS, or `%APPDATA%\opencode\opencode.json` on Windows.

Both files are merged — project config overrides global for conflicting keys. For portability, placing config in the project root is recommended on Windows.

Create or edit the relevant file with the following content:

For project-scoped setup without manual editing:

```bash
hydra-connect install opencode --config opencode.json --env HYDRA_VAULT_KEY='{env:HYDRA_VAULT_KEY}'
hydra-connect install opencode --scope user --env HYDRA_VAULT_KEY='{env:HYDRA_VAULT_KEY}'
```

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "hydra": {
      "type": "local",
      "command": ["python", "-m", "hydra_aci.mcp_server"],
      "enabled": true,
      "environment": {
        "HYDRA_VAULT_KEY": "{env:HYDRA_VAULT_KEY}"
      }
    }
  }
}
```

**Alternative using the `hydra-mcp` console script** (installed by `pip install -e .`):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "hydra": {
      "type": "local",
      "command": ["hydra-mcp"],
      "enabled": true,
      "environment": {
        "HYDRA_VAULT_KEY": "{env:HYDRA_VAULT_KEY}"
      }
    }
  }
}
```

Note: OpenCode uses `"type": "local"` (not `"type": "stdio"`) for stdio servers, and the top-level key is `"mcp"` (not `"mcpServers"`). These are OpenCode-specific terms — different from Claude Desktop or Cursor config formats. The `command` field is an array: first element is the executable, remaining elements are arguments.

You can also set up an MCP server interactively via `opencode mcp add` in the CLI.

## Verify It Works

1. **Restart OpenCode.** Config changes are not hot-reloaded for MCP server entries — a full restart is required.
2. Confirm the `hydra` server appears in the active MCP tools list within OpenCode.
3. Ask the agent to navigate to a URL (e.g., "go to https://example.com") and perform a simple action (e.g., "click the first link"). Hydra tools should appear in the tool-call list before execution.

## Gotchas

- **Restart required.** Edits to `opencode.json` MCP entries do not take effect until OpenCode is restarted — hot-reload is not confirmed in the official docs.
- **Field name is `environment`, not `env`.** OpenCode's local server schema uses `"environment"` for passing env vars to the spawned process.
- **Use `{env:VAR_NAME}` interpolation.** Forward host environment variables into the server process with `"{env:HYDRA_VAULT_KEY}"` rather than hardcoding sensitive values.
- **Single browser session.** Each Hydra server process owns exactly one browser session. Multiple OpenCode instances each spawning Hydra will create independent sessions.
- **Config merge, not replace.** A project `opencode.json` MCP entry coexists with global entries unless the same server name conflicts.
- **MCP servers consume context tokens.** The OpenCode docs note that some MCP servers (e.g. GitHub) add 20k+ tokens to the context window. Hydra is lightweight but keep this in mind.
- **Advanced capabilities.** The `HYDRA_AUTHORIZED_USE` environment variable gates challenge-solving features that are off by default. Do not set it unless you have reviewed Hydra's policy and intend to enable those features.

---

Verified against: [https://opencode.ai/docs/mcp-servers/](https://opencode.ai/docs/mcp-servers/) and [https://opencode.ai/docs/config/](https://opencode.ai/docs/config/) — last checked 2026-06.
