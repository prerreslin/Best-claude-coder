"""Remote mode sign-in: the pairing flow, then everything that has to be refused. No network, no Windows needed.
python -m pytest tests/test_remote_auth.py
"""
import base64
import hashlib
import json
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from computer_mcp import remote_auth as ra  # noqa: E402

URL = "https://pc.example.ts.net"
CALLBACK = ra.CALLBACKS[0]
VERIFIER = "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
METADATA = {"/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-authorization-server"}
ROUTES = METADATA | {"/register", "/authorize", "/pair", "/token", "/mcp"}


class Clock:
    def __init__(self):
        self.t = time.time()

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(time, "time", c)  # the SDK's handlers call time.time() themselves
    return c


class Remote:
    """The app plus the steps Claude and the owner do with it."""

    def __init__(self, store: Path, clock: Clock, url: str = URL, json_response: bool = True):
        self.log: list[str] = []
        self.auth = ra.RemoteAuth(url, store, self.log.append, clock)
        mcp = MCPServer("toy")

        @mcp.tool()
        def echo(x: str) -> str:
            return x

        @mcp.tool()
        def danger() -> str:
            return "danger ran"

        @mcp.tool()
        async def batch(tool: str) -> str:
            try:
                return (await mcp.call_tool(tool, {})).content[0].text
            except ToolError as e:
                return f"error: {e}"

        self.mcp = mcp
        self.app = ra.build_app(mcp, self.auth, json_response)
        self.http = TestClient(self.app, base_url=self.auth.public_url, follow_redirects=False)

    def register(self, uris=(CALLBACK,), **extra):
        return self.http.post("/register", json={
            "redirect_uris": list(uris), "client_name": "Claude", "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"], **extra})

    def client(self, **extra) -> str:
        r = self.register(**extra)
        assert r.status_code == 201, r.text
        return r.json()["client_id"]

    def authorize(self, cid: str, **change):
        params = {"client_id": cid, "redirect_uri": CALLBACK, "response_type": "code", "code_challenge": CHALLENGE,
                  "code_challenge_method": "S256", "state": "S", "resource": self.auth.mcp_url, **change}
        return self.http.get("/authorize", params={k: v for k, v in params.items() if v is not None})

    def request_id(self, cid: str) -> str:
        r = self.authorize(cid)
        assert r.status_code == 302, r.text
        assert r.headers["location"].startswith(f"{self.auth.public_url}/pair?req=")
        return parse_qs(urlsplit(r.headers["location"]).query)["req"][0]

    def pair(self, rid: str, code: str):
        return self.http.post("/pair", data={"req": rid, "code": code})

    def auth_code(self, cid: str, code: str) -> str:
        r = self.pair(self.request_id(cid), code)
        assert r.status_code in (302, 303), r.text
        query = parse_qs(urlsplit(r.headers["location"]).query)
        assert r.headers["location"].startswith(CALLBACK + "?") and query["state"] == ["S"]
        return query["code"][0]

    def token(self, **data):
        return self.http.post("/token", data=data)

    def exchange(self, cid: str, code: str, **change):
        return self.token(**{"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK,
                             "client_id": cid, "code_verifier": VERIFIER, **change})

    def refresh(self, cid: str, token: str):
        return self.token(grant_type="refresh_token", client_id=cid, refresh_token=token)

    def link(self) -> tuple[str, dict]:
        code = self.auth.open_pairing()
        cid = self.client()
        r = self.exchange(cid, self.auth_code(cid, code))
        assert r.status_code == 200, r.text
        return cid, r.json()

    def rpc(self, method: str, params: dict | None = None, token: str | None = None, **headers):
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        return self.http.post("/mcp", headers={"Accept": "application/json, text/event-stream", **headers},
                              json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})

    def alive(self, token: str) -> bool:
        r = self.rpc("tools/list", token=token)
        assert r.status_code in (200, 401), r.text
        return r.status_code == 200

    def call(self, token: str, name: str, **args) -> dict:
        r = self.rpc("tools/call", {"name": name, "arguments": args}, token)
        assert r.status_code == 200, r.text
        return r.json()["result"]


