"""Remote mode: Claude (claude.ai, the apps, Duet) reaches this PC as a custom connector over HTTPS.
Usage: remote.cmd install | start [--tunnel tailscale|cloudflare] | stop | uninstall   (docs/REMOTE.md)
"""
import argparse
import asyncio
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from computer_mcp.tunnel import TunnelError, find_tailscale, open_tunnel
from install import ROOT, VENV_PY

RUNTIME = ROOT / ".runtime"
PID_FILE = RUNTIME / "remote.pid"  # deleting it is how a running server is told to close
TUNNELS = ("tailscale", "cloudflared")
MAX_COMMAND_SECONDS = {"tailscale": 220, "cloudflare": 90}  # Claude gives up at 240 s, Cloudflare at 100 s


def registered_config(claude_json: Path = Path.home() / ".claude.json") -> Path | None:
    """config.toml of the computer-mcp that Claude Code on this PC already uses: that is where the real deny list is."""
    try:
        entry = json.loads(claude_json.read_text(encoding="utf-8-sig"))["mcpServers"]["computer-mcp"]
        own = (entry.get("env") or {}).get("COMPUTER_MCP_CONFIG")
        path = Path(own) if own else Path(next(a for a in entry["args"] if a.endswith("server.py"))).parent / "config.toml"
        return path if path.is_file() else None
    except (OSError, ValueError, LookupError, TypeError, AttributeError, StopIteration):
        return None


def running():
    """The psutil.Process of a working `remote.py start`, or None. A stale pid may belong to another program."""
    import psutil
    try:
        proc = psutil.Process(int(PID_FILE.read_text()))
        cmd = proc.cmdline()
    except (OSError, ValueError, psutil.Error):
        return None
    ours = "start" in cmd and any(a.endswith("remote.py") for a in cmd)
    return proc if ours and proc.pid != os.getpid() else None


def prune(mcp, allowed: tuple[str, ...]) -> list[str]:
    """Removes every tool that is not in `allowed` (["*"] = all) and gives the names that stay."""
    names = [t.name for t in mcp._tool_manager.list_tools()]
    if "*" in allowed:
        return names
    unknown = sorted(set(allowed) - set(names))
    if unknown:
        raise ValueError(f"[remote] tools: нет инструментов {', '.join(unknown)}. Есть: {', '.join(names)}")
    for name in set(names) - set(allowed):
        mcp.remove_tool(name)
    return [n for n in names if n in allowed]


def bind(port: int) -> socket.socket:
    """Takes the port before the tunnel opens, so nothing else can be behind the public address."""
    sock = socket.socket()
    try:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", port))
    except (OSError, OverflowError):
        sock.close()
        raise
    return sock


def close_with_window():
    """Windows ends the process when a console-close handler returns, so this one waits for a clean shutdown."""
    import ctypes
    from ctypes import wintypes

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
    def handler(event):
        if event < 2:  # Ctrl+C and Ctrl+Break arrive as signals
            return False
        PID_FILE.unlink(missing_ok=True)
        time.sleep(5)
        return True

    ctypes.windll.kernel32.SetConsoleCtrlHandler(handler, True)
    return handler  # must stay referenced


def show_code(auth) -> None:
    print(f"\nКод: {auth.open_pairing()}  (10 минут). Введи его на странице, которую откроет Claude.")


def read_console(on_line) -> None:
    try:
        # os.read, not sys.stdin: a thread blocked in sys.stdin crashes Python at exit
        while chunk := os.read(0, 1024):
            for line in chunk.decode(errors="replace").splitlines():
                on_line(line.strip().lower())
    except (OSError, RuntimeError):  # RuntimeError: the event loop is closed already
        pass


async def serve(app, sock: socket.socket, auth, tunnel: subprocess.Popen, control) -> int:
    import uvicorn
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=sock.getsockname()[1], access_log=False,
                                        log_level="warning", server_header=False, timeout_graceful_shutdown=2))
    loop = asyncio.get_running_loop()

    def on_line(line: str) -> None:
        if line == "unlink":
            auth.unlink()
            print("Claude отключён. Enter = новый код.")
        elif line:
            print("Enter = новый код, unlink = отключить Claude, Ctrl+C = выключить.")
        else:
            show_code(auth)

    async def watch() -> int:
        code = 0
        try:
            while not srv.should_exit:
                if tunnel.poll() is not None:
                    print(f"Туннель закрылся (код {tunnel.returncode}). Запусти start ещё раз.")
                    code, srv.should_exit = 1, True
                elif not PID_FILE.exists():
                    srv.should_exit = True
                else:
                    await asyncio.sleep(0.5)
        finally:
            control.epoch += 1  # kills the commands that still run
        return code

    if sys.stdin and sys.stdin.isatty():  # RemoteAuth is not thread-safe: the event loop handles the lines
        threading.Thread(target=read_console, args=(lambda s: loop.call_soon_threadsafe(on_line, s),), daemon=True).start()
    watcher = asyncio.create_task(watch())
    try:
        await srv.serve(sockets=[sock])
    finally:
        srv.should_exit = True
    return await watcher


