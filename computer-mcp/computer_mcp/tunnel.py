"""The way in from the internet for the remote mode: Tailscale Funnel or a Cloudflare quick tunnel.

The child runs in this console and ends with it. Standard library only, so the tests run anywhere.
"""
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

CLOUDFLARED_URL = "https://github.com/cloudflare/cloudflared/releases/download/2026.10.4/cloudflared-windows-amd64.exe"
CLOUDFLARED_SHA256 = "411b16d40c8d872243efeb52c550053d00af0a8a97fbb32e730fb8aba429eaa8"
QUICK_URL = re.compile(r"https://[a-z0-9]+(?:-[a-z0-9]+)+\.trycloudflare\.com\b")  # not api.trycloudflare.com


class TunnelError(Exception):
    """The text is shown to the user as is."""


def cloudflared(runtime: Path, log: Callable[[str], None]) -> Path:
    """The pinned cloudflared.exe, downloaded on first use; its hash is checked on every start."""
    exe = runtime / "cloudflared.exe"
    if not exe.exists():
        log("Скачиваю cloudflared (55 МБ) ...")
        tmp = runtime / "cloudflared.tmp"
        try:
            with urllib.request.urlopen(CLOUDFLARED_URL, timeout=60) as src, tmp.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            os.replace(tmp, exe)
        except OSError as e:
            raise TunnelError(f"Не скачался cloudflared: {e}") from e
    with exe.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    if digest != CLOUDFLARED_SHA256:
        exe.unlink()
        raise TunnelError("cloudflared.exe не совпал с проверенной версией, файл удалён. Запусти ещё раз.")
    return exe


def find_tailscale() -> str | None:
    usual = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"
    return str(usual) if usual.is_file() else shutil.which("tailscale")


def tailscale_address(status: str) -> str:
    """https address of this PC from the output of `tailscale status --json`."""
    data = json.loads(status)
    if data.get("BackendState") != "Running":
        raise TunnelError(f"Tailscale не подключён ({data.get('BackendState')}). Открой его значок в трее, войди в аккаунт "
                          "и запусти ещё раз.")
    host = ((data.get("Self") or {}).get("DNSName") or "").rstrip(".").lower()
    if not host:
        raise TunnelError("У этого компьютера нет имени в Tailscale. Включи MagicDNS: "
                          "https://login.tailscale.com/admin/dns")
    return f"https://{host}"


def _tailscale() -> tuple[str, str]:
    exe = find_tailscale()
    if exe is None:
        raise TunnelError("Tailscale не установлен. Поставь его (https://tailscale.com/download/windows), войди в аккаунт и "
                          "запусти ещё раз. Без него: remote.cmd start --tunnel cloudflare")
    err = ""
    try:
        r = subprocess.run([exe, "status", "--json"], capture_output=True, stdin=subprocess.DEVNULL, timeout=20,
                           encoding="utf-8", errors="replace")
        err = r.stderr.strip()
        return exe, tailscale_address(r.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        raise TunnelError(f"Tailscale не отвечает: {err or e}. Запусти приложение Tailscale и попробуй ещё раз.") from e


@contextmanager
def _child(cmd: list[str], find: Callable[[str], str | None], show: Callable[[str], None] | None,
           timeout: float | None) -> Iterator[tuple[str, subprocess.Popen]]:
    """Runs cmd until the block ends. find(line) gives the public address once the child has printed it."""
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                encoding="utf-8", errors="replace")
    except OSError as e:
        raise TunnelError(f"Не запускается {cmd[0]}: {e}") from e
    lines: queue.Queue[str | None] = queue.Queue()
    ready = threading.Event()

    def drain():  # goes on after the address is found: a full pipe would freeze the child
        for line in proc.stdout:
            if not ready.is_set():
                lines.put(line.rstrip())
        lines.put(None)

    threading.Thread(target=drain, daemon=True).start()
    last: deque[str] = deque(maxlen=5)
    deadline = time.monotonic() + timeout if timeout else None
    try:
        url = None
        while url is None:
            if deadline and time.monotonic() > deadline:
                raise TunnelError("\n".join([f"Туннель не открылся за {timeout:.0f} с.", *last]))
            try:
                line = lines.get(timeout=0.5)  # short: on Windows Ctrl+C does not interrupt a longer wait
            except queue.Empty:
                continue
            if line is None:
                raise TunnelError("\n".join([f"Туннель не открылся (код {proc.wait()}).", *last]))
            url = find(line)
            if url is None and line:
                show(line) if show else last.append(line)
        ready.set()
        yield url, proc
    finally:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()


@contextmanager
def open_tunnel(kind: str, port: int, runtime: Path, log: Callable[[str], None]) -> Iterator[tuple[str, subprocess.Popen]]:
    """Publishes 127.0.0.1:port and gives (public_url, process). Closed when the block ends."""
    if kind == "cloudflare":
        exe = cloudflared(runtime, log)
        empty = runtime / "cloudflared.yml"
        empty.write_text("", encoding="utf-8")  # the user's own ~/.cloudflared/config.yml must not apply here
        cmd = [str(exe), "tunnel", "--no-autoupdate", "--config", str(empty), "--url", f"http://127.0.0.1:{port}"]

        def find(line: str) -> str | None:
            m = QUICK_URL.search(line)
            return m and m[0]
        child = _child(cmd, find, None, 60)
    elif kind == "tailscale":
        exe, url = _tailscale()
        # no timeout: when Funnel is off, tailscale prints a link to turn it on and waits for the user
        child = _child([exe, "funnel", str(port)], lambda line: url if url in line.lower() else None, log, None)
    else:
        raise TunnelError(f'[remote] tunnel в config.toml: "tailscale" или "cloudflare", а не "{kind}"')
    with child as opened:
        yield opened