@pytest.fixture
def store(tmp_path) -> Path:
    return tmp_path / "runtime" / "remote.json"


@pytest.fixture
def pc(store, clock):
    r = Remote(store, clock)
    with r.http:
        yield r


def denied(response, error: str) -> bool:
    return response.status_code == 400 and response.json()["error"] == error


# --- the way in

def test_full_flow(pc):
    r = pc.rpc("initialize")
    assert r.status_code == 401
    meta_url = r.headers["www-authenticate"].split('resource_metadata="')[1].split('"')[0]
    assert meta_url == f"{URL}/.well-known/oauth-protected-resource/mcp"
    resource = pc.http.get(meta_url).json()
    assert resource["resource"] == pc.auth.mcp_url == f"{URL}/mcp"
    assert resource["authorization_servers"] == [URL]
    server = pc.http.get("/.well-known/oauth-authorization-server").json()
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert (server["authorization_endpoint"], server["token_endpoint"], server["registration_endpoint"]) == (
        f"{URL}/authorize", f"{URL}/token", f"{URL}/register")
    assert "revocation_endpoint" not in server

    assert not pc.auth.linked
    code = pc.auth.open_pairing()
    cid = pc.client()
    rid = pc.request_id(cid)
    page = pc.http.get("/pair", params={"req": rid})
    assert page.status_code == 200 and code not in page.text and code.replace("-", "") not in page.text
    r = pc.pair(rid, f" {code.lower()} ")  # typed by hand: case and spaces do not matter
    assert r.status_code in (302, 303)
    tokens = pc.exchange(cid, parse_qs(urlsplit(r.headers["location"]).query)["code"][0]).json()
    assert tokens["token_type"] == "Bearer" and tokens["expires_in"] == ra.ACCESS_SECONDS
    assert pc.auth.linked

    init = pc.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "t", "version": "1"}}, tokens["access_token"])
    assert init.status_code == 200 and init.json()["result"]["serverInfo"]["name"] == "toy"
    assert pc.call(tokens["access_token"], "echo", x="hi")["content"][0]["text"] == "hi"


def test_sse_answers(store, clock):
    """json_response=False is what the tailscale tunnel gets."""
    pc = Remote(store, clock, json_response=False)
    with pc.http:
        _, tokens = pc.link()
        r = pc.rpc("tools/call", {"name": "echo", "arguments": {"x": "hi"}}, tokens["access_token"])
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream") and '"hi"' in r.text
        assert pc.rpc("tools/list").status_code == 401


def test_link_survives_a_restart(pc, store, clock):
    cid, tokens = pc.link()
    again = Remote(store, clock)
    with again.http:
        assert again.auth.linked and again.alive(tokens["access_token"])
        assert again.refresh(cid, tokens["refresh_token"]).status_code == 200


def test_damaged_store_means_not_linked(store, clock):
    store.parent.mkdir(parents=True)
    for text in ("", "{", "[]", "null", "{}"):
        store.write_text(text, encoding="utf-8")
        assert not Remote(store, clock).auth.linked


# --- tokens at /mcp

def test_mcp_refuses_without_a_good_token(pc):
    cid, tokens = pc.link()
    bad = [{}, {"Authorization": "Bearer "}, {"Authorization": "Bearer"}, {"Authorization": "Bearer garbage"},
           {"Authorization": "Basic " + base64.b64encode(f"{cid}:x".encode()).decode()},
           {"Authorization": tokens["access_token"]},
           {"Authorization": f"Bearer {ra._hash(tokens['access_token'])}"},  # what a stolen store file holds
           {"Authorization": f"Bearer {tokens['refresh_token']}"}]
    for headers in bad:
        for method in ("GET", "POST", "DELETE"):
            r = pc.http.request(method, "/mcp", headers=headers)
            assert r.status_code == 401, (headers, method)
            assert r.headers["www-authenticate"].startswith("Bearer ") and "resource_metadata=" in r.headers["www-authenticate"]
    assert pc.http.post(f"/mcp?access_token={tokens['access_token']}", json={}).status_code == 401
    assert pc.alive(tokens["access_token"])


