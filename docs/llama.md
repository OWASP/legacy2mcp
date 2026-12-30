# Using legacy2mcp with Llama models

legacy2mcp is a standard MCP server, so a Llama model can use its tools
through any agent or client that speaks MCP. Meta has no plugin system or
MCP client of its own to install into (checked December 2026: neither the
hosted Meta Model API's docs nor the Meta AI app mention MCP). The routes that
work are below.

## 1. A local Llama in an MCP client

The simplest route: run Llama locally (for example with Ollama) and pick it as
the model in an MCP client that launches stdio servers. The server entry is
the same as for any other client (see [clients.md](clients.md)):

```json
{
  "mcpServers": {
    "legacy2mcp": {
      "command": "uvx",
      "args": ["legacy2mcp", "run", "--config", "/absolute/path/to/config.yaml"]
    }
  }
}
```

Smaller models call tools less reliably. Keep the tool list short (generate
only the flows you need) and run `legacy2mcp inspect --config config.yaml` to
see exactly what the model will be offered.

## 2. OGX (formerly Llama Stack)

[OGX](https://ogx-ai.github.io/docs/building_applications/tools), the
renamed Llama Stack, connects to remote MCP servers by URL. Its docs show
SSE endpoints (`.../sse`), and they run local stdio servers through the
[supergateway](https://github.com/supercorp-ai/supergateway) bridge. Do the
same with legacy2mcp:

```bash
npx -y supergateway --port 8000 \
  --stdio "uvx legacy2mcp run --config /absolute/path/to/config.yaml"
```

Then register it as a connector in the stack config:

```yaml
connectors:
  - connector_id: "mcp::legacy2mcp"
    connector_type: mcp
    url: "http://localhost:8000/sse"
```

and give it to an agent:

```python
tools = [{"type": "mcp", "connector_id": "mcp::legacy2mcp", "server_label": "legacy2mcp"}]
```

The bridge itself has no authentication. Keep it on the same machine as OGX
(or a private network), and don't publish port 8000. The audit log, the
read-only default and the table/column allowlists still apply: every call
goes through `legacy2mcp run`.

If your OGX version accepts Streamable HTTP MCP URLs, you can skip the bridge
and use legacy2mcp's own [HTTP transport](configuration.md#http-transport)
(`server.transport: http`, endpoint `http://127.0.0.1:8000/mcp`, with
`server.token_env` set beyond localhost).

## 3. Meta's hosted API

The hosted Meta Model API (`https://api.meta.ai/v1`) documents function tools
but not MCP servers. To use legacy2mcp from it, run your own agent loop with
an MCP client library: list legacy2mcp's tools, pass them as function tools,
and forward each tool call back to the server.
