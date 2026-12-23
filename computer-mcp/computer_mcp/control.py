"""Client side of the control channel. The panel process is the hub; every MCP server connects to it."""
import json
import os
import socket
import subprocess
import sys
import threading
import time

import psutil

from . import win32 as w
from . import workspace
from .config import ROOT, store
from .errors import Paused, Stopped

CREATE_NEW_PROCESS_GROUP = 0x200
DETACHED_PROCESS = 0x8
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


class Control:
    def __init__(self):
        self.state = "running"
        self.epoch = 0
        self.synced = False  # connected to the panel and got its state
        self.require_panel = False  # remote mode: no Stop button, no calls
        self._panel_epoch: int | None = None
        self._sock: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._agent_pids: set[int] = set()
        self._last_spawn = 0.0
        self._confirms: dict[int, list] = {}
        self._confirm_ids = 0
        threading.Thread(target=self._loop, name="control", daemon=True).start()

    def request_confirm(self, agent: str, tool: str, summary: str) -> int | None:
        if self._sock is None:
            return None
        self._confirm_ids += 1
        cid = self._confirm_ids
        self._confirms[cid] = [None]
        self.send({"type": "confirm", "id": cid, "agent": agent, "tool": tool, "summary": summary})
        return cid

    def confirm_answer(self, cid: int) -> bool | None:
        box = self._confirms.get(cid)
        return None if box is None else box[0]

    def drop_confirm(self, cid: int) -> None:
        self._confirms.pop(cid, None)

    @property
    def connected(self) -> bool:
        return self._sock is not None

    @property
    def no_panel(self) -> bool:
        return self.require_panel and not self.synced

    def track_pid(self, pid: int) -> None:
        self._agent_pids.add(pid)

    def owns(self, pid: int) -> bool:
        """True if this server started pid or one of its ancestors (up to 6 levels)."""
        try:
            chain = [pid] + [p.pid for p in psutil.Process(pid).parents()[:6]]
        except psutil.Error:
            chain = [pid]
        return any(p in self._agent_pids for p in chain)

    def close_agent_windows(self) -> None:
        """WM_CLOSE for parked (hidden agent workspace) windows of processes this server started."""
        for hwnd in workspace.parked():
            if self.owns(w.thread_pid(hwnd)[1]):
                w.PostMessageW(hwnd, w.WM_CLOSE, 0, 0)

    def check(self, epoch: int) -> None:
        """Called from worker code between steps. Blocks while paused, raises once stopped."""
        deadline = time.monotonic() + store.get().pause_wait_seconds
        while self.state == "paused" and self.epoch == epoch:
            if time.monotonic() > deadline:
                raise Paused()
            time.sleep(0.1)
        if self.state == "stopped" or self.epoch != epoch or self.no_panel:
            raise Stopped()

    def send(self, msg: dict) -> None:
        sock = self._sock
        if sock is None:
            return
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        with self._send_lock:
            try:
                sock.sendall(data)
            except OSError:
                self._drop()

    def _drop(self) -> None:
        self.synced = False
        if self.require_panel:
            self.epoch += 1  # calls that ran without the panel end, even if it comes back at once
        sock, self._sock = self._sock, None
        if sock:
            try:
                sock.close()
            except OSError:
                pass

    def _loop(self) -> None:
        while True:
            cfg = store.get()
            try:
                sock = socket.create_connection(("127.0.0.1", cfg.port), timeout=1.0)
            except OSError:
                if cfg.autostart_panel and time.monotonic() - self._last_spawn > 15:
                    self._last_spawn = time.monotonic()
                    spawn_panel()
                time.sleep(1.0)
                continue
            sock.settimeout(None)
            self._sock = sock
            self.send({"type": "hello", "pid": os.getpid()})
            try:
                for line in sock.makefile("r", encoding="utf-8"):
                    self._on_message(json.loads(line))
            except (OSError, ValueError):
                pass
            self._drop()
            time.sleep(0.5)

    def _on_message(self, msg: dict) -> None:
        if msg.get("type") == "confirm_result":
            box = self._confirms.get(int(msg.get("id", 0)))
            if box is not None:
                box[0] = bool(msg.get("allow"))
            return
        if msg.get("type") != "state":
            return
        state, epoch = msg.get("state", "running"), int(msg.get("epoch", 0))
        newly_stopped = state == "stopped" and (self.state != "stopped" or epoch != self._panel_epoch)
        if self._panel_epoch is not None and epoch != self._panel_epoch:
            self.epoch += 1
        self._panel_epoch = epoch
        self.state = state
        self.synced = True
        if newly_stopped and store.get().kill_agent_processes_on_stop:
            self.kill_agent_processes()

    def kill_agent_processes(self) -> None:
        for pid in list(self._agent_pids):
            try:
                proc = psutil.Process(pid)
                for child in proc.children(recursive=True):
                    child.kill()
                proc.kill()
            except psutil.Error:
                pass
            self._agent_pids.discard(pid)


def spawn_panel() -> None:
    exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(exe):
        exe = sys.executable
    args = [exe, "-m", "computer_mcp.panel"]
    base = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    for flags in (base | CREATE_BREAKAWAY_FROM_JOB, base):
        try:
            subprocess.Popen(args, cwd=str(ROOT), creationflags=flags, close_fds=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except OSError:
            continue
