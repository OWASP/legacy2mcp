# legacy2mcp spreadsheet demo -- driven by VHS (https://github.com/charmbracelet/vhs)
#
#   brew install vhs jq
#   pip install -e ".[dev,spreadsheet]"
#   python demo/make_sales_workbook.py     # writes demo/sales-2026.xlsx
#   vhs demo/spreadsheet.tape              # run from the repo root
#
# Produces demo/legacy2mcp-spreadsheet.mp4 and .gif. Step 3 is a real MCP call:
# demo/mcp_call.py starts `legacy2mcp run` and calls the tool over stdio, the
# way an AI agent does. Keep every Type line ASCII-only.

Output demo/legacy2mcp-spreadsheet.mp4
Output demo/legacy2mcp-spreadsheet.gif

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
Type "cd $(mktemp -d) && cp $R/demo/sales-2026.xlsx . && alias ask='python $R/demo/mcp_call.py config.yaml'"
Enter
# init's full output also prints MCP client snippets; the demo shows its first three lines.
Type "legacy2mcp() { if [ $1 = init ]; then command legacy2mcp $@ --no-chat --no-html-report 2>&1 | head -3; else command legacy2mcp $@; fi; } && clear"
Enter
Sleep 1s
Show

Type "# Any spreadsheet -> a safe MCP server for AI agents"
Enter
Sleep 1s
Type "ls"
Enter
Sleep 1500ms

Type "# 1. One command. legacy2mcp works out what the file is."
Enter
Type "legacy2mcp init sales-2026.xlsx"
Enter
Sleep 4s

Type "# 2. One read-only tool per sheet"
Enter
Type "legacy2mcp inspect --config config.yaml | jq -r '.[].name'"
Enter
Sleep 4s
Hide
Type "clear"
Enter
Show

Type "# 3. An AI agent asks: which paid orders are over 1000?"
Enter
Type "ask sales_2026_orders_rows Status eq paid Amount gt 1000"
Enter
Sleep 6s

Type "# 4. Every call lands in the audit log"
Enter
Type "tail -1 legacy2mcp-audit.log | jq -c '{event, tool, duration_ms}'"
Enter
Sleep 3s

Type "# pip install 'legacy2mcp[spreadsheet]'  -  github.com/OWASP/legacy2mcp"
Sleep 4s
