# Using Hydra with Windsurf

Connect Hydra (browser-automation MCP server) to Windsurf / Devin Desktop so Cascade can drive a real browser on your behalf.

> **Note — rebrand:** Windsurf was renamed **Devin Desktop** on 2026-06-02 after acquisition by Cognition AI.
> The config file path and schema are unchanged. Official docs now live at
> [docs.devin.ai/desktop/cascade/mcp](https://docs.devin.ai/desktop/cascade/mcp)
> (docs.windsurf.com/windsurf/cascade/mcp issues a 307 redirect there).

---

## Prerequisites

```bash
git clone https://github.com/Suraj1235/Hydra-aci
cd Hydra-aci
pip install -e .
playwright install chromium
```

**Optional — persistent credential vault.**
Generate a 32-byte base64 key and set it in your shell environment before launching Windsurf:

```bash
# generate once and store somewhere safe
python -c "import os, base64; print(base64.b64encode(os.urandom(32)).decode())"
export HYDRA_VAULT_KEY="<your-base64-key>"   # Linux/macOS
# $env:HYDRA_VAULT_KEY = "<your-base64-key>" # Windows PowerShell
```

Without `HYDRA_VAULT_KEY` the vault runs in-memory (credentials lost on restart).

---

## Configure

The config is **global** (user-level). There is no per-project equivalent.

| Platform | Path |
|---|---|
| macOS / Linux | `~/.codeium/windsurf/mcp_config.json` |
| Windows | `%USERPROFILE%\.codeium\windsurf\mcp_config.json` |

You can also open it from the IDE: click the **MCPs** icon in the Cascade panel → **Configure**, or go to **Windsurf Settings → Cascade → MCP Servers → View raw config**.

Merge the `hydra` block into your existing `mcpServers` object (create the file if it does not exist):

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

**Alternative — console script** (if `pip install -e .` placed `hydra-mcp` on your `PATH`):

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

If your Python virtualenv is not on `PATH`, use the full absolute path in `command`
(e.g. `"/home/user/.venv/bin/python"` or `"C:\\Users\\you\\.venv\\Scripts\\python.exe"`).

---

## Verify it works

1. **Fully quit and reopen** Windsurf / Devin Desktop — MCP config changes require a full restart.
2. Open Cascade and check the MCP tools panel. Hydra tools (e.g. `hydra_navigate`, `hydra_click`) should appear in the tool list.
3. Run a quick sanity check in Cascade:

   > "Use hydra to navigate to https://example.com and return the page title."

   Cascade will call the Hydra tool, a Chromium window will open, and the title should come back in the response.

---

## Gotchas

- **Single browser session per server process.** Only one Chromium instance is managed at a time per running Hydra process.
- **Restart required.** After every edit to `mcp_config.json` you must fully quit and reopen the application; hot-reload is not supported.
- **Config is global, not per-project.** All workspaces share the same server list.
- **100-tool limit.** Cascade enforces a hard cap of 100 total MCP tools across all registered servers.
- **Env var interpolation.** Use `${env:VAR_NAME}` in config values to pull from the host shell environment (returns empty string if unset). Use `${file:/path/to/file}` to read a secret from a file. Both forms keep plaintext secrets out of the config file.
- **HYDRA_VAULT_KEY** can be referenced via `${env:HYDRA_VAULT_KEY}` or set as a literal base64 value. Omit the key entirely to run the vault in-memory.
- **`HYDRA_AUTHORIZED_USE`** gates advanced challenge-solving capabilities and is OFF by default. Do not set it unless you understand the implications.
- **Enterprise whitelist.** If an admin whitelists even one server, all non-whitelisted servers are blocked. Server ID matching is case-sensitive and must exactly match the key in `mcp_config.json` (here: `"hydra"`).

---

## Provenance

Verified against: [https://docs.devin.ai/desktop/cascade/mcp](https://docs.devin.ai/desktop/cascade/mcp)
(canonical Windsurf / Devin Desktop MCP docs — docs.windsurf.com/windsurf/cascade/mcp 307-redirects here as of 2026-06).

Additional references:
- https://fast.io/resources/windsurf-mcp-setup-guide/
- https://natoma.ai/blog/how-to-enabling-mcp-in-windsurf
- https://www.digitalapplied.com/blog/windsurf-becomes-devin-desktop-ide-migration-2026
