"""Runs tool bodies on COM worker threads with stop/pause gating, confirmations, timeouts and JSONL logging.

Several agents (parallel subagents or several Claude sessions) can call at once: reads run in parallel,
actions are serialized per window by a cross-process lock (see act.window_lock).
"""
import asyncio
import itertools
import os
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

import comtypes
from comtypes import COMError

from . import logjsonl, policy
from .act import Ctx
from .config import store
from .control import Control
from .errors import Blocked, Paused, Stopped, ToolError, UserActive

STOPPED = "stopped by user. Do not retry or work around it; tell the user and wait until they press Resume."
NO_PANEL = "stopped: the control panel with the Stop button is not running on the PC. Tell the user and wait."
PAUSED = "paused by user. Wait and retry later, or ask the user to press Resume."
USER_ACTIVE = ("error: user is active (mouse/keyboard used recently), real-input fallback was not used. "
               "Retry in a few seconds or use another element.")
WORKERS = 6
COMMANDS = 32  # run_command calls at once: their threads only wait for a process, so they need no COM and are cheap
DEFAULT_AGENT = f"claude-{os.getpid() % 10000}"


def _com_init():
    comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)


def _new_executor() -> ThreadPoolExecutor:
    return ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="uia", initializer=_com_init)


def text_of(result) -> str:
    return result if isinstance(result, str) else result[0]


class Runner:
    def __init__(self, control: Control):
        self.control = control
        self.agent_prefix = ""  # remote mode: marks its calls in the panel and the log
        self.max_command_seconds: float | None = None  # remote mode: the client gives up on longer calls
        self.ex = _new_executor()
        self.commands = ThreadPoolExecutor(max_workers=COMMANDS, thread_name_prefix="cmd")
        self.ids = itertools.count(1)

    def _body(self, fn: Callable[[Ctx], object], ctx: Ctx):
        try:
            ctx.check()
            return fn(ctx)
        except Blocked as e:
            ctx.meta["blocked"] = True
            return f"blocked by user config: {e}. Do not try to work around it; tell the user."
        except Stopped:
            return STOPPED
        except Paused:
            return PAUSED
        except UserActive:
            return USER_ACTIVE
        except ToolError as e:
            return f"error: {e}"
        except COMError as e:
            detail = e.args[1] if len(e.args) > 1 else e
            return f"error: UI Automation call failed ({detail}). The element may be gone; call get_state."
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            return f"error: {type(e).__name__}: {e}"

    async def call(self, tool: str, params: dict, fn: Callable[[Ctx], object], summary: str = "",
                   agent: str | None = None):
        cfg = store.get()
        t0 = time.monotonic()
        call_id = next(self.ids)
        name = (agent or "").strip()[:24]
        if self.agent_prefix:
            name = f"{self.agent_prefix}/{name}" if name else self.agent_prefix
        name = name or DEFAULT_AGENT
        ctx = Ctx(cfg=cfg, check=lambda: None, track_pid=self.control.track_pid, owned=self.control.owns, agent=name,
                  send=self.control.send)
        result = await self._gate_and_run(tool, params, fn, ctx, call_id, summary or tool)
        text = text_of(result)
        ok = not text.startswith(("error", "blocked", "stopped", "paused", "denied"))
        self.control.send({"type": "activity", "phase": "end", "id": call_id, "agent": name, "tool": tool,
                           "ok": ok, "method": ctx.meta.get("method", ""), "result": text.split("\n", 1)[0][:160]})
        logjsonl.write({
            "agent": name,
            "tool": tool,
            "params": logjsonl.mask_params(params, bool(ctx.meta.get("secret"))),
            "window": ctx.meta.get("window", ""),
            "method": ctx.meta.get("method", ""),
            "ok": ok,
            "ms": int((time.monotonic() - t0) * 1000),
            "result": text if len(text) <= 600 else text[:600] + "...",
        })
        if store.last_error and isinstance(result, str):
            result += f"\n(note: {store.last_error})"
        return result

    async def _confirm(self, ctx: Ctx, tool: str, summary: str, rule: str) -> str | None:
        c = self.control
        cid = c.request_confirm(ctx.agent, tool, summary)
        if cid is None:
            return f"denied: {rule} requires the user's confirmation, but the control panel is not running."
        deadline = time.monotonic() + 60
        try:
            while time.monotonic() < deadline:
                answer = c.confirm_answer(cid)
                if answer is True:
                    return None
                if answer is False:
                    return "denied by user. Do not retry this action; ask the user what to do instead."
                if c.state == "stopped":
                    return STOPPED
                await asyncio.sleep(0.1)
            return "denied: no confirmation from the user within 60 s. Ask the user before retrying."
        finally:
            c.drop_confirm(cid)

    async def _gate_and_run(self, tool, params, fn, ctx: Ctx, call_id: int, summary: str):
        cfg = ctx.cfg
        rule = policy.action_rule(cfg, tool, params)
        if rule:
            return f"blocked by user config: {rule}. Do not try to work around it; tell the user."
        c = self.control
        if c.no_panel:
            return NO_PANEL
        limit = self.max_command_seconds
        if tool == "run_command" and limit and float(params.get("timeout_seconds") or 60) > limit:
            return (f"error: timeout_seconds must be at most {limit:.0f} over the remote connection. Start longer work in the "
                    "background with its output in a log file, then read the log.")
        if c.state == "stopped":
            return STOPPED
        if c.state == "paused":
            deadline = time.monotonic() + cfg.pause_wait_seconds
            while c.state == "paused" and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            if c.state == "paused":
                return PAUSED
            if c.state == "stopped":
                return STOPPED
        confirm = policy.confirm_rule(cfg, tool, params)
        if confirm:
            denied = await self._confirm(ctx, tool, summary, confirm)
            if denied:
                return denied
        epoch = c.epoch
        ctx.check = lambda: c.check(epoch)
        c.send({"type": "activity", "phase": "start", "id": call_id, "agent": ctx.agent, "tool": tool,
                "summary": summary})
        ex = self.commands if tool == "run_command" else self.ex
        started = 0.0

        def body():
            nonlocal started
            started = time.monotonic()
            return self._body(fn, ctx)

        queued = time.monotonic()
        job = ex.submit(body)
        fut = asyncio.wrap_future(job)
        extra = 30 if tool == "open_app" else 0
        if tool == "run_command":
            extra = float(params.get("timeout_seconds") or 60) + 15
        elif tool == "open_app" and params.get("wait"):
            extra = float(params.get("wait_seconds") or 8) + 30
        allowed = cfg.action_timeout_seconds + extra
        while True:
            done, _ = await asyncio.wait({fut}, timeout=0.05)
            if done:
                return fut.result()
            if c.no_panel:
                return NO_PANEL
            if c.state == "stopped" or c.epoch != epoch:
                return STOPPED
            if time.monotonic() - (started or queued) > allowed and c.state != "paused":
                if not started:
                    if job.cancel():
                        return f"error: {tool} did not start in {allowed:.0f}s, too many calls at once. Retry later."
                    continue
                if self.ex is ex:
                    ex.shutdown(wait=False)
                    self.ex = _new_executor()
                return (f"error: {tool} timed out after {time.monotonic() - started:.0f}s; the app may be busy "
                        "or showing a modal dialog. Call list_windows / get_state to check.")