def test_access_token_expires(pc, clock):
    _, tokens = pc.link()
    clock.t += ra.ACCESS_SECONDS - 5
    assert pc.alive(tokens["access_token"])
    clock.t += 10
    assert not pc.alive(tokens["access_token"])


def test_refresh_token_expires(pc, clock):
    cid, tokens = pc.link()
    clock.t += ra.REFRESH_SECONDS + 1
    assert denied(pc.refresh(cid, tokens["refresh_token"]), "invalid_grant")
    assert not pc.auth.linked


def test_access_token_is_not_a_refresh_token(pc):
    cid, tokens = pc.link()
    assert denied(pc.refresh(cid, tokens["access_token"]), "invalid_grant")
    assert pc.alive(tokens["access_token"])


def test_token_of_another_address(pc, store, clock):
    cid, tokens = pc.link()
    moved = Remote(store, clock, "https://other.example.ts.net")
    with moved.http:
        assert not moved.auth.linked and not moved.alive(tokens["access_token"])
        assert moved.refresh(cid, tokens["refresh_token"]).status_code == 401  # the client is unknown there too


def test_unlink(pc, store, clock):
    cid, tokens = pc.link()
    pending = pc.auth.open_pairing()
    rid = pc.request_id(cid)
    pc.auth.unlink()
    assert not pc.auth.linked and not pc.alive(tokens["access_token"])
    assert pc.refresh(cid, tokens["refresh_token"]).status_code == 401
    assert pc.pair(rid, pending).status_code in (400, 403)
    assert not ra.RemoteAuth(URL, store, print, clock).linked


def test_new_pairing_replaces_the_old_link(pc):
    old_cid, old = pc.link()
    new_cid, new = pc.link()
    assert not pc.alive(old["access_token"])
    assert denied(pc.refresh(old_cid, old["refresh_token"]), "invalid_grant")
    assert denied(pc.refresh(old_cid, new["refresh_token"]), "invalid_grant")  # somebody else's token
    assert pc.alive(new["access_token"]) and pc.refresh(new_cid, new["refresh_token"]).status_code == 200


def test_open_pairing_alone_keeps_the_old_link(pc):
    _, tokens = pc.link()
    pc.auth.open_pairing()
    pc.client()
    assert pc.alive(tokens["access_token"])


# --- the pairing code

def test_wrong_code_then_right_code(pc):
    code = pc.auth.open_pairing()
    rid = pc.request_id(pc.client())
    for wrong in ("AAAAA-AAAAA", "", code[:-1], code + "A", "ы" * 10):
        r = pc.pair(rid, wrong)
        assert r.status_code == 403 and "<form" in r.text and "location" not in r.headers
    assert pc.pair(rid, code).status_code in (302, 303)


def test_ten_wrong_codes_close_the_pairing(pc):
    code = pc.auth.open_pairing()
    cid = pc.client()
    rids = [pc.request_id(cid), pc.request_id(cid)]  # a second request does not bring new tries
    for i in range(ra.PAIR_TRIES):
        assert pc.pair(rids[i % 2], "AAAAA-AAAAA").status_code == 403
    for rid in rids:
        r = pc.pair(rid, code)
        assert r.status_code == 403 and "location" not in r.headers
    assert pc.register().status_code == 400
    assert not pc.auth.linked


def test_expired_pairing(pc, clock):
    code = pc.auth.open_pairing()
    cid = pc.client()
    clock.t += ra.PAIR_SECONDS - 1
    rid = pc.request_id(cid)  # a fresh request, so only the code is old
    clock.t += 2
    assert pc.http.get("/pair", params={"req": rid}).status_code == 403
    assert pc.pair(rid, code).status_code == 403
    assert pc.register().status_code == 400


def test_pairing_code_works_once(pc):
    code = pc.auth.open_pairing()
    cid = pc.client()
    first, second = pc.request_id(cid), pc.request_id(cid)
    assert pc.pair(first, code).status_code in (302, 303)
    for rid in (first, second, pc.request_id(cid)):
        r = pc.pair(rid, code)
        assert r.status_code in (400, 403) and "location" not in r.headers


