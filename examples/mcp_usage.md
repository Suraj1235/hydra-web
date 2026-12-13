# Using Hydra as an MCP Server

Hydra ships with a built-in [Model Context Protocol (MCP)](https://modelcontextprotocol.io/)
server.  Any MCP-compatible client — Claude Desktop, Cursor, Continue, or your own
application — can connect to it and invoke Hydra-synthesized tools over a standard
JSON-RPC/WebSocket channel.

---

## Quick start

### 1. Install Hydra

```bash
pip install -e ".[mcp]"
```

### 2. Start the MCP server

```bash
# Default transport: stdio (recommended for Claude Desktop / Cursor)
python -m hydra_aci.mcp_server

# Optional: WebSocket transport on a specific port
python -m hydra_aci.mcp_server --transport websocket --port 8765
```

The server writes a startup banner to stderr so you can tell it is running.

---

## Wiring into Claude Desktop

Add the following block to `~/Library/Application Support/Claude/claude_desktop_config.json`
(macOS) or `%APPDATA%\Claude\claude_desktop_config.json` (Windows):

```json
{
  "mcpServers": {
    "hydra": {
      "command": "python",
      "args": ["-m", "hydra_aci.mcp_server"],
      "env": {
        "HYDRA_VAULT_KEY": "your-stable-vault-key-here"
      }
    }
  }
}
```

Restart Claude Desktop.  You should see a hammer icon in the toolbar indicating
that Hydra tools are available.

---

## Wiring into a Python MCP client

```python
import asyncio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    server_params = StdioServerParameters(
        command="python",
        args=["-m", "hydra_aci.mcp_server"],
        env={"HYDRA_VAULT_KEY": "your-stable-vault-key-here"},
    )

    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            # List all tools Hydra has synthesized
            tools = await session.list_tools()
            for tool in tools.tools:
                print(tool.name, "-", tool.description)

            # Call a specific synthesized tool
            result = await session.call_tool(
                "execute_web_action",
                arguments={
                    "target": "duckduckgo.com",
                    "goal": "search for 'AI agents'",
                    "mode": "stealth",
                },
            )
            print(result.content)

asyncio.run(main())
```

---

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `HYDRA_VAULT_KEY` | *(none)* | AES-256-GCM vault key.  Must be set if persisted secrets exist. |
| `HYDRA_AUTHORIZED_USE` | `0` | Set to `1` to enable Head 7 (CAPTCHA auto-solve) and advanced capture paths. |
| `HYDRA_AUTHORIZED_DOMAINS` | *(none)* | Comma-separated list of domains authorised for Head 7 use. |
| `HYDRA_NO_SANDBOX` | `0` | Set to `1` to pass `--no-sandbox` to Chromium (required in some CI/container environments). |

---

## Supported MCP protocol version

Hydra targets MCP spec version **2024-11-05**.

---

## Troubleshooting

**"Connection refused" on WebSocket transport**
Ensure the port is not blocked by a firewall and that you started the server with
`--transport websocket`.

**Tools do not appear in Claude Desktop**
Check that the `command` path resolves inside Claude Desktop's environment. Use
an absolute path to the Python executable if needed, e.g.
`"/Users/you/.venv/bin/python"`.

**`HYDRA_VAULT_KEY` warning on startup**
If the vault directory already contains ciphertext and the key is absent, Hydra
refuses to start.  Either set `HYDRA_VAULT_KEY` to the original key, or delete
the vault directory to start fresh (existing secrets will be lost).
