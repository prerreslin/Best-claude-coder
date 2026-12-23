"""Autotest: the remote mode end to end on Windows. Presses a hotkey for real.
python tests/remote_e2e_windows.py                 nothing leaves this PC: a stand-in process plays the tunnel
python tests/remote_e2e_windows.py --real-tunnel   through a Cloudflare quick tunnel (their terms apply), open for a minute
It uses its own config, panel port, hotkey and log; the files it shares with the real remote mode are put back.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx2
import psutil

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import remote  # noqa: E402

VENV = ROOT / ".venv" / "Scripts" / "python.exe"
PYTHON = str(VENV if VENV.exists() else sys.executable)
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
LIMIT = 225  # seconds for the whole run
AGENTS = 20
SHARED = [ROOT / ".runtime" / name for name in ("state.json", "remote.json")]

REAL = "--real-tunnel" in sys.argv
FAKE = """import importlib.util, subprocess, sys
from contextlib import contextmanager
sys.path.insert(0, {root!r})
spec = importlib.util.spec_from_file_location("remote_mode", {root!r} + "/remote.py")
remote = importlib.util.module_from_spec(spec)
spec.loader.exec_module(remote)

@contextmanager
def open_tunnel(kind, port, runtime, log):
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)", "tunnel-stand-in"])
    try:
        yield "https://e2e-stand-in.trycloudflare.com", p
    finally:
        p.kill()

remote.open_tunnel = open_tunnel
sys.exit(remote.main())
"""
results: list[bool] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append(bool(ok))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"\n       {detail}" if detail and not ok else ""), flush=True)
    return bool(ok)


def need(name: str, ok: bool, detail: str = "") -> None:
    """The later steps make no sense without this one."""
    if not check(name, ok, detail):
        raise RuntimeError(f"cannot go on: {name}")


def until(what, seconds: float, step: float = 0.2):
    end = time.monotonic() + seconds
    while not (value := what()) and time.monotonic() < end:
        time.sleep(step)
    return value


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Run:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cmcp_remote_"))
        self.saved = {p: p.read_bytes() if p.exists() else None for p in SHARED}
        self.port, self.panel_port = free_port(), free_port()
        self.config, self.log = self.tmp / "config.toml", self.tmp / "actions.jsonl"
        self.write_config(autostart=True)
        self.env = dict(os.environ, COMPUTER_MCP_CONFIG=str(self.config))
        self.server: subprocess.Popen | None = None
        self.children: list[psutil.Process] = []
        self.out: list[str] = []
        self.http = httpx2.Client(timeout=60, follow_redirects=False)
        self.token = ""
        self.cleaned = threading.Lock()

    def write_config(self, autostart: bool):
        self.config.write_text(f"""deny_commands = ["*forbidden-word*"]