def test_new_pairing_code_kills_the_previous_one(pc):
    old = pc.auth.open_pairing()
    new = pc.auth.open_pairing()
    rid = pc.request_id(pc.client())
    assert pc.pair(rid, old).status_code == 403
    assert pc.pair(rid, new).status_code in (302, 303)


def test_pairing_never_opened(pc):
    assert denied(pc.register(), "invalid_client_metadata")
    pc.auth.open_pairing()
    cid = pc.client()
    pc.auth.close_pairing()
    rid = pc.request_id(cid)
    assert pc.http.get("/pair", params={"req": rid}).status_code == 403
    for code in ("", "-", "AAAAA-AAAAA"):  # a closed pairing has an empty code
        assert pc.pair(rid, code).status_code == 403


# --- authorization codes and PKCE

def test_auth_code_works_once(pc):
    code = pc.auth.open_pairing()
    cid = pc.client()
    ac = pc.auth_code(cid, code)
    assert pc.exchange(cid, ac).status_code == 200
    assert denied(pc.exchange(cid, ac), "invalid_grant")


def test_auth_code_expires(pc, clock):
    code = pc.auth.open_pairing()
    cid = pc.client()
    ac = pc.auth_code(cid, code)
    clock.t += 61
    assert denied(pc.exchange(cid, ac), "invalid_grant")
    assert not pc.auth.linked


def test_wrong_verifier(pc):
    code = pc.auth.open_pairing()
    cid = pc.client()
    ac = pc.auth_code(cid, code)
    for verifier in ("w" * 50, CHALLENGE, ""):
        assert denied(pc.exchange(cid, ac, code_verifier=verifier), "invalid_grant")
    assert pc.token(grant_type="authorization_code", code=ac, redirect_uri=CALLBACK, client_id=cid).status_code == 400
    assert not pc.auth.linked


@pytest.mark.parametrize("change", [{"code_challenge_method": "plain"}, {"code_challenge": None}])
def test_pkce_s256_is_required(pc, change):
    pc.auth.open_pairing()
    r = pc.authorize(pc.client(), **change)
    # OAuth lets the refusal travel to the registered callback, but never to /pair
    assert r.status_code == 302 and r.headers["location"].startswith(CALLBACK + "?")
    assert "error=invalid_request" in r.headers["location"] and "code=" not in r.headers["location"]


def test_code_of_another_client(pc):
    code = pc.auth.open_pairing()
    cid, other = pc.client(), pc.client()
    ac = pc.auth_code(cid, code)
    assert denied(pc.exchange(other, ac), "invalid_grant")
    assert pc.exchange("nobody", ac).status_code == 401
    assert pc.exchange(cid, ac).status_code == 200


def test_other_resource_is_refused(pc):
    pc.auth.open_pairing()
    r = pc.authorize(pc.client(), resource="https://evil.com/mcp")
    assert "/pair" not in r.headers.get("location", "") and "error=" in r.headers["location"]


# --- where codes may be sent

@pytest.mark.parametrize("uris", [
    ["https://evil.com/api/mcp/auth_callback"],
    ["http://claude.ai/api/mcp/auth_callback"],
    ["https://claude.ai/other"],
    ["https://claude.ai/api/mcp/auth_callback/x"],
    ["https://claude.ai/api/mcp/auth_callback?next=https://evil.com"],
    ["https://claude.ai/api/mcp/auth_callback#x"],
    ["https://claude.ai:8443/api/mcp/auth_callback"],
    ["https://claude.ai.evil.com/api/mcp/auth_callback"],
    ["https://claude.ai@evil.com/api/mcp/auth_callback"],
    ["https://claude.ai:x@evil.com/api/mcp/auth_callback"],
    ["https://user@claude.ai/api/mcp/auth_callback"],
    ["https://evil.com\\@claude.ai/api/mcp/auth_callback"],
    ["https://evil.com#@claude.ai/api/mcp/auth_callback"],
    ["http://localhost/api/mcp/auth_callback"],
    ["javascript:alert(1)"],
    [CALLBACK, "https://evil.com/api/mcp/auth_callback"],
    ["https://evil.com/api/mcp/auth_callback", CALLBACK],
    [],
])
def test_foreign_redirect_uris(pc, store, uris):
    pc.auth.open_pairing()
    r = pc.register(uris)
    assert r.status_code == 400 and r.json()["error"] in ("invalid_redirect_uri", "invalid_client_metadata")
    assert not store.exists() or not json.loads(store.read_text(encoding="utf-8"))["clients"]


