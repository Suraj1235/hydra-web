# Using Hydra with Cline

Connect the Hydra browser-automation MCP server to Cline (VS Code extension) via stdio transport.

## Prerequisites

1. Clone and install Hydra:
   ```bash
   git clone https://github.com/Suraj1235/Hydra-aci
   cd Hydra-aci
   pip install -e .
   playwright install chromium
   ```

2. (Optional) Set a persistent credential vault key. If omitted, credentials are stored in memory only and lost when the server process exits:
   ```bash
   # Generate a base64-encoded 32-byte key, e.g.:
   python -c "import os, base64; print(base64.b64encode(os.urandom(32)).decode())"
   # Then set it in your environment or directly in the config below:
   export HYDRA_VAULT_KEY=<your-base64-32-byte-key>
   ```

## Configure

Open the Cline MCP settings file. From inside VS Code: **Cline panel -> MCP Servers -> "Configure MCP Servers"**.

Direct file paths:

- **Windows:** `%APPDATA%\Code\User\globalStorage\saoudrizwan.claude-dev\settings\cline_mcp_settings.json`
- **macOS:** `~/Library/Application Support/Code/User/globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json`
- **Linux:** `~/.config/Code/User/globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json`

Add the `hydra` entry to the `mcpServers` object:

```json
{
  "mcpServers": {
    "hydra": {
      "transportType": "stdio",
      "command": "python",
      "args": ["-m", "hydra_aci.mcp_server"],
      "cwd": "/absolute/path/to/Hydra-aci",
      "env": {
        "HYDRA_VAULT_KEY": "your-base64-32-byte-key-here"
      },
      "disabled": false,
      "autoApprove": [],
      "timeout": 60
    }
  }
}
```

**Alternative:** If `pip install -e .` placed `hydra-mcp` on your `PATH`, you can omit `cwd` and use the console script instead:
```json
"command": "hydra-mcp",
"args": []
```

Replace `/absolute/path/to/Hydra-aci` with the actual path to your clone. Omit the `env` block entirely if you do not need a persistent vault.

## Verify It Works

1. Save the settings file. Cline detects changes to connection fields (`command`, `args`, `cwd`, `env`) and reconnects automatically. If tools do not appear within a few seconds, click **Restart** in the MCP Servers panel.
2. In the Cline MCP Servers panel, confirm `hydra` shows a green connected status and its tools are listed.
3. Run a quick smoke test — ask Cline to use Hydra to navigate somewhere:
   > "Use the hydra navigate tool to open https://example.com and return the page title."

Hydra runs a single browser session per server process. All tool calls within one Cline session share that session.

## Gotchas

- **Restart required for connection fields.** Changes to `command`, `args`, `cwd`, `env`, or `transportType` require a server reconnect. Cline triggers this automatically on save, but use the **Restart** button if in doubt. `autoApprove` and `timeout` are hot-reloaded without a restart.
- **Single browser session.** Each Hydra server process manages exactly one browser session. Parallel tool calls within a session are serialized through that session.
- **`cwd` matters.** Set `cwd` to the absolute path of your `Hydra-aci` checkout so Python can resolve the package correctly. This is not needed if you use the `hydra-mcp` console script and it is on your `PATH`.
- **No project-level config.** As of mid-2026, Cline's MCP config is global (one file for all workspaces). Per-project config is a requested feature but not yet shipped.
- **Vault key.** `HYDRA_VAULT_KEY` is optional. Without it the vault is in-memory only — credentials do not persist across server restarts.
- **Advanced capabilities** (challenge solving) are disabled by default and gated behind `HYDRA_AUTHORIZED_USE`. Do not enable this flag unless you understand the implications.
- **CLI variant.** If you use the Cline CLI (not the VS Code extension), the config file is `~/.cline/mcp.json` instead of the globalStorage path above.

---

Verified against: <https://learn.microsoft.com/en-us/azure/developer/azure-mcp-server/get-started/tools/cline> | <https://docs.cline.bot/mcp/configuring-mcp-servers> | <https://deepwiki.com/cline/cline/9.2-mcp-server-management> — last checked 2026-06.
