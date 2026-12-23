# Security policy

## What this repository can do to your machine

`computer-mcp` lets an AI agent see and operate Windows applications on your computer. Treat it like giving someone
remote control of your PC: install it only if you accept that an agent (and any prompt-injected content it reads) can
click, type, open programs and run commands, within the limits you configure.

Before first use, edit `computer-mcp/config.toml` and add password managers, banking apps, `.ssh` and anything else
the agent must never see to `deny_apps`, `deny_folders` and `deny_commands`. The Stop button and `Ctrl+Alt+Pause`
halt the agent immediately.

The remote mode (`computer-mcp/remote.cmd start`) makes the PC reachable from the internet while its window is open. Access
needs a token, and a token needs a one-time code shown only in that window. Whoever controls your Claude account can then
use it: `run_command`, the only tool open by default, reads, changes and deletes anything your Windows user can. The deny
lists are text patterns and can be bypassed; only a separate Windows account is a real limit. With the `cloudflare` tunnel,
Cloudflare can read the traffic. Details: [docs/REMOTE.md](computer-mcp/docs/REMOTE.md).

`claude-config/settings.example.json` allows Bash, PowerShell, Edit and Write without prompts. Enable that only on purpose.

## Reporting a vulnerability

Please do not open a public issue for a security problem. Use GitHub's private reporting:
**Security tab -> Report a vulnerability** on this repository. Include what you did, what you expected and what happened.
There is no bug bounty and no response-time guarantee; this is a personal project.

## Supported versions

Only the latest commit on `main`.