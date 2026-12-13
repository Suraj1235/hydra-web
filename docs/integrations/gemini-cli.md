# Using Hydra with Gemini CLI

Wire Hydra as a stdio MCP server inside Gemini CLI for browser automation from your terminal.

## Prerequisites

```bash
git clone https://github.com/Suraj1235/Hydra-aci
cd Hydra-aci
pip install -e .
playwright install chromium
```

**Credential vault (optional but recommended):** Set `HYDRA_VAULT_KEY` to a base64-encoded 32-byte key before starting Gemini CLI. Without it, the vault runs in-memory and credentials are lost when the server process exits.

```bash
# Generate a key (do this once, store it safely)
python -c "import os, base64; print(base64.b64encode(os.urandom(32)).decode())"
export HYDRA_VAULT_KEY="<your-base64-key>"
```

## Configure

Edit `~/.gemini/settings.json` (global) or `.gemini/settings.json` in your project root (project-scoped). Project-level config overrides global config when both define the same server name.

For project-scoped setup without manual editing:

```bash
hydra-connect install gemini-cli --config .gemini/settings.json --env HYDRA_VAULT_KEY='$HYDRA_VAULT_KEY'
hydra-connect install gemini-cli --scope user
```

```json
{
  "mcpServers": {
    "hydra": {
      "command": "python",
      "args": ["-m", "hydra_aci.mcp_server"],
      "env": {
        "HYDRA_VAULT_KEY": "$HYDRA_VAULT_KEY"
      }
    }
  }
}
```

**Alternative — use the `hydra-mcp` console script** (installed by `pip install -e .`):

```json
{
  "mcpServers": {
    "hydra": {
      "command": "hydra-mcp",
      "args": [],
      "env": {
        "HYDRA_VAULT_KEY": "$HYDRA_VAULT_KEY"
      }
    }
  }
}
```

> If `hydra-mcp` is not on your PATH (e.g. installed inside a virtualenv), use the full path to the script or fall back to the `python -m hydra_aci.mcp_server` form above.

To register via the CLI instead of editing the file manually:

```bash
# Project scope (default)
gemini mcp add hydra python -m hydra_aci.mcp_server

# Global scope
gemini mcp add --scope user hydra python -m hydra_aci.mcp_server
```

## Verify It Works

1. **Restart Gemini CLI** — MCP servers are discovered at startup; the running session will not pick up config changes.

2. **Check connection status:**
   ```bash
   gemini mcp list
   ```
   Hydra should appear as `Connected`. If it shows `Disconnected`, run `gemini trust` in your working directory (stdio servers require the folder to be trusted).

3. **Confirm tools are available** — inside a Gemini CLI session, ask:
   ```
   What MCP tools do you have available?
   ```

4. **Run a first task:**
   ```
   Navigate to https://example.com and tell me the page title.
   ```

## Gotchas

- **Restart required.** Any edit to `settings.json` requires fully exiting and restarting Gemini CLI. There is no hot-reload.

- **Server name — no underscores.** Use `hydra` or `hydra-agent` as the key, not `hydra_agent`. The policy parser splits on the first underscore after `mcp_`, which causes permission failures.

- **`HYDRA_VAULT_KEY` is stripped by default.** Gemini CLI sanitizes host environment variables matching `*KEY*`, `*TOKEN*`, `*SECRET*`, and `*PASSWORD*` before passing them to the subprocess. You must explicitly re-declare `HYDRA_VAULT_KEY` in the `env` block (as shown above) to make it available to Hydra.

- **Project config wins.** If both `~/.gemini/settings.json` and `.gemini/settings.json` define a server named `hydra`, the project-level entry takes precedence.

- **`gemini mcp add` defaults to project scope.** Add `--scope user` if you want global registration.

- **Default timeout is 10 minutes (600,000 ms).** Sufficient for most browser automation tasks; tune with the `timeout` field (in milliseconds) if needed.

- **`HYDRA_AUTHORIZED_USE` is off by default.** Advanced/challenge-solving capabilities in Hydra are gated behind this env var. Do not enable it unless you understand the implications — it is not required for normal MCP operation.

---

Verified against: https://google-gemini.github.io/gemini-cli/docs/tools/mcp-server.html — https://github.com/google-gemini/gemini-cli/blob/main/docs/tools/mcp-server.md — Last checked 2026-06.
