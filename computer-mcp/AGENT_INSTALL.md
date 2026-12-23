# Install computer-mcp (instructions for an AI agent)

You are a coding agent (Claude Code, Codex, ...) on the user's **Windows 11** PC. Install computer-mcp, an MCP
server that lets you control Windows apps. Do every step yourself; ask the user only where marked.

1. Check prerequisites: `git --version` and `python --version` (3.10+). If Python is missing, install Python 3.12
   (`winget install -e --id Python.Python.3.12`) and reopen the shell. If not Windows, stop and tell the user.
2. Pick an install dir the user will not delete (default `%USERPROFILE%\my-claude`) and clone:
   `git clone https://github.com/prerreslin/my-claude "%USERPROFILE%\my-claude"`
3. Run `python install.py` inside its `computer-mcp` subfolder (takes a few minutes: PySide6 is large). It creates `.venv`, installs
   dependencies, registers the server in Claude Code / Codex / Claude Desktop if found, and runs a self-check.
   The last line must say `self-check: OK`. If it says FAILED, read the error and fix it (usually a missing
   Python or a blocked pip), then rerun; the script is safe to rerun.
4. If a client was not auto-registered, register it by hand with the venv Python:
   - Claude Code: `claude mcp add computer-mcp --scope user -- <DIR>\.venv\Scripts\python.exe <DIR>\server.py`
   - Codex: `codex mcp add computer-mcp -- <DIR>\.venv\Scripts\python.exe <DIR>\server.py`
   - Claude Desktop: add the same `command` and `args` under `mcpServers` in `claude_desktop_config.json`.
5. **Ask the user** which apps and folders must stay off-limits (password manager, banking, `.ssh`, ...) and add
   them to `deny_apps` / `deny_folders` in `config.toml` (patterns are in the file's comments).
6. Tell the user to fully restart the client (Claude Desktop: tray icon, Quit), then test with `list_windows`.
   A `computer-mcp control` panel with a Stop button appears on first use.

## Remote mode (only if the user asks for it)

Lets Claude on claude.ai, in the apps and in Duet reach this PC over the internet. Docs: `docs/REMOTE.md`.

1. If a computer-mcp folder exists, run `git status --porcelain` in it. Clean git clone: `git pull --ff-only`. Local changes
   or not a git folder: leave it as it is and clone into a new folder (`%USERPROFILE%\my-claude-remote`). Never overwrite local
   changes or the user's `config.toml`; `start` finds the `config.toml` of the copy registered in Claude Code by itself.
2. In the `computer-mcp` subfolder run `remote.cmd install`. It registers nothing and starts nothing.
3. Stop here. Leave to the user: `remote.cmd start`, installing and signing in to Tailscale, adding the connector in Claude,
   and the code from the window. Never ask for that code, read it or type it. Tell the user it is full access to the PC.

Do not edit `server.py` or `computer_mcp/` to "make it work" without telling the user. Full docs: `docs/REFERENCE.md`.
