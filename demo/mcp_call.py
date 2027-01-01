"""Call one tool on a legacy2mcp server over MCP, the way an AI agent does.

    python demo/mcp_call.py config.yaml <tool> [column op value ...]

Starts `legacy2mcp run --config config.yaml` as a stdio MCP server, calls the
tool with `column op value` triples as spreadsheet filters, and prints the
rows as a table. Used by demo/spreadsheet.tape and demo/database.tape.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def _value(text: str):
    try:
        return int(text)
    except ValueError:
        try:
            return float(text)
        except ValueError:
            return text


async def main(config: str, tool: str, triples: list[str]) -> None:
    filters = [
        {"column": triples[i].replace("_", " "), "op": triples[i + 1], "value": _value(triples[i + 2])}
        for i in range(0, len(triples) - 2, 3)
    ]
    # The server needs the caller's environment: a database DSN lives in an env var.
    server = StdioServerParameters(command="legacy2mcp", args=["run", "--config", config], env=dict(os.environ))
    with open(os.devnull, "w") as quiet:  # keep the server's own log lines out of the output
        async with stdio_client(server, errlog=quiet) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool, {"filters": filters} if filters else {})
    text = result.content[0].text
    if getattr(result, "is_error", None) or getattr(result, "isError", None) or not text.startswith(("{", "[")):
        print(text)
        return
    data = json.loads(text)
    if isinstance(data, list):  # a database tool returns the rows themselves
        data = {"columns": list(data[0]) if data else [], "rows": data, "total_matching": len(data)}
    columns, rows = data["columns"], data["rows"]
    widths = [max(len(str(c)), *(len(str(r[c])) for r in rows)) if rows else len(str(c)) for c in columns]
    print("  ".join(str(c).ljust(w) for c, w in zip(columns, widths)))
    for r in rows:
        print("  ".join(str(r[c]).ljust(w) for c, w in zip(columns, widths)))
    print(f"\n{data['total_matching']} matching row(s), via MCP, read-only, audit-logged")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2], sys.argv[3:]))
