import os
import sys
import threading
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("COMPUTER_MCP_CONFIG", ROOT / "config.toml"))


@dataclass(frozen=True)
class Config:
    deny_apps: tuple[str, ...] = ()
    deny_folders: tuple[str, ...] = ()
    deny_commands: tuple[str, ...] = ()
    deny_sites: tuple[str, ...] = ()
    deny_actions: tuple[str, ...] = ()
    confirm_actions: tuple[str, ...] = ()
    port: int = 47821
    hotkey: str = "ctrl+alt+pause"
    autostart_panel: bool = True
    kill_agent_processes_on_stop: bool = False
    pause_wait_seconds: float = 20.0
    real_input: str = "visible"
    real_input_wait_seconds: float = 30.0
    user_idle_seconds: float = 3.0
    wait_for_idle_seconds: float = 10.0
    park_empty_minimized: bool = True
    hide_agent_windows: bool = True
    taskbar_buttons: bool = True
    close_agent_windows_on_exit: bool = False
    never_hide: tuple[str, ...] = ("Notepad.exe", "WindowsTerminal.exe")
    overlay_enabled: bool = True
    overlay_move_ms: int = 280
    overlay_highlight_seconds: float = 1.6
    max_chars: int = 8000
    max_nodes: int = 4000
    max_lines: int = 0
    list_items: int = 15
    action_timeout_seconds: float = 15.0
    log_path: str = "logs/actions.jsonl"
    log_max_mb: float = 20.0
    remote_port: int = 47830
    remote_tools: tuple[str, ...] = ("run_command",)
    remote_tunnel: str = "tailscale"

    @property
    def allow_real_input(self) -> bool:
        return self.real_input != "off"

    @property
    def log_file(self) -> Path:
        p = Path(os.path.expandvars(self.log_path))
        return p if p.is_absolute() else ROOT / p


_SECTIONS = {
    "control": {"port": "port", "hotkey": "hotkey", "autostart_panel": "autostart_panel",
                "kill_agent_processes_on_stop": "kill_agent_processes_on_stop",
                "pause_wait_seconds": "pause_wait_seconds"},
    "input": {"allow_real_input": "real_input", "user_idle_seconds": "user_idle_seconds",
              "wait_for_idle_seconds": "wait_for_idle_seconds",
              "real_input_wait_seconds": "real_input_wait_seconds"},
    "workspace": {"hide_agent_windows": "hide_agent_windows", "close_agent_windows_on_exit": "close_agent_windows_on_exit",
                  "park_empty_minimized": "park_empty_minimized", "taskbar_buttons": "taskbar_buttons",
                  "never_hide": "never_hide"},
    "overlay": {"enabled": "overlay_enabled", "move_ms": "overlay_move_ms",
                "highlight_seconds": "overlay_highlight_seconds"},
    "output": {"max_chars": "max_chars", "max_nodes": "max_nodes", "max_lines": "max_lines", "list_items": "list_items"},
    "actions": {"timeout_seconds": "action_timeout_seconds"},
    "log": {"path": "log_path", "max_mb": "log_max_mb"},
    "remote": {"port": "remote_port", "tools": "remote_tools", "tunnel": "remote_tunnel"},
}
_LISTS = ("deny_apps", "deny_folders", "deny_commands", "deny_sites", "deny_actions", "confirm_actions")


def _real_input_mode(val) -> str:
    if val is True:
        return "always"
    if val is False:
        return "off"
    if val == "visible":
        return "visible"
    raise ValueError('[input] allow_real_input must be false, true or "visible"')


def parse(data: dict) -> Config:
    kw = {}
    for key in _LISTS:
        val = data.get(key, [])
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise ValueError(f"{key} must be a list of strings")
        kw[key] = tuple(x.strip() for x in val if x.strip())
    types = {f.name: f.type for f in fields(Config)}
    for section, mapping in _SECTIONS.items():
        sec = data.get(section, {})
        for toml_key, attr in mapping.items():
            if toml_key in sec:
                want = types[attr]
                val = sec[toml_key]
                if attr == "real_input":
                    kw[attr] = _real_input_mode(val)
                    continue
                if want is float and isinstance(val, int) and not isinstance(val, bool):
                    val = float(val)
                if want in (int, float, bool, str) and not isinstance(val, want):
                    raise ValueError(f"[{section}] {toml_key} must be {want.__name__}")
                if want == tuple[str, ...]:
                    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                        raise ValueError(f"[{section}] {toml_key} must be a list of strings")
                    val = tuple(val)
                kw[attr] = val
    return Config(**kw)


class ConfigStore:
    """Re-reads config.toml whenever its mtime changes. A broken file keeps the last good config."""

    def __init__(self, path: Path = CONFIG_PATH):
        self.path = path
        self._lock = threading.Lock()
        self._stamp = None
        self._cfg = Config()
        self.last_error = ""

    def get(self) -> Config:
        try:
            st = self.path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            stamp = None
        with self._lock:
            if stamp != self._stamp:
                loaded, self._stamp = self._stamp, stamp
                if stamp is None and loaded:  # deleted while running: the deny lists stay in force
                    self.last_error = f"{self.path} is missing, using previous config"
                elif stamp is None:
                    self._cfg = Config()
                else:
                    try:
                        # utf-8-sig: Notepad and PowerShell may save the file with a BOM
                        self._cfg = parse(tomllib.loads(self.path.read_text(encoding="utf-8-sig")))
                        self.last_error = ""
                    except (tomllib.TOMLDecodeError, ValueError, TypeError, OSError) as e:
                        self.last_error = f"config.toml ignored, using previous config: {e}"
                        print(self.last_error, file=sys.stderr)
            return self._cfg


store = ConfigStore()
