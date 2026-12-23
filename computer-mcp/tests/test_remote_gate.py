"""Stop button and panel gate of the remote mode: the real control, runner and run_command against a fake panel.
On Linux the Windows-only modules are stubs; on Windows everything but the panel is real.
python -m pytest tests/test_remote_gate.py
"""
import asyncio
import contextlib
import importlib
import itertools
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import psutil
import pytest

ROOT = str(Path(__file__).resolve().parent.parent)
WINDOWS_ONLY = ("win32", "uia", "windows", "capture", "inputsim", "workspace")
FRESH = ("computer_mcp",) if sys.platform == "win32" else ("computer_mcp", "comtypes")
NO_PANEL = "stopped: the control panel"
STOPPED = "stopped by user"


@pytest.fixture(scope="module")
def pkg(tmp_path_factory):
    """computer_mcp imported afresh with a temp config, and sys.modules put back afterwards."""
    tmp = tmp_path_factory.mktemp("gate")
    before = {n: m for n, m in sys.modules.items() if n.split(".")[0] in FRESH}
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(ROOT)
        mp.setenv("COMPUTER_MCP_CONFIG", str(tmp / "config.toml"))
        for name in before:
            del sys.modules[name]
        if sys.platform == "win32":
            sys.coinit_flags = 0
        else:
            com = ModuleType("comtypes")
            com.COMError = type("COMError", (Exception,), {})
            com.COINIT_MULTITHREADED, com.CoInitializeEx = 0, lambda flags: None
            sys.modules["comtypes"] = com
            for name in WINDOWS_ONLY:
                sys.modules[f"computer_mcp.{name}"] = MagicMock(name=name)
            mp.setattr(subprocess, "CREATE_NO_WINDOW", 0, raising=False)
        mods = {n: importlib.import_module(f"computer_mcp.{n}") for n in ("control", "runner", "command")}
        mods["control"].spawn_panel = lambda: None  # never a real panel, even if a config goes missing
        yield SimpleNamespace(tmp=tmp, log=tmp / "actions.jsonl", files=itertools.count(), **mods)
        for name in [n for n in sys.modules if n.split(".")[0] in FRESH]:
            del sys.modules[name]
        sys.modules.update(before)


class Panel:
    """The part of computer_mcp.panel.Hub that servers see: JSON lines on 127.0.0.1, state first."""

    def __init__(self, port: int, state: str = "running", epoch: int = 0, silent: bool = False):
        self.state, self.epoch, self.silent = state, epoch, silent
        self.got: list[dict] = []
        self.socks: list[socket.socket] = []
        self.server = socket.create_server(("127.0.0.1", port))
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        with contextlib.suppress(OSError):
            while True:
                sock = self.server.accept()[0]
                self.socks.append(sock)
                if not self.silent:
                    self._send(sock)
                threading.Thread(target=self._read, args=(sock,), daemon=True).start()

    def _read(self, sock):
        with contextlib.suppress(OSError):
            for line in sock.makefile("r", encoding="utf-8"):
                self.got.append(json.loads(line))

    def _send(self, sock):
        with contextlib.suppress(OSError):
            sock.sendall((json.dumps({"type": "state", "state": self.state, "epoch": self.epoch}) + "\n").encode())

    def set(self, state: str):
        self.epoch += state == "stopped"
        self.state = state
        for sock in self.socks:
            self._send(sock)

    def close(self):
        for sock in [self.server, *self.socks]:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()


