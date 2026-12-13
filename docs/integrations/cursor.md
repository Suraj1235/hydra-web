# Using Hydra with Cursor

Connect Hydra's browser-automation MCP server to Cursor for AI-driven web interactions directly from your editor.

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

Cursor supports two config scopes:

- **Project-scope** (recommended for per-repo use): `.cursor/mcp.json` in your project root.
- **Global scope** (available in all projects): `~/.cursor/mcp.json` on macOS/Linux, or `%USERPROFILE%\.cursor\mcp.json` on Windows.

Project config takes precedence over global when both are present.

For setup without manual editing:

```bash
hydra-connect install cursor --scope project
hydra-connect install cursor --scope user
```

Create or edit the relevant file with the following content:

```json
{
  "mcpServers": {
    "hydra": {
      "command": "python",
      "args": ["-m", "hydra_aci.mcp_server"],
      "env": {
        "HYDRA_VAULT_KEY": "${env:HYDRA_VAULT_KEY}"
      }
    }
  }
}
```

**Alternative using the `hydra-mcp` console script** (installed by `pip install -e .`):

```json
{
  "mcpServers": {
    "hydra": {
      "command": "hydra-mcp",
      "args": [],
      "env": {
        "HYDRA_VAULT_KEY": "${env:HYDRA_VAULT_KEY}"
      }
    }
  }
}
```

You can also keep `HYDRA_VAULT_KEY` out of the JSON entirely by using the `envFile` field (stdio servers only):

```json
{
  "mcpServers": {
    "hydra": {
      "command": "hydra-mcp",
      "envFile": "/absolute/path/to/.env"
    }
  }
}
```

## Verify It Works

1. **Fully quit and relaunch Cursor.** Stdio MCP servers are spawned as child processes at startup — they are not hot-reloaded.
2. Open **Cursor Settings → Features → MCP → Tools and MCP Servers** and confirm the `hydra` server appears and shows a green status.
3. In a Cursor chat, ask the agent to navigate to a URL (e.g., "go to https://example.com") and perform a simple action (e.g., "click the first link"). Hydra tools should appear in the tool-call list before execution.
4. Cursor asks for tool-call approval by default. Approve each tool call or adjust permissions in `permissions.json` if you want auto-approval.

## Gotchas

- **Restart required.** Stdio servers are launched at Cursor startup. Edits to `mcp.json` do not take effect until Cursor is fully quit and relaunched.
- **PATH matters.** The `command` field must resolve to the correct interpreter. If `python` or `hydra-mcp` points to the wrong environment, use the full absolute path (e.g., `/path/to/venv/bin/python` or `C:\path\to\venv\Scripts\hydra-mcp.exe` on Windows).
- **Single browser session.** Each Hydra server process owns exactly one browser session. Starting a second Cursor window that also starts Hydra will create a second independent session.
- **`envFile` is stdio-only.** The `envFile` field is not supported for remote HTTP/SSE servers.
- **Config interpolation.** Use `${env:VAR_NAME}` for environment variables, `${userHome}` for the home directory, and `${workspaceFolder}` for the project root in `command`, `args`, `env`, `url`, and `headers` fields.
- **Project vs. global scope.** `.cursor/mcp.json` only applies when that project folder is open. Use the global config if you want Hydra available across all projects.
- **Keep Cursor updated.** CVE-2025-59944 (patched in Cursor 1.7) allowed config file overwrites via differently-cased paths on case-insensitive filesystems (Windows/macOS).
- **Advanced capabilities.** The `HYDRA_AUTHORIZED_USE` environment variable gates challenge-solving features that are off by default. Do not set it unless you have reviewed Hydra's policy and intend to enable those features.
- **Headless/agent mode.** When running `cursor agent`, pass `--approve-mcps` to skip interactive tool-call approval prompts.

---

Verified against: [https://cursor.com/docs/mcp](https://cursor.com/docs/mcp) — last checked 2026-06.