@pytest.mark.parametrize("uri", ["https://evil.com/api/mcp/auth_callback", CALLBACK + "/", CALLBACK + "?x=1", "nonsense"])
def test_authorize_with_another_redirect_uri(pc, uri):
    pc.auth.open_pairing()
    r = pc.authorize(pc.client(), redirect_uri=uri)
    assert r.status_code == 400 and "location" not in r.headers


def test_token_with_another_redirect_uri(pc):
    code = pc.auth.open_pairing()
    cid = pc.client()
    ac = pc.auth_code(cid, code)
    assert pc.exchange(cid, ac, redirect_uri="https://evil.com/api/mcp/auth_callback").status_code == 400
    assert not pc.auth.linked


# --- refresh rotation

def test_refresh_rotates(pc, clock):
    cid, first = pc.link()
    clock.t += ra.ACCESS_SECONDS + 1
    r = pc.refresh(cid, first["refresh_token"])
    assert r.status_code == 200
    second = r.json()
    assert not {second["access_token"], second["refresh_token"]} & {first["access_token"], first["refresh_token"]}
    assert not pc.alive(first["access_token"]) and pc.alive(second["access_token"])
    clock.t += ra.ACCESS_SECONDS + 1
    assert pc.refresh(cid, second["refresh_token"]).status_code == 200


def test_refresh_retry_after_a_lost_answer(pc, clock):
    cid, first = pc.link()
    assert pc.refresh(cid, first["refresh_token"]).status_code == 200  # this answer never arrived
    clock.t += 3600 * 5
    r = pc.refresh(cid, first["refresh_token"])
    assert r.status_code == 200
    assert pc.alive(r.json()["access_token"])
    assert pc.refresh(cid, r.json()["refresh_token"]).status_code == 200


def test_refresh_retry_within_a_minute(pc, clock):
    cid, first = pc.link()
    second = pc.refresh(cid, first["refresh_token"]).json()
    assert pc.alive(second["access_token"])  # the successor is in use
    clock.t += ra.RETRY_SECONDS - 5
    r = pc.refresh(cid, first["refresh_token"])
    assert r.status_code == 200 and pc.alive(r.json()["access_token"]) and pc.alive(second["access_token"])


@pytest.mark.parametrize("use", ["access", "refresh"])
def test_refresh_reuse_revokes_everything(pc, clock, store, use):
    cid, first = pc.link()
    second = pc.refresh(cid, first["refresh_token"]).json()
    live = [second]
    if use == "access":
        assert pc.alive(second["access_token"])
    else:
        live.append(pc.refresh(cid, second["refresh_token"]).json())
    clock.t += ra.RETRY_SECONDS + 5
    assert denied(pc.refresh(cid, first["refresh_token"]), "invalid_grant")
    assert not pc.auth.linked
    for t in live:
        assert not pc.alive(t["access_token"])
        assert denied(pc.refresh(cid, t["refresh_token"]), "invalid_grant")
    assert not ra.RemoteAuth(URL, store, print, clock).linked  # also after a restart


def test_refresh_cannot_widen_the_scope(pc):
    cid, tokens = pc.link()
    r = pc.token(grant_type="refresh_token", client_id=cid, refresh_token=tokens["refresh_token"], scope="pc admin")
    assert denied(r, "invalid_scope")


# --- the HTTP surface

