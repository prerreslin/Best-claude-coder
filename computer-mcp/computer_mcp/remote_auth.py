"""Sign-in for the remote mode: a one-owner OAuth server in front of the MCP endpoint.

Nobody gets a token without a one-time code that is shown only in the console on this PC (see remote.py).
No Windows imports here, so the tests run anywhere.
"""
import hashlib
import hmac
import html
import json
import os
import secrets
import time
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
                                      OAuthAuthorizationServerProvider, ProviderTokenVerifier, RefreshToken,
                                      RegistrationError, TokenError, construct_redirect_uri)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.transport_security import RequestBodyLimitMiddleware, TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route, request_response

CALLBACKS = ("https://claude.ai/api/mcp/auth_callback",)  # where codes may be sent: Claude's hosted apps only
SCOPE = "pc"
PAIR_SECONDS = 600
PAIR_TRIES = 10
CODE_SECONDS = 60
ACCESS_SECONDS = 3600
REFRESH_SECONDS = 30 * 86400
RETRY_SECONDS = 60  # a spent refresh token still works this long: the answer may have been lost on the way
MAX_CLIENTS = 10
MAX_REQUESTS = 50
ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"  # no 0/O, 1/I; 10 characters = 50 bits

PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>computer-mcp</title><style>
body{{font:17px/1.5 'Segoe UI',system-ui,sans-serif;background:#DCE1E5;color:#1F2A33;margin:0}}
main{{max-width:26rem;margin:12vh auto;padding:0 1.25rem}} h1{{font-size:1.4rem}}
input,button{{font:inherit;width:100%;box-sizing:border-box;padding:.7rem;border:1px solid #1F2A33;margin-top:.6rem}}
input{{font-family:Consolas,monospace;letter-spacing:.12em;text-transform:uppercase}}
button{{background:#1F2A33;color:#fff;cursor:pointer}} .bad{{color:#C8261D}}
</style><main><h1>{title}</h1>{body}</main></html>"""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _page(status: int, title: str, body: str) -> HTMLResponse:
    return HTMLResponse(PAGE.format(title=title, body=body), status, {
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; "
                                   "base-uri 'none'; form-action 'self' https://claude.ai"})


class RemoteAuth(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    """One link at a time. `store` keeps the registered clients and sha256 hashes of the live tokens."""

    def __init__(self, public_url: str, store: Path, log: Callable[[str], None] = print,
                 now: Callable[[], float] = time.time):
        self.public_url = public_url.rstrip("/").lower()
        self.mcp_url = self.public_url + "/mcp"
        self.store, self.log, self.now = store, log, now
        self._code, self._code_until, self._tries = "", 0.0, 0
        self._requests: dict[str, tuple[OAuthClientInformationFull, AuthorizationParams, float]] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._answer: tuple[str, float, OAuthToken] | None = None  # last refresh: repeated within a minute, same answer
        self.data = self._load()

    def _load(self) -> dict:
        empty = {"url": self.public_url, "clients": {}, "grant": None}
        try:
            data = json.loads(self.store.read_text(encoding="utf-8"))
            if data["grant"] is not None:
                data["grant"]["client"], data["grant"]["gen"] + data["grant"]["used"]
                [(t["kind"], t["exp"] + t["gen"] + t["spent"]) for t in data["grant"]["tokens"].values()]
            # another address = another audience: tokens issued for the old one must not work here
            return data if data["url"] == self.public_url and data.keys() == empty.keys() else empty
        except FileNotFoundError:
            return empty
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            self.log("Файл подключения повреждён, нужно подключиться заново.")
            return empty

    def _save(self) -> None:
        self.store.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.store.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data), encoding="utf-8")
        os.replace(tmp, self.store)

    # --- the owner's side: called from the console on this PC only

    @property
    def linked(self) -> bool:
        grant = self.data["grant"]
        return bool(grant) and any(t["kind"] == "refresh" and t["exp"] > self.now() for t in grant["tokens"].values())

    def open_pairing(self) -> str:
        raw = "".join(secrets.choice(ALPHABET) for _ in range(10))
        self._code, self._code_until, self._tries = raw, self.now() + PAIR_SECONDS, PAIR_TRIES
        return f"{raw[:5]}-{raw[5:]}"

    def close_pairing(self) -> None:
        self._code = ""

    def unlink(self) -> None:
        self.close_pairing()
        self._requests.clear()
        self._codes.clear()
        self.data = {"url": self.public_url, "clients": {}, "grant": None}
        self._save()

    def _pairing(self) -> bool:
        return bool(self._code) and self.now() < self._code_until

    # --- OAuth: registration, authorization, tokens (HTTP handlers and PKCE are the SDK's)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = self.data["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not self._pairing():
            raise RegistrationError("invalid_client_metadata", "Pairing is closed. Press Enter in the remote console on the PC.")
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not uris or any(u not in CALLBACKS for u in uris):
            self.log(f"Отказ: чужой адрес возврата {ascii(uris)[:200]}")
            raise RegistrationError("invalid_redirect_uri", "Only Claude's hosted callback URL is accepted")
        raw = client_info.model_dump(mode="json", exclude_none=True)
        if len(json.dumps(raw)) > 4000:
            raise RegistrationError("invalid_client_metadata", "Client metadata is too long")
        clients = self.data["clients"]
        linked = (self.data["grant"] or {}).get("client")
        for old in [c for c in clients if c != linked][:max(0, len(clients) + 1 - MAX_CLIENTS)]:
            del clients[old]
        clients[client_info.client_id] = raw
        self._save()

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/").lower() != self.mcp_url:
            raise AuthorizeError("invalid_target", "Unknown resource")
        self._requests = {k: v for k, v in self._requests.items() if v[2] > self.now()}
        while len(self._requests) >= MAX_REQUESTS:
            del self._requests[next(iter(self._requests))]
        rid = secrets.token_urlsafe(24)
        self._requests[rid] = (client, params, self.now() + PAIR_SECONDS)
        return f"{self.public_url}/pair?req={rid}"

    async def _pair(self, request: Request) -> Response:
        """The only page a person sees: asks for the code from the console."""
        fields = request.query_params if request.method == "GET" else await request.form()
        rid = str(fields.get("req", ""))
        pending = self._requests.get(rid)
        if pending is None or pending[2] < self.now():
            return _page(400, "Запрос устарел", "<p>Вернись в Claude и нажми «Подключить» ещё раз.</p>")
        if not self._pairing():
            return _page(403, "Подключение закрыто", "<p>На ноутбуке в окне computer-mcp remote нажми Enter, появится "
                                                     "новый код. Потом обнови эту страницу.</p>")
        client, params, _ = pending
        wrong = ""
        if request.method == "POST":
            typed = "".join(str(fields.get("code", "")).upper().split()).replace("-", "")
            if hmac.compare_digest(typed.encode(), self._code.encode()):
                self.close_pairing()
                self._requests.clear()
                code = secrets.token_urlsafe(32)
                self._codes = {code: AuthorizationCode(
                    code=code, scopes=[SCOPE], expires_at=self.now() + CODE_SECONDS, client_id=client.client_id,
                    code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
                    redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly, resource=self.mcp_url)}
                return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state),
                                        303, {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
            self._tries -= 1
            if self._tries <= 0:
                self.close_pairing()
                self.log("Слишком много неверных кодов, подключение закрыто. Enter = новый код.")
                return _page(403, "Подключение закрыто", "<p>Слишком много неверных кодов. Нажми Enter в окне "
                                                         "computer-mcp remote и начни заново.</p>")
            wrong = '<p class="bad">Код не подошёл.</p>'
        name = html.escape((client.client_name or "Claude")[:60])
        back = html.escape(urlsplit(str(params.redirect_uri)).hostname or "")
        return _page(403 if wrong else 200, "Доступ к этому компьютеру", f"""{wrong}
<p>«{name}» ({back}) получит доступ к компьютеру, на котором запущен computer-mcp. Введи код из его окна, только если
ты сам только что нажал «Подключить» в Claude.</p>
<form method="post" action="/pair"><input type="hidden" name="req" value="{html.escape(rid)}">
<label>Код<input name="code" maxlength="20" autocomplete="off" autofocus required></label>
<button>Подключить</button></form>""")

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str) -> AuthorizationCode | None:
        code = self._codes.get(authorization_code)
        return code if code and code.client_id == client.client_id and code.expires_at > self.now() else None

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode) -> OAuthToken:
        if self._codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "authorization code was already used")
        self.data["grant"] = {"client": client.client_id, "gen": 0, "used": 0, "tokens": {}}
        self.log("Claude подключён.")
        return self._issue()

    def _issue(self) -> OAuthToken:
        grant, now = self.data["grant"], self.now()
        grant["gen"] += 1
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        grant["tokens"] = {h: t for h, t in grant["tokens"].items() if t["exp"] > now}
        for token, kind, ttl in ((access, "access", ACCESS_SECONDS), (refresh, "refresh", REFRESH_SECONDS)):
            grant["tokens"][_hash(token)] = {"kind": kind, "gen": grant["gen"], "exp": int(now + ttl), "spent": 0}
        self._save()
        return OAuthToken(access_token=access, refresh_token=refresh, expires_in=ACCESS_SECONDS, scope=SCOPE)

    def _find(self, token: str, kind: str) -> dict | None:
        grant = self.data["grant"]
        rec = grant["tokens"].get(_hash(token)) if grant else None
        return rec if rec and rec["kind"] == kind and rec["exp"] > self.now() else None

    def _used(self, gen: int) -> None:
        """A token of generation `gen` came back, so its owner has it and older refresh tokens are no longer needed."""
        if gen > self.data["grant"]["used"]:
            self.data["grant"]["used"] = gen
            self._save()

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        rec = self._find(refresh_token, "refresh")
        if rec is None or self.data["grant"]["client"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=client.client_id, scopes=[SCOPE], expires_at=rec["exp"],
                            resource=self.mcp_url)

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        rec = self._find(refresh_token.token, "refresh")
        if rec is None:
            raise TokenError("invalid_grant", "refresh token does not exist")
        spent = _hash(refresh_token.token)
        if self._answer and self._answer[0] == spent and self.now() - self._answer[1] <= RETRY_SECONDS:
            return self._answer[2]
        if self.data["grant"]["used"] > rec["gen"] and self.now() - rec["spent"] > RETRY_SECONDS:
            self.data["grant"] = None  # two holders of one token: one of them is not the owner
            self._save()
            self.log("Старый ключ использован повторно, связь с Claude разорвана. Enter = новый код.")
            raise TokenError("invalid_grant", "refresh token was already used")
        self._used(rec["gen"])
        rec["spent"] = rec["spent"] or self.now()
        self._answer = (spent, self.now(), self._issue())
        return self._answer[2]

    async def load_access_token(self, token: str) -> AccessToken | None:
        rec = self._find(token, "access")
        if rec is None:
            return None
        self._used(rec["gen"])
        return AccessToken(token=token, client_id=self.data["grant"]["client"], scopes=[SCOPE], expires_at=rec["exp"],
                           resource=self.mcp_url)

    async def revoke_token(self, token) -> None:
        self.unlink()


def build_app(mcp, auth: RemoteAuth, json_response: bool) -> Starlette:
    """The whole HTTP surface. `/mcp` answers only to a token that RemoteAuth issued."""
    site = urlsplit(auth.public_url)
    pair = RequestBodyLimitMiddleware(request_response(auth._pair), 8192)
    app = mcp._lowlevel_server.streamable_http_app(
        json_response=json_response, stateless_http=True,
        auth=AuthSettings(
            issuer_url=auth.public_url, resource_server_url=auth.mcp_url, validate_token_resource=True,
            required_scopes=[SCOPE],
            client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE])),
        auth_server_provider=auth, token_verifier=ProviderTokenVerifier(auth),
        transport_security=TransportSecuritySettings(allowed_hosts=[site.netloc],
                                                     allowed_origins=[auth.public_url, "https://claude.ai"]),
        custom_starlette_routes=[Route("/pair", pair, methods=["GET", "POST"])])
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[site.hostname], www_redirect=False)
    return app
