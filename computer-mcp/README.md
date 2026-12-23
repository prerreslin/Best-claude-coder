# computer-mcp

A local [MCP](https://modelcontextprotocol.io) server (stdio) for **Windows 11** that lets an AI agent see and operate
desktop applications. The agent reads windows as a **text tree** (UI Automation) instead of screenshots, and acts in
the background without taking your mouse or keyboard. The server only exposes tools; it decides nothing by itself.

- **Cheap on tokens:** `get_state` / `find` / `read_text` return compact text; `batch` runs up to 30 steps in one call;
  screenshots are a fallback.
- **Background by default:** new windows opened by the agent are parked off-screen in a hidden workspace; you can watch them live.
- **Safe by design:** Stop button, `Ctrl+Alt+Pause` hotkey, pause, deny lists, optional confirmation cards, action log.
- **Multi-agent:** several clients and sub-agents at once, each with its own cursor colour and row in the control panel.

## Requirements

Windows 11, Python 3.10+ (developed and tested on 3.12), git. Dependencies: `mcp`, `comtypes`, `psutil`, `PySide6`, `Pillow`
(`requirements.txt`; PySide6 is large, the first install takes a few minutes).

## Install

```powershell
git clone https://github.com/prerreslin/my-claude
cd my-claude\computer-mcp
python install.py
```

`install.py` creates `.venv`, installs the dependencies, registers the server in every client it finds (Claude Code via
`claude mcp add`, Codex via `codex mcp add`, Claude Desktop by merging its `claude_desktop_config.json`) and runs a
self-check that calls `list_windows`. Re-running it is safe. Fully restart the client afterwards (Claude Desktop: tray
icon -> Quit), then ask the agent to "show the window list". A `computer-mcp control` panel appears on first use.

The Codex registration has not been verified by the author. For a coding agent, use [AGENT_INSTALL.md](AGENT_INSTALL.md).

Manual registration, if you prefer (use your own absolute paths):

```powershell
claude mcp add computer-mcp --scope user -- "<DIR>\.venv\Scripts\python.exe" "<DIR>\server.py"
```

Claude Desktop: add `{"command": "<DIR>\\.venv\\Scripts\\python.exe", "args": ["<DIR>\\server.py"]}` under `mcpServers`.

To stop permission prompts for this server in Claude Code, add `"mcp__computer-mcp"` to `permissions.allow`
in `~/.claude/settings.json`.

## Remote mode

Claude on claude.ai, in the apps and in Duet can reach this PC as a custom connector over HTTPS. Nothing starts by itself:
the PC is reachable only while the `remote.cmd start` window is open, and Claude gets in only with a one-time code from it.

```powershell
.\remote.cmd install
.\remote.cmd start      # prints the address for Claude and the code; Ctrl+C or `remote.cmd stop` = off
```

Only `run_command` is open by default, and that alone is full access with your Windows rights.
Setup, limits and troubleshooting: [docs/REMOTE.md](docs/REMOTE.md) (in Russian).

## Tools

| Group | Tools |
|---|---|
| Observe | `list_windows`, `get_state`, `find`, `read_text`, `screenshot` |
| Act | `click`, `double_click`, `right_click`, `click_at`, `drag`, `type`, `key` |
| Windows and apps | `open_app`, `close_window`, `hide_window`, `show_window` |
| Shell | `run_command` (no console window; exit code, stdout, stderr) |
| Efficiency | `batch` (up to 30 steps, stops at the first error) |

Actions try UI Automation patterns first, then window messages (`SendMessage`/`PostMessage`), and only then real input
(`SendInput`, controlled by `allow_real_input`). Full behaviour, parameters and limits: [docs/REFERENCE.md](docs/REFERENCE.md)
(in Russian).

## Architecture

```
Claude Desktop / Claude Code / Codex (any number of sessions and sub-agents)
   | stdio (MCP)
server.py -- runner (COM worker threads, Stop/Pause, confirmations, timeouts, JSONL log)
   |- observe.py    list_windows, get_state, find, read_text      (UI Automation, cached queries)
   |- act.py        click, type, key, open_app, close_window, ...  (UIA patterns -> window messages -> SendInput)
   |- capture.py    screenshot (PrintWindow; also works for hidden windows)
   |- workspace.py  hidden agent workspace (windows parked off-screen)
   |- policy.py     deny lists and confirm_actions from config.toml (re-read on the fly)
   '- control.py --TCP 127.0.0.1:47821-- panel.py (PySide6, separate process)
                                           control panel, tray icon, Ctrl+Alt+Pause
                                           overlay.py: agent cursors and element frames
```

One panel serves all servers; a server starts it if it is not running. The panel window is locked against the agent,
so it cannot press "Continue" for itself.

## Configuration

Everything lives in [`config.toml`](config.toml) and is re-read on every call (save the file, the next call uses it).
All deny lists ship empty (commented examples inside).

| Section | Purpose |
|---|---|
| `deny_apps`, `deny_folders`, `deny_commands`, `deny_actions` | What the agent must not see or touch. Patterns are case-insensitive globs. `deny_sites` is reserved for browser tools and has no effect yet. |
| `confirm_actions` | Actions that need your "Allow / Deny" card in the corner first (denied after 60 s). |
| `[control]` | Panel port, emergency hotkey, autostart, whether Stop also kills processes started via `open_app`. |
| `[input]` | `allow_real_input`: `false`, `"visible"` or `true`, and idle-wait timings. |
| `[workspace]` | Hidden agent windows, taskbar buttons, apps that are never hidden. |
| `[overlay]`, `[output]`, `[actions]`, `[log]` | Cursor overlay, response size limits, timeouts, log file. |
| `[remote]` | Port, tools and tunnel of the remote mode. Read once, at `remote.cmd start`. |

## Safety model

- **Stop** (red button, tray menu or `Ctrl+Alt+Pause`): the current call returns `stopped by user` and so do all later ones
  until you press Continue. **Pause** makes calls wait up to 20 s, then return `paused by user`.
- **Deny lists** apply to `open_app`, `run_command` and window access. **Confirm cards** do not take focus.
- **Log:** `logs/actions.jsonl` records time, agent, tool, parameters (text typed into password fields is masked), window,
  method, result and duration.
- This is not a sandbox. An agent can do anything its permissions and your deny lists allow. See [SECURITY.md](../SECURITY.md).

## Known limits of background mode

| Case | Reason | Workaround |
|---|---|---|
| `ctrl` / `shift` / `win` shortcuts | apps read modifiers from the physical keyboard | use a button or menu via `find`/`click`, or enable `allow_real_input` |
| Minimized Explorer, Settings and other XAML apps | they drop their UI tree when minimized | the server parks such windows off-screen instead of minimizing |
| WinUI drop-down menus in your visible windows | the menu closes when focus returns to you | work in an agent window or use buttons |
| Screenshot of a minimized window | a minimized window has no image | `hide_window`, then `screenshot` |
| Windows started as administrator | UIPI blocks input from a normal process | run the client as administrator too |

## Tests

The tests in `tests/` open real windows (Explorer, Notepad, Paint). Run them only when you are not using the PC:

```powershell
.\.venv\Scripts\python.exe tests\test_hidden_workspace.py
.\.venv\Scripts\python.exe tests\test_batch.py
```

(`test_stop.py`, `test_parallel_agents.py`, `test_explorer.py`, `test_get_state_filters.py`, `test_run_command.py`,
`test_notepad_ru.py` and `test_draw_paint.py` work the same way.)

The remote-mode tests (`test_tunnel.py`, `test_remote_*.py`) open no windows and are the only ones that run in CI:
`pip install pytest`, then `python -m pytest tests/test_tunnel.py`.

## Uninstall

`claude mcp remove computer-mcp --scope user` (and the Codex / Claude Desktop entry), quit the panel from the tray menu
(hidden agent windows return to the screen), then delete the folder. An optional desktop shortcut comes from
`.venv\Scripts\python.exe tools\make_shortcut.py`.

## License

MIT, see [LICENSE](../LICENSE). Russian version of this page: [README.ru.md](README.ru.md).