@pytest.mark.parametrize("host", ["evil.com", "127.0.0.1:47830", "localhost", "pc.example.ts.net.evil.com", ""])
def test_wrong_host_on_every_path(pc, host):
    _, tokens = pc.link()
    for path in sorted(ROUTES) + ["/", "/nothing"]:
        for method in ("GET", "POST", "OPTIONS"):
            r = pc.http.request(method, path, headers={"Host": host, "Authorization": f"Bearer {tokens['access_token']}"})
            assert r.status_code == 400, (method, path, r.status_code)


def test_foreign_origin(pc):
    _, tokens = pc.link()
    assert pc.rpc("tools/list", token=tokens["access_token"], Origin="https://evil.com").status_code == 403
    assert pc.rpc("tools/list", token=tokens["access_token"], Origin="https://claude.ai").status_code == 200


def test_nothing_else_is_open(pc):
    """A new route of the SDK or of ours has to be added here on purpose."""
    assert {r.path for r in pc.app.routes} == ROUTES
    pc.link()
    for path in sorted(ROUTES - METADATA) + ["/", "/sse", "/messages", "/revoke", "/docs", "/openapi.json"]:
        for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"):
            r = pc.http.request(method, path)
            assert r.status_code in (400, 401, 404, 405), (method, path, r.status_code)
    assert pc.http.post("/mcp/", json={}).status_code in (307, 401, 404)


def test_pair_page_is_safe(pc):
    code = pc.auth.open_pairing()
    name = "<script>alert(1)</script>\"'&"
    rid = pc.request_id(pc.client(client_name=name))
    pages = [pc.http.get("/pair", params={"req": rid}), pc.pair(rid, "AAAAA-AAAAA"),
             pc.http.get("/pair", params={"req": '"><script>x</script>'})]
    pc.auth.close_pairing()
    pages.append(pc.http.get("/pair", params={"req": rid}))
    assert [p.status_code for p in pages] == [200, 403, 400, 403]
    assert "&lt;script&gt;alert(1)" in pages[0].text and "&lt;script&gt;alert(1)" in pages[1].text
    for p in pages:
        assert "<script" not in p.text and code not in p.text
        assert p.headers["content-type"].startswith("text/html")
        assert p.headers["cache-control"] == "no-store"
        assert p.headers["x-frame-options"] == "DENY"
        assert p.headers["referrer-policy"] == "no-referrer"
        csp = p.headers["content-security-policy"]
        assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp and "base-uri 'none'" in csp
    assert pc.http.post("/pair", data={"req": rid, "code": "A" * 9000}).status_code == 413


def test_store_holds_no_secrets(pc, store):
    pairing = pc.auth.open_pairing()
    cid = pc.client()
    ac = pc.auth_code(cid, pairing)
    pc.auth.open_pairing()
    pc.client()  # saves while a code is waiting
    first = pc.exchange(cid, ac).json()
    second = pc.refresh(cid, first["refresh_token"]).json()
    text = store.read_text(encoding="utf-8")
    for secret in (pairing, pairing.replace("-", ""), ac, *(t[k] for t in (first, second) for k in ("access_token", "refresh_token"))):
        assert secret not in text
    assert ra._hash(second["access_token"]) in text
    assert not [p for p in store.parent.iterdir() if p != store]
    assert not any(t in line for line in pc.log for t in (pairing, ac, first["access_token"], second["refresh_token"]))


def test_removed_tool_is_out_of_reach(store, clock):
    pc = Remote(store, clock)
    with pc.http:
        _, tokens = pc.link()
        t = tokens["access_token"]
        assert pc.call(t, "batch", tool="danger")["content"][0]["text"] == "danger ran"
        pc.mcp.remove_tool("danger")
        assert "danger ran" not in json.dumps(pc.call(t, "batch", tool="danger"))
        assert pc.call(t, "batch", tool="danger")["content"][0]["text"].startswith("error")
        r = pc.rpc("tools/call", {"name": "danger", "arguments": {}}, t)
        assert "danger ran" not in r.text
        tools = pc.rpc("tools/list", token=t).json()["result"]["tools"]
        assert sorted(x["name"] for x in tools) == ["batch", "echo"]