def start(kind: str | None) -> int:
    if running():
        print("Удалённый режим уже запущен. Выключить: remote.cmd stop")
        return 1
    real = None if "COMPUTER_MCP_CONFIG" in os.environ else registered_config()
    if real:
        os.environ["COMPUTER_MCP_CONFIG"] = str(real)
    from computer_mcp.config import CONFIG_PATH, store
    cfg = store.get()
    if store.last_error or not CONFIG_PATH.is_file():  # an ignored file would mean an empty deny list
        print(f"Не запускаю: файл настроек не читается, запреты бы не работали.\n{CONFIG_PATH}\n{store.last_error}")
        return 1
    kind = kind or cfg.remote_tunnel
    try:
        sock = bind(cfg.remote_port)
    except (OSError, OverflowError) as e:
        print(f"Порт {cfg.remote_port} занят. Закрой программу на нём, подожди минуту или поменяй [remote] port.\n{e}")
        return 1
    RUNTIME.mkdir(exist_ok=True)
    PID_FILE.write_text(str(os.getpid()))
    server = None
    try:
        import server
        logging.getLogger().setLevel(logging.WARNING)  # the SDK logs every session at INFO
        tools = prune(server.mcp, cfg.remote_tools)
        server.control.require_panel = True
        server.runner.agent_prefix = "duet"
        server.runner.max_command_seconds = MAX_COMMAND_SECONDS.get(kind)
        print("Жду панель с кнопкой «Стоп» ...")
        deadline = time.monotonic() + 30
        while not server.control.synced:
            if time.monotonic() > deadline:
                print("Панель computer-mcp не ответила за 30 с. Без кнопки «Стоп» удалённый доступ не включается.")
                return 1
            time.sleep(0.2)
        print(f"Открываю туннель ({kind}) ...")
        with open_tunnel(kind, cfg.remote_port, RUNTIME, print) as (url, tunnel):
            from computer_mcp.remote_auth import RemoteAuth, build_app
            auth = RemoteAuth(url, RUNTIME / "remote.json")
            app = build_app(server.mcp, auth, json_response=kind == "cloudflare")  # quick tunnels do not carry SSE
            rules = sum(map(len, (cfg.deny_apps, cfg.deny_folders, cfg.deny_commands, cfg.deny_actions)))
            print(f"\nАдрес для Claude:  {auth.mcp_url}")
            if kind == "cloudflare":
                print("Адрес временный: после перезапуска подключи Claude заново.")
            print(f"Инструменты: {', '.join(tools) or 'нет'}\nНастройки:   {CONFIG_PATH}\nЗапретов:    {rules}")
            if auth.linked:
                print("Claude уже подключён.")
            else:
                show_code(auth)
            print("\nEnter = новый код, unlink = отключить Claude, Ctrl+C или закрыть окно = выключить.")
            return asyncio.run(serve(app, sock, auth, tunnel, server.control))
    except (TunnelError, ValueError) as e:
        print(e)
        return 1
    finally:
        if server and cfg.close_agent_windows_on_exit:
            server.control.close_agent_windows()
        PID_FILE.unlink(missing_ok=True)
        sock.close()
        print("Доступ выключен.")


def stop() -> int:
    import psutil
    proc = running()
    PID_FILE.unlink(missing_ok=True)  # the server sees this and closes itself
    if proc is None:
        print("Удалённый режим не запущен.")
        return 0
    try:
        proc.wait(10)
    except psutil.TimeoutExpired:
        # by name: the control panel is a child too, and it also serves the local mode
        tunnels = [c for c in proc.children() if c.name().lower().startswith(TUNNELS)]
        for p in (proc, *tunnels):
            p.kill()
        psutil.wait_procs([proc, *tunnels], timeout=5)
    print("Удалённый режим выключен.")
    return 0


def install() -> int:
    if os.name != "nt" or sys.version_info < (3, 11):
        sys.exit("Нужны Windows 11 и Python 3.11 или новее (лучше 3.12, python.org).")
    if not VENV_PY.exists():
        print("Создаю .venv ...")
        subprocess.run([sys.executable, "-m", "venv", str(ROOT / ".venv")], check=True)
    print("Ставлю зависимости (первый раз несколько минут) ...")
    subprocess.run([str(VENV_PY), "-m", "pip", "install", "-q", "-r", str(ROOT / "requirements.txt")], check=True)
    if find_tailscale() is None:
        print("Нужен Tailscale (постоянный адрес): поставь https://tailscale.com/download/windows и войди в аккаунт.\n"
              "Или временный адрес без аккаунта: remote.cmd start --tunnel cloudflare")
    print(f"Готово, само ничего не запускается. Включить доступ: {ROOT / 'remote.cmd'} start")
    return 0


def uninstall() -> int:
    stop()
    for f in (*RUNTIME.glob("remote.*"), *RUNTIME.glob("cloudflared.*")):
        f.unlink()
    print("Удалены связь с Claude и cloudflared. Остались: локальный режим, config.toml, .venv и Tailscale.\n"
          "В Claude удали коннектор сам: Settings > Plugins > твой коннектор > удалить.")
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    ap = argparse.ArgumentParser(prog="remote.cmd", description="Доступ к этому компьютеру из Claude через интернет.")
    ap.add_argument("command", choices=("install", "start", "stop", "uninstall"))
    ap.add_argument("--tunnel", choices=tuple(MAX_COMMAND_SECONDS), help="для start; по умолчанию из config.toml")
    args = ap.parse_args()
    if args.command != "start":
        return {"install": install, "stop": stop, "uninstall": uninstall}[args.command]()
    # Ctrl+Break and kill end like Ctrl+C, so that the tunnel is closed too
    signal.signal(getattr(signal, "SIGBREAK", signal.SIGTERM), signal.default_int_handler)
    handler = close_with_window() if os.name == "nt" else None  # noqa: F841
    try:
        return start(args.tunnel)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ModuleNotFoundError as e:
        sys.exit(f"Не хватает модуля {e.name}. Сначала запусти: remote.cmd install")
