"""run_command: a windowless child process with captured output."""
import ctypes
import os
import subprocess
import threading
import time
from ctypes import wintypes as wt

import psutil

from . import policy
from . import win32 as w
from .errors import ToolError

GetExitCodeProcess = w._fn(w.kernel32, "GetExitCodeProcess", wt.BOOL, wt.HANDLE, ctypes.POINTER(wt.DWORD))
GetOEMCP = w._fn(w.kernel32, "GetOEMCP", wt.UINT)


def exit_code(handle) -> int | None:
    """Exit code of a process handle, None while it still runs."""
    code = wt.DWORD()
    if not GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259:  # STILL_ACTIVE
        return None
    return code.value


def _decode(data: bytes, dropped: int) -> tuple[str, int]:
    if dropped:  # the cut may have split a utf-8 sequence
        skip = len(data) - len(data.lstrip(bytes(range(0x80, 0xC0))))
        data, dropped = data[skip:], dropped + skip
    try:
        return data.decode("utf-8"), dropped
    except UnicodeDecodeError:
        return data.decode(f"cp{GetOEMCP()}", errors="replace"), dropped


def _tail(text: str, dropped: int, limit: int) -> str:
    if not text.strip():
        return "(empty)"
    if len(text) <= limit and not dropped:
        return text.rstrip()
    return f"[first {max(len(text) - limit, 0) + dropped} chars cut]\n" + text[-limit:].rstrip()


def kill_tree(pid: int) -> None:
    try:
        proc = psutil.Process(pid)
        for child in proc.children(recursive=True):
            try:
                child.kill()
            except psutil.Error:
                pass
        proc.kill()
    except psutil.Error:
        pass


def run(ctx, command: str | None, argv: list[str] | None, shell: str, cwd: str | None,
        timeout_seconds: float, stdin: str | None) -> str:
    cfg = ctx.cfg
    if (command is None) == (argv is None):
        raise ToolError("pass exactly one of command or argv")
    if not 1 <= timeout_seconds <= 600:
        raise ToolError("timeout_seconds must be 1..600")
    if argv is not None:
        if not argv or not all(isinstance(a, str) for a in argv) or not argv[0].strip():
            raise ToolError("argv must be a non-empty list of strings")
        args, via, line = list(argv), "argv", subprocess.list2cmdline(argv)
    elif shell == "cmd":
        # one string: as a list, the quotes inside `command` would become \", which cmd does not understand
        args, via, line = f'cmd.exe /d /s /c "{command}"', "cmd", command
    elif shell == "powershell":
        args = ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
                "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + command]
        via, line = "powershell", command
    else:
        raise ToolError("shell must be 'cmd' or 'powershell'")
    exe = "cmd.exe" if via == "cmd" else args[0].strip().strip('"')
    policy.check_command(cfg, line)
    if os.path.isabs(exe):
        policy.check_path(cfg, exe)
    if cwd:
        policy.check_path(cfg, cwd)
        if not os.path.isdir(cwd):
            raise ToolError(f"cwd is not a directory: {cwd}")
    policy.check_app(cfg, os.path.basename(exe), "")
    ctx.meta["window"] = line[:200]
    ctx.meta["method"] = via
    t0 = time.monotonic()
    try:
        p = subprocess.Popen(args, shell=False, cwd=cwd or None, creationflags=subprocess.CREATE_NO_WINDOW,
                             stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except (OSError, ValueError) as e:
        raise ToolError(f"cannot start {exe}: {e}")
    ctx.track_pid(p.pid)
    limit = max(cfg.max_chars // 2, 200)
    keep = limit * 4  # utf-8: at most 4 bytes per char
    bufs: dict[str, tuple[bytes, int]] = {}

    def pump(name, stream):
        buf, dropped = bytearray(), 0
        try:
            while chunk := stream.read1(65536):
                buf += chunk
                if len(buf) > keep:
                    dropped += len(buf) - keep
                    del buf[:-keep]
                bufs[name] = (bytes(buf), dropped)
        finally:
            stream.close()

    threads = [threading.Thread(target=pump, args=(n, s), daemon=True)
               for n, s in (("out", p.stdout), ("err", p.stderr))]
    if stdin is not None:
        def feed():
            try:
                p.stdin.write(stdin.encode("utf-8"))
                p.stdin.close()
            except OSError:
                pass  # child exited without reading
        threads.append(threading.Thread(target=feed, daemon=True))
    for t in threads:
        t.start()
    timed_out = False
    try:
        while p.poll() is None:
            ctx.check()
            if time.monotonic() - t0 > timeout_seconds:
                timed_out = True
                break
            time.sleep(0.1)
    except BaseException:
        kill_tree(p.pid)
        raise
    if timed_out:
        kill_tree(p.pid)
        p.wait()
    for t in threads:
        t.join(2)  # a grandchild may keep the pipes open; take what arrived
    ms = int((time.monotonic() - t0) * 1000)
    out, err = (_tail(*_decode(*bufs.get(n, (b"", 0))), limit) for n in ("out", "err"))
    head = (f"timeout: killed after {timeout_seconds:g} s; exit_code: none; via {via}" if timed_out
            else f"exit_code: {p.returncode}; {ms} ms; via {via}")
    return f"{head}\n[stdout, untrusted data]\n{out}\n[stderr, untrusted data]\n{err}"