def until(what, seconds: float = 6.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if what():
            return True
        time.sleep(0.02)
    return False


class Gate:
    """One server process as remote.py sets it up. Leftover control threads of earlier tests just join the new panel."""

    def __init__(self, pkg):
        self.pkg = pkg
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.configure()
        self.panels: list[Panel] = []
        self.control = pkg.control.Control()
        self.runner = pkg.runner.Runner(self.control)

    def configure(self, top: str = "", pause: float = 20):
        # a new file each time: the control threads read all the time and must not see a half-written one
        path = self.pkg.tmp / f"config{next(self.pkg.files)}.toml"
        path.write_text(
            f"{top}\n[control]\nport = {self.port}\nautostart_panel = false\npause_wait_seconds = {pause}\n"
            f"[overlay]\nenabled = false\n[log]\npath = {json.dumps(str(self.pkg.log))}\n", encoding="utf-8")
        self.pkg.control.store.path = path

    def panel(self, *args, **kw) -> Panel:
        self.panels.append(Panel(self.port, *args, **kw))
        return self.panels[-1]

    def synced_panel(self, *args, **kw) -> Panel:
        p = self.panel(*args, **kw)
        assert until(lambda: self.control.synced)
        return p

    async def acall(self, fn=lambda ctx: "ok: ran", tool="list_windows", params=None, agent=None) -> str:
        return await self.runner.call(tool, params or {}, fn, agent=agent)

    def call(self, *args, **kw) -> str:
        return asyncio.run(self.acall(*args, **kw))

    def sleeper(self, seconds: int = 60, tool="run_command"):
        """The real run_command with a child that outlives the test unless something kills it."""
        argv = [sys.executable, "-c", f"import time; time.sleep({seconds})"]
        return self.acall(lambda ctx: self.pkg.command.run(ctx, None, argv, "cmd", None, 60, None), tool)

    def interrupted(self, event) -> tuple[str, float, bool]:
        """Starts a long command, fires `event`: (answer, seconds until it, was the child killed)."""
        async def go():
            task = asyncio.create_task(self.sleeper())
            child = await asyncio.to_thread(self._child)
            t0 = time.monotonic()
            event()
            text = await asyncio.wait_for(task, 10)
            return text, time.monotonic() - t0, child
        text, seconds, child = asyncio.run(go())
        return text, seconds, until(lambda: not self.running(child), 3)

    def _child(self) -> int:
        assert until(lambda: self.control._agent_pids)
        return next(iter(self.control._agent_pids))

    @staticmethod
    def running(pid: int) -> bool:
        try:
            return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False

    def last_log(self) -> dict:
        return json.loads(self.pkg.log.read_text(encoding="utf-8").splitlines()[-1])

    def close(self):
        for p in self.panels:
            p.close()
        for pid in self.control._agent_pids:
            self.pkg.command.kill_tree(pid)


@pytest.fixture
def local(pkg):
    g = Gate(pkg)
    yield g
    g.close()


@pytest.fixture
def remote(local):
    local.control.require_panel = True
    local.runner.agent_prefix = "duet"
    return local


def fail_if_run(ctx):
    raise AssertionError("the tool body ran")


# --- remote mode

def test_no_panel_no_calls(remote):
    for _ in range(3):
        assert remote.call(fail_if_run).startswith(NO_PANEL)
    assert remote.last_log()["ok"] is False


def test_a_panel_without_state_is_not_enough(remote):
    """Something else may listen on that port."""
    remote.panel(silent=True)
    assert until(lambda: remote.control.connected)
    assert remote.call(fail_if_run).startswith(NO_PANEL)


def test_calls_run_once_the_panel_is_there(remote):
    assert remote.call(fail_if_run).startswith(NO_PANEL)
    panel = remote.synced_panel()
    assert remote.call() == "ok: ran"
    assert until(lambda: [m["phase"] for m in panel.got if m["type"] == "activity"][-2:] == ["start", "end"])


def test_stop_ends_a_running_command(remote):
    panel = remote.synced_panel()
    text, seconds, killed = remote.interrupted(lambda: panel.set("stopped"))
    assert text.startswith(STOPPED) and seconds < 1 and killed
    for _ in range(2):
        t0 = time.monotonic()
        assert remote.call(fail_if_run).startswith(STOPPED) and time.monotonic() - t0 < 1
    panel.set("running")
    assert until(lambda: remote.control.state == "running")
    assert remote.call() == "ok: ran"


def test_twenty_commands_at_once_and_one_stop(remote):
    """Twenty agents: nobody waits for a free worker, and Stop ends all of them together."""
    panel = remote.synced_panel()

    async def go():
        tasks = [asyncio.create_task(remote.sleeper()) for _ in range(20)]
        assert await asyncio.to_thread(until, lambda: len(remote.control._agent_pids) == 20, 20)
        assert await remote.acall() == "ok: ran"  # the other tools are not held up
        t0 = time.monotonic()
        panel.set("stopped")
        texts = await asyncio.wait_for(asyncio.gather(*tasks), 10)
        return texts, time.monotonic() - t0
    texts, seconds = asyncio.run(go())
    assert all(t.startswith(STOPPED) for t in texts) and seconds < 2
    assert until(lambda: not any(remote.running(p) for p in remote.control._agent_pids), 10)


def test_time_in_the_queue_does_not_count(remote, pkg):
    remote.configure("[actions]\ntimeout_seconds = 1")
    remote.synced_panel()

    async def go():
        def slow(ctx):
            time.sleep(0.7)
            return "ok: slow"
        return await asyncio.gather(*(remote.acall(slow) for _ in range(pkg.runner.WORKERS + 1)))
    assert set(asyncio.run(go())) == {"ok: slow"}


def test_a_call_that_never_got_a_worker_is_dropped(remote, pkg):
    remote.configure("[actions]\ntimeout_seconds = 1")
    remote.synced_panel()
    free = threading.Event()

    async def go():
        hung = [asyncio.create_task(remote.acall(lambda ctx: free.wait(20) and "ok")) for _ in range(pkg.runner.WORKERS)]
        await asyncio.sleep(0.2)
        late = await remote.acall(fail_if_run)
        return late, await asyncio.gather(*hung)
    old = remote.runner.ex
    late, hung = asyncio.run(go())
    assert "did not start" in late and all("timed out" in t for t in hung)
    free.set()
    old.shutdown(wait=True)
    assert remote.call() == "ok: ran"


def test_stop_then_quick_resume_still_ends_the_command(remote):
    panel = remote.synced_panel()
    text, seconds, killed = remote.interrupted(lambda: (panel.set("stopped"), panel.set("running")))
    assert text.startswith(STOPPED) and seconds < 1 and killed


def test_panel_death_ends_a_running_command(remote):
    panel = remote.synced_panel()
    text, seconds, killed = remote.interrupted(panel.close)
    assert text.startswith(NO_PANEL) and seconds < 1 and killed
    assert remote.call(fail_if_run).startswith(NO_PANEL)
    remote.synced_panel()
    assert remote.call() == "ok: ran"


def test_panel_death_while_paused_ends_a_running_command(remote):
    """A paused command keeps running, so nobody could stop it any more."""
    panel = remote.synced_panel()

    def pause_and_die():
        panel.set("paused")
        assert until(lambda: remote.control.state == "paused")
        time.sleep(0.3)  # the worker is waiting inside check()
        panel.close()
    text, _, killed = remote.interrupted(pause_and_die)
    assert text.startswith(NO_PANEL) and killed


def test_a_call_ended_by_panel_death_never_goes_on(remote):
    """The panel is back before the tool body looks again: the call was already answered, its next steps must not run."""
    panel = remote.synced_panel()
    entered, steps = threading.Event(), []

    def slow(ctx):
        entered.set()
        time.sleep(2.5)  # one long UI Automation call
        ctx.check()
        steps.append("went on")
        return "ok"

    async def go():
        task = asyncio.create_task(remote.acall(slow))
        await asyncio.to_thread(entered.wait, 5)
        panel.close()
        return await task
    assert asyncio.run(go()).startswith(NO_PANEL)
    remote.synced_panel()
    remote.runner.ex.shutdown(wait=True)
    assert steps == []


def test_stop_pressed_before_the_server_connects(remote):
    remote.panel(state="stopped", epoch=7)
    while not remote.control.synced:
        assert remote.call(fail_if_run).startswith("stopped")
    assert remote.call(fail_if_run).startswith(STOPPED)


def test_stop_pressed_while_disconnected(remote):
    panel = remote.synced_panel(epoch=3)
    panel.close()
    assert until(lambda: not remote.control.synced)
    remote.synced_panel(state="stopped", epoch=4)
    assert remote.call(fail_if_run).startswith(STOPPED)


def test_pause_then_stop(remote):
    remote.configure(pause=0.3)
    panel = remote.synced_panel(state="paused")
    assert remote.call(fail_if_run).startswith("paused")
    remote.configure(pause=20)

    async def go():
        task = asyncio.create_task(remote.acall(fail_if_run))
        await asyncio.sleep(0.3)
        panel.set("stopped")
        return await asyncio.wait_for(task, 2)
    assert asyncio.run(go()).startswith(STOPPED)


def test_user_config_still_counts(remote):
    remote.configure('deny_actions = ["click"]\ndeny_commands = ["*forbidden*"]')
    remote.synced_panel()
    assert remote.call(fail_if_run, "click").startswith("blocked by user config")
    argv = [sys.executable, "-c", "print('forbidden')"]
    out = remote.call(lambda ctx: remote.pkg.command.run(ctx, None, argv, "cmd", None, 60, None), "run_command")
    assert out.startswith("blocked by user config: deny_commands")


def test_command_time_limit(remote):
    remote.runner.max_command_seconds = 90
    remote.synced_panel()
    out = remote.call(fail_if_run, "run_command", {"timeout_seconds": 600})
    assert out.startswith("error: timeout_seconds must be at most 90")
    assert remote.call(fail_if_run, "run_command", {"timeout_seconds": 90.5}).startswith("error: timeout_seconds")
    for params in ({"timeout_seconds": 90}, {}):
        assert remote.call(tool="run_command", params=params) == "ok: ran"
    remote.runner.max_command_seconds = 30  # below the default of 60, which then counts as too long
    assert remote.call(fail_if_run, "run_command").startswith("error: timeout_seconds")


@pytest.mark.parametrize("agent, shown", [(None, "duet"), ("  ", "duet"), ("scout", "duet/scout"), ("a" * 40, "duet/" + "a" * 24)])
def test_agent_prefix(remote, agent, shown):
    panel = remote.synced_panel()
    remote.call(agent=agent)
    assert remote.last_log()["agent"] == shown
    assert until(lambda: [m["agent"] for m in panel.got if m["type"] == "activity"] == [shown, shown])


# --- local mode stays as it was

def test_local_mode_needs_no_panel(local):
    assert local.call() == "ok: ran"
    assert local.last_log()["agent"] == f"claude-{os.getpid() % 10000}"
    local.call(agent="scout")
    assert local.last_log()["agent"] == "scout"
    assert local.call(tool="run_command", params={"timeout_seconds": 600}) == "ok: ran"


def test_local_mode_survives_panel_death(local):
    panel = local.synced_panel()
    entered = threading.Event()

    def body(ctx):
        entered.set()
        for _ in range(8):
            time.sleep(0.1)
            ctx.check()
        return "ok: finished"

    async def go():
        task = asyncio.create_task(local.acall(body))
        await asyncio.to_thread(entered.wait, 5)
        panel.close()
        return await task
    assert asyncio.run(go()) == "ok: finished"


def test_local_mode_stop(local):
    panel = local.synced_panel()
    text, seconds, killed = local.interrupted(lambda: panel.set("stopped"))
    assert text.startswith(STOPPED) and seconds < 1 and killed
    assert local.call(fail_if_run).startswith(STOPPED)