[control]
port = {self.panel_port}
hotkey = "ctrl+alt+shift+f9"
autostart_panel = {str(autostart).lower()}
[log]
path = {json.dumps(str(self.log))}
[remote]
port = {self.port}
tools = ["run_command"]
tunnel = "tailscale"
""", encoding="utf-8")

    def start(self):
        script = ROOT / "remote.py"
        if not REAL:
            script = self.tmp / "remote.py"  # the name matters: `stop` looks for it
            script.write_text(FAKE.format(root=str(ROOT)), encoding="utf-8")
        self.server = subprocess.Popen([PYTHON, str(script), "start", "--tunnel", "cloudflare"],
                                       cwd=ROOT, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
        threading.Thread(target=lambda: self.out.extend(self.server.stdout), daemon=True).start()

    def printed(self, pattern: str, seconds: float) -> str:
        until(lambda: re.search(pattern, "".join(self.out)) or self.server.poll() is not None, seconds)
        m = re.search(pattern, "".join(self.out))
        return m[0] if m else ""

    def request(self, method: str, url: str, **kw):
        if not REAL:  # what the tunnel does: same path and Host, plain HTTP on the loopback port
            site = urlsplit(url)
            url = url.replace(f"{site.scheme}://{site.netloc}", f"http://127.0.0.1:{self.port}", 1)
            kw["headers"] = {**kw.get("headers", {}), "Host": site.netloc}
        for wait in (1, 3, 0):
            try:
                return self.http.request(method, url, **kw)
            except httpx2.ConnectError:  # nothing was sent; a new name may still be unknown to some resolvers
                if not wait:
                    raise
                time.sleep(wait)

    def rpc(self, method: str, params: dict | None = None, token: str | None = None):
        headers = {"Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        return self.request("POST", self.url, headers=headers,
                            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})

    def call(self, tool: str, **args) -> str:
        r = self.rpc("tools/call", {"name": tool, "arguments": args}, self.token)
        if r.status_code != 200:
            return f"HTTP {r.status_code}: {r.text[:200]}"
        body = r.json()
        return body["result"]["content"][0]["text"] if "result" in body else json.dumps(body["error"])

    def command(self, command: str, **args) -> str:
        return self.call("run_command", command=command, **args)

    def panels(self) -> list[psutil.Process]:
        """The panel of this run only: it listens on our own port."""
        pids = {c.pid for c in psutil.net_connections("tcp")
                if c.laddr and c.laddr.port == self.panel_port and c.status == psutil.CONN_LISTEN and c.pid}
        return [psutil.Process(p) for p in pids if psutil.pid_exists(p)]

    def descendants(self, name: str) -> list[psutil.Process]:
        found = []
        for p in psutil.Process(self.server.pid).children(recursive=True):
            try:
                if p.name().lower().startswith(name):
                    found.append(p)
            except psutil.Error:  # ended meanwhile
                pass
        return found

    def cleanup(self):
        if not self.cleaned.acquire(blocking=False):
            return
        self.http.close()
        if self.server and self.server.poll() is None:
            procs = [psutil.Process(self.server.pid)]
            procs += procs[0].children(recursive=True)
            for p in procs:
                kill(p)
            remote.PID_FILE.unlink(missing_ok=True)
        for p in self.children:
            kill(p)
        for p in self.panels():
            kill(p)
            psutil.wait_procs([p], timeout=5)
        for path, data in self.saved.items():
            if data is not None:
                path.write_bytes(data)
            else:
                path.unlink(missing_ok=True)
        shutil.rmtree(self.tmp, ignore_errors=True)


def kill(p: psutil.Process):
    try:
        p.kill()
    except psutil.Error:
        pass


def sign_in(run: Run, code: str):
    r = run.rpc("initialize")
    m = re.search(r'resource_metadata="([^"]+)"', r.headers.get("www-authenticate", ""))
    need("/mcp without a token gives 401 and points to the metadata", r.status_code == 401 and m, f"{r.status_code} {r.text[:200]}")
    check("/mcp with a wrong token gives 401", run.rpc("initialize", token="wrong").status_code == 401)
    resource = run.request("GET", m[1]).json()
    server = run.request("GET", resource["authorization_servers"][0].rstrip("/") + "/.well-known/oauth-authorization-server").json()
    need("metadata names this address", resource["resource"] == run.url and server["authorization_endpoint"].startswith(run.base + "/"),
         f"{resource} {server}")
    client = {"client_name": "e2e", "token_endpoint_auth_method": "none", "response_types": ["code"],
              "grant_types": ["authorization_code", "refresh_token"]}
    r = run.request("POST", server["registration_endpoint"], json={**client, "redirect_uris": ["https://evil.example/cb"]})
    check("a foreign callback cannot register", r.status_code == 400, f"{r.status_code} {r.text[:200]}")
    r = run.request("POST", server["registration_endpoint"], json={**client, "redirect_uris": [CALLBACK]})
    need("client registered", r.status_code == 201, f"{r.status_code} {r.text[:200]}")
    cid = r.json()["client_id"]
    verifier = base64.urlsafe_b64encode(os.urandom(40)).decode().rstrip("=")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    r = run.request("GET", server["authorization_endpoint"], params={
        "client_id": cid, "redirect_uri": CALLBACK, "response_type": "code", "code_challenge": challenge,
        "code_challenge_method": "S256", "state": "e2e", "resource": run.url})
    page = r.headers.get("location", "")
    need("authorize leads to the pairing page", r.status_code == 302 and page.startswith(run.base + "/pair?req="), f"{r.status_code} {page}")
    r = run.request("GET", page)
    check("pairing page opens", r.status_code == 200 and "<form" in r.text and code not in r.text, f"{r.status_code}")
    form = {"req": parse_qs(urlsplit(page).query)["req"][0]}
    r = run.request("POST", run.base + "/pair", data={**form, "code": "AAAAA-AAAAA"})
    check("a wrong pairing code gives 403", r.status_code == 403, f"{r.status_code}")
    r = run.request("POST", run.base + "/pair", data={**form, "code": code})
    back = r.headers.get("location", "")  # Claude's address: only read, never opened
    query = parse_qs(urlsplit(back).query)
    need("the right code sends the browser back to Claude", r.status_code in (302, 303) and back.startswith(CALLBACK + "?")
         and query.get("state") == ["e2e"] and "code" in query, f"{r.status_code} {back[:80]}")
    r = run.request("POST", server["token_endpoint"], data={
        "grant_type": "authorization_code", "code": query["code"][0], "redirect_uri": CALLBACK, "client_id": cid,
        "code_verifier": verifier})
    need("the code buys a token", r.status_code == 200, f"{r.status_code} {r.text[:200]}")
    run.token = r.json()["access_token"]


def use_tools(run: Run):
    r = run.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                               "clientInfo": {"name": "e2e", "version": "1"}}, run.token)
    need("initialize", r.status_code == 200 and r.json()["result"]["serverInfo"]["name"] == "computer-mcp", r.text[:200])
    r = run.rpc("tools/list", token=run.token)
    names = [t["name"] for t in r.json()["result"]["tools"]]
    check("only run_command is offered", names == ["run_command"], str(names))
    out = run.call("list_windows")
    check("a closed tool cannot be called", "hwnd" not in out.lower() and "unknown tool" in out.lower(), out[:200])
    out = run.command("echo hello-from-the-pc")
    check("run_command echo works", out.startswith("exit_code: 0") and "hello-from-the-pc" in out, out[:300])
    out = run.command('dir "C:\\Program Files"')
    check("quoted paths work", out.startswith("exit_code: 0"), out[:300])
    out = run.command("echo forbidden-word")
    check("a denied command is blocked", out.startswith("blocked by user config: deny_commands"), out[:200])
    out = run.command("echo x", timeout_seconds=600)
    check("timeout_seconds 600 is refused", out.startswith("error: timeout_seconds must be at most"), out[:200])
    agents = {json.loads(line)["agent"] for line in run.log.read_text(encoding="utf-8").splitlines()}
    check("the log marks remote calls", agents == {"duet"}, str(agents))


def many_agents(run: Run, pool: ThreadPoolExecutor):
    t0 = time.monotonic()
    outs = list(pool.map(lambda i: run.command(f"ping -n 6 127.0.0.1 >nul & echo agent-{i}"), range(AGENTS)))
    seconds = time.monotonic() - t0
    good = sum(o.startswith("exit_code: 0") and f"agent-{i}\n" in o for i, o in enumerate(outs))
    check(f"{AGENTS} commands of 5 s at once, each gets its own answer", good == AGENTS, f"{good} good; {outs[0][:200]}")
    check("they run side by side", seconds < 20, f"{seconds:.1f} s")
    print(f"       {AGENTS} commands took {seconds:.1f} s", flush=True)


def stop_button(run: Run, pool: ThreadPoolExecutor):
    from computer_mcp import inputsim
    calls = [pool.submit(run.command, "ping -n 80 127.0.0.1 >nul", timeout_seconds=85) for _ in range(AGENTS)]

    def pings():
        return run.descendants("ping")

    def finished() -> bool:
        return all(c.done() for c in calls)
    need(f"{AGENTS} long commands run", until(lambda: len(pings()) >= AGENTS, 30))
    inputsim.send_combo(["ctrl", "alt", "shift"], 0x78)
    if until(finished, 6):
        outs = [c.result() for c in calls]
        check("one hotkey stops every running command", all(o.startswith("stopped by user") for o in outs), outs[0][:200])
        check("the commands themselves are killed", until(lambda: not pings(), 10))
        out = run.command("echo x")
        check("calls are refused after Stop", out.startswith("stopped by user"), out[:200])
    else:
        print("[SKIP] the hotkey did not reach the panel (no interactive desktop?)", flush=True)
    run.write_config(autostart=False)  # or the server starts a new panel at once
    panels = run.panels()
    need("the panel is found", panels)
    for p in panels:
        kill(p)
    if not finished():
        check("a dead panel ends every running command", until(finished, 6)
              and all(c.result().startswith("stopped: the control panel") for c in calls))
        check("the commands themselves are killed", until(lambda: not pings(), 10))
    time.sleep(1)
    out = run.command("echo x")
    check("no panel, no calls", out.startswith("stopped: the control panel"), out[:200])


def switch_off(run: Run):
    r = subprocess.run([PYTHON, str(ROOT / "remote.py"), "stop"], cwd=ROOT, env=run.env, timeout=30,
                       capture_output=True, encoding="utf-8", errors="replace")
    check("remote.py stop", r.returncode == 0, r.stdout + r.stderr)
    check("the server process ended", until(lambda: run.server.poll() is not None, 10))
    check("the tunnel ended", until(lambda: not any(p.is_running() for p in run.children), 10))

    def serves() -> bool:
        try:
            return run.request("POST", run.url, json={}, timeout=10).status_code in (200, 401)
        except httpx2.HTTPError:
            return False
    check("the address no longer serves /mcp", until(lambda: not serves(), 15, 1))


def main(run: Run):
    run.start()
    run.url = run.printed(r"https://[a-z0-9-]+\.trycloudflare\.com/mcp\b", 110)
    need("remote.py start prints the address", run.url)
    run.base = run.url.removesuffix("/mcp")
    code = run.printed(r"\b[2-9A-Z]{5}-[2-9A-Z]{5}\b", 10)
    need("remote.py start prints a pairing code", code)
    run.children = [p for p in run.descendants("cloudflared" if REAL else "python")
                    if REAL or "tunnel-stand-in" in p.cmdline()]
    check("the tunnel is a child of the server", len(run.children) >= 1)

    def reachable() -> bool:
        try:
            return run.request("GET", run.base + "/.well-known/oauth-authorization-server", timeout=10).status_code == 200
        except httpx2.HTTPError:
            subprocess.run(["ipconfig", "/flushdns"], capture_output=True)  # Windows remembers "no such name"
            return False
    need("the public address answers", until(reachable, 60, 3))
    listen = {c.laddr.ip for c in psutil.net_connections("tcp") if c.laddr and c.laddr.port == run.port and c.status == psutil.CONN_LISTEN}
    check("the server listens on 127.0.0.1 only", listen == {"127.0.0.1"}, str(listen))
    sign_in(run, code)
    use_tools(run)
    with ThreadPoolExecutor(AGENTS) as pool:
        many_agents(run, pool)
        stop_button(run, pool)
    switch_off(run)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if os.name != "nt":
        sys.exit("Windows only")
    if remote.running():
        sys.exit("The remote mode is on. Turn it off first: remote.cmd stop")
    if SHARED[0].exists() and json.loads(SHARED[0].read_text(encoding="utf-8")).get("state") != "running":
        sys.exit("computer-mcp is stopped or paused in the panel. Press Resume there first.")
    run = Run()

    def too_long():
        print(f"[FAIL] not finished in {LIMIT} s", flush=True)
        run.cleanup()
        os._exit(1)
    watchdog = threading.Timer(LIMIT, too_long)
    watchdog.daemon = True
    watchdog.start()
    try:
        main(run)
    except Exception as e:
        check("no exception", False, f"{type(e).__name__}: {e}")
    finally:
        run.cleanup()
        watchdog.cancel()
    if not all(results):
        print("\n--- remote.py start printed:\n" + "".join(run.out))
    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)
