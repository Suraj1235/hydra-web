# Using Hydra with Google Antigravity

Register Hydra as a local stdio MCP server so Antigravity can call Hydra's
browser and API tools.

> **Source note:** Google documents Antigravity MCP setup through a shared
> `mcp_config.json` file under `~/.gemini/config/`. See
> [Antigravity MCP docs](https://antigravity.google/docs/mcp).

---

## Prerequisites

1. Install Hydra:

   ```bash
   git clone https://github.com/Suraj1235/Hydra-aci
   cd Hydra-aci
   pip install -e .
   playwright install chromium
   ```

2. Optional but recommended: set `HYDRA_VAULT_KEY` to a base64-encoded 32-byte
   key if you want durable encrypted vault storage.

---

## Configure

Use `hydra-connect`:

```bash
hydra-connect install antigravity
```

By default this writes:

```text
~/.gemini/config/mcp_config.json
```

The generated shape is:

```json
{
  "mcpServers": {
    "hydra": {
      "command": "python",
      "args": ["-m", "hydra_aci.mcp_server"]
    }
  }
}
```

Forward environment variables into the MCP child process when needed:

```bash
hydra-connect install antigravity --env HYDRA_VAULT_KEY=$HYDRA_VAULT_KEY
```

If your Antigravity installation uses a custom path:

```bash
hydra-connect install antigravity --config /path/to/mcp_config.json
```

---

## Verify

1. Restart Antigravity or reload MCP tools.
2. Confirm the `hydra` MCP server appears.
3. Ask Antigravity to use Hydra to navigate to `https://example.com` and report
   the page title.

---

## Notes

- Hydra is registered as a stdio MCP server, not an HTTP endpoint.
- Call `navigate` first to open a browser-backed Hydra session.
- If Antigravity launches a different Python than the one where Hydra is
  installed, pass an explicit interpreter path with `--config` plus a manually
  edited `command`, or install Hydra into the Python Antigravity can spawn.
