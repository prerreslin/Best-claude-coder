"""Remote mode without Windows and without the internet: python -m pytest tests/test_tunnel.py"""
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import remote  # noqa: E402
from computer_mcp import tunnel  # noqa: E402
from computer_mcp.config import Config, parse  # noqa: E402
from computer_mcp.tunnel import TunnelError  # noqa: E402


@pytest.fixture
def pid_file(tmp_path, monkeypatch):
    monkeypatch.setattr(remote, "PID_FILE", tmp_path / "remote.pid")
    return tmp_path / "remote.pid"


@pytest.mark.parametrize("line, url", [
    ("2026-12-23T10:00:00Z INF |  https://blue-cat-runs-fast.trycloudflare.com      |", "https://blue-cat-runs-fast.trycloudflare.com"),
    ('failed to request quick Tunnel: Post "https://api.trycloudflare.com/tunnel": dial tcp', None),
    ("INF Requesting new quick Tunnel on trycloudflare.com...", None),
])
def test_quick_tunnel_address(line, url):
    m = tunnel.QUICK_URL.search(line)
    assert (m and m[0]) == url


def test_tailscale_address():
    status = {"BackendState": "Running", "Self": {"DNSName": "Laptop.tail1234.ts.net."}}
    assert tunnel.tailscale_address(json.dumps(status)) == "https://laptop.tail1234.ts.net"
    for bad in ({"BackendState": "NeedsLogin"}, {"BackendState": "Running", "Self": None}):
        with pytest.raises(TunnelError):
            tunnel.tailscale_address(json.dumps(bad))


def test_no_tailscale_is_a_clear_message(tmp_path, monkeypatch):
    monkeypatch.setattr(tunnel, "find_tailscale", lambda: None)
    with pytest.raises(TunnelError, match="не установлен"), tunnel.open_tunnel("tailscale", 1, tmp_path, print):
        pass


def test_cloudflared_hash(tmp_path, monkeypatch):
    src, log = tmp_path / "download", []
    src.write_bytes(b"good")
    monkeypatch.setattr(tunnel, "CLOUDFLARED_URL", src.as_uri())
    monkeypatch.setattr(tunnel, "CLOUDFLARED_SHA256", hashlib.sha256(b"good").hexdigest())
    exe = tunnel.cloudflared(tmp_path, log.append)
    assert tunnel.cloudflared(tmp_path, log.append) == exe and len(log) == 1  # one download
    exe.write_bytes(b"changed")
    with pytest.raises(TunnelError):
        tunnel.cloudflared(tmp_path, log.append)
    assert not exe.exists()


CHILD = "import time\nprint('hello', flush=True)\nprint('addr https://x-y', flush=True)\n"


def child(code, **kw):
    args = {"find": lambda s: "https://x-y" if "https://x-y" in s else None, "show": None, "timeout": 20, **kw}
    return tunnel._child([sys.executable, "-c", code], **args)


def test_child_is_closed_with_the_block():
    shown = []
    noisy = CHILD + "for _ in range(20000): print('x' * 100)\nprint('end', flush=True)\ntime.sleep(60)"  # must not block on a full pipe
    with pytest.raises(RuntimeError), child(noisy, show=shown.append) as (url, proc):
        assert url == "https://x-y" and shown == ["hello"] and proc.poll() is None
        raise RuntimeError
    assert proc.poll() is not None


def test_child_without_an_address():
    with pytest.raises(TunnelError, match=r"(?s)код 3.*no network"), child("print('no network'); raise SystemExit(3)"):
        pass
    t0 = time.monotonic()
    with pytest.raises(TunnelError, match="не открылся за"), child("import time; time.sleep(60)", timeout=1):
        pass
    assert time.monotonic() - t0 < 10


def test_config_section():
    shipped = parse(tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8")))
    for cfg in (Config(), parse({}), shipped):
        assert (cfg.remote_port, cfg.remote_tools, cfg.remote_tunnel) == (47830, ("run_command",), "tailscale")
    with pytest.raises(ValueError):
        parse({"remote": {"tools": "run_command"}})


def test_registered_config(tmp_path):
    real, claude = tmp_path / "old" / "config.toml", tmp_path / ".claude.json"

    def register(**entry):
        claude.write_text(json.dumps({"mcpServers": {"computer-mcp": entry}}), encoding="utf-8")
        return remote.registered_config(claude)

    assert remote.registered_config(claude) is None  # no such file
    args = [str(real.with_name("server.py"))]
    assert register(command="python", args=args) is None  # no config.toml there
    real.parent.mkdir()
    real.write_text("")
    assert register(command="python", args=args) == real
    assert register(command="python", args=[], env={"COMPUTER_MCP_CONFIG": str(real)}) == real
    assert register(command="python") is None
    claude.write_text("{broken")
    assert remote.registered_config(claude) is None


def test_prune():
    from mcp.server.mcpserver import MCPServer
    mcp = MCPServer("t")
    for name in ("run_command", "click", "batch"):
        mcp.add_tool(lambda: "", name=name)
    with pytest.raises(ValueError, match="clik"):
        remote.prune(mcp, ("run_command", "clik"))
    assert len(remote.prune(mcp, ("*",))) == 3
    assert remote.prune(mcp, ("run_command",)) == ["run_command"]
    assert [t.name for t in mcp._tool_manager.list_tools()] == ["run_command"]


def test_running_checks_the_program(pid_file, tmp_path):
    assert remote.running() is None  # no file
    pid_file.write_text(str(os.getpid()))
    assert remote.running() is None
    script = tmp_path / "remote.py"
    script.write_text("import time; time.sleep(60)")
    for args, ours in (([str(script), "start"], True), (["-c", "import time; time.sleep(60)"], False)):
        p = subprocess.Popen([sys.executable, *args])
        try:
            pid_file.write_text(str(p.pid))
            time.sleep(0.5)
            assert bool(remote.running()) is ours
        finally:
            p.kill()
            p.wait()
        assert remote.running() is None  # stale pid


def test_port_is_held_before_the_tunnel_opens():
    with remote.bind(0) as sock:
        port = sock.getsockname()[1]
        with pytest.raises(OSError):
            remote.bind(port)
        with pytest.raises(ConnectionRefusedError):  # held, but nobody answers yet
            socket.create_connection(("127.0.0.1", port), timeout=5)
