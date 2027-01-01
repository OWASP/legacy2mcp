# legacy2mcp database demo -- driven by VHS (https://github.com/charmbracelet/vhs)
#
#   brew install vhs jq
#   pip install -e ".[dev,db-postgres]"
#   createdb insurance && psql insurance -f demo/insurance.sql   # synthetic data
#   export INSURANCE_DB=postgresql://localhost/insurance
#   vhs demo/database.tape                 # run from the repo root
#
# Produces demo/legacy2mcp-database.mp4 and .gif. The connection string stays in
# the INSURANCE_DB environment variable: init is given only the variable's name,
# and neither the terminal nor config.yaml ever shows the value. Step 2 is a real
# MCP call: demo/mcp_call.py starts `legacy2mcp run` and calls the tool over
# stdio, the way an AI agent does. Keep every Type line ASCII-only.

Output demo/legacy2mcp-database.mp4
Output demo/legacy2mcp-database.gif

Set Shell "bash"
Set FontSize 22
Set Width 1280
Set Height 720
Set Padding 36
Set Theme "Catppuccin Mocha"
Set TypingSpeed 32ms

Hide
Type "export PS1='$ ' R=$PWD"
Enter
Type "[ -d .venv ] && export PATH=$PWD/.venv/bin:$PATH"
Enter
Type "cd $(mktemp -d) && alias ask='python $R/demo/mcp_call.py config.yaml'"
Enter
# init's full output goes on to print MCP client snippets; the demo stops at its "Next:" line.
Type "legacy2mcp() { if [ $1 = init ]; then command legacy2mcp $@ --no-chat --no-html-report 2>&1 | sed '/^Next:/q'; else command legacy2mcp $@; fi; } && clear"
Enter
Sleep 1s
Show

Type "# Any database -> a safe MCP server for AI agents"
Enter
Sleep 1s

Type "# 1. One command: the name of the env var that holds the connection string"
Enter
Type "legacy2mcp init INSURANCE_DB"
Enter
Sleep 7s
Hide
Type "clear"
Enter
Show

Type "# 2. An AI agent calls a tool: read-only, columns from the live schema"
Enter
Type "ask legacy_select_claims"
Enter
Sleep 6s

Type "# 3. Every call lands in the audit log"
Enter
Type "tail -1 legacy2mcp-audit.log | jq -c '{event, tool, duration_ms}'"
Enter
Sleep 3s

Type "# uvx legacy2mcp init YOUR_DB_ENV_VAR  -  github.com/OWASP/legacy2mcp"
Sleep 4s
