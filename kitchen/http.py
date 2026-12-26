"""Multi-tenancy, session binding, HTTP routes (/healthz, /digest, /login), and ASGI auth middleware."""

from __future__ import annotations

from collections import OrderedDict
import contextvars
import hmac
import json
import re
import threading
import time
from pathlib import Path
from typing import Callable

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer

from .auth import KitchenOAuthProvider, render_login_page
from .db import connect
from .offers import OfferStore
from .status import Kitchen

_TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
active_kitchen: contextvars.ContextVar[Kitchen | None] = contextvars.ContextVar("active_kitchen", default=None)

# Do not add `form-action 'self'`: CSP Level 3 enforces `form-action` across the 302 redirect
# after POST /login, which blocks browsers from following OAuth callbacks to external origins.
_LOGIN_SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}


def parse_tenants(raw: str) -> dict[str, str]:
    """Parse tenant map into {token: household_id} from JSON '{"house":"token"}' or 'house=token,house2=token2'."""
    text = raw.strip()
    if not text:
        return {}
    if text.startswith("{"):
        pairs = json.loads(text)
        if not isinstance(pairs, dict):
            raise ValueError("KITCHEN_TENANTS JSON must be an object mapping household -> token")
        items = list(pairs.items())
    else:
        items = []
        for entry in re.split(r"[,\n]+", text):
            entry = entry.strip()
            if not entry or entry.startswith("#"):
                continue
            if "=" not in entry:
                raise ValueError(f"Invalid tenant entry {entry!r}; expected household=token")
            house, token = entry.split("=", 1)
            items.append((house.strip(), token.strip()))
    token_to_house: dict[str, str] = {}
    for house, token in items:
        if not _TENANT_RE.match(house):
            raise ValueError(f"Invalid household id {house!r} (use letters, digits, -, _)")
        if not token or "/" in token:
            raise ValueError(f"Invalid token for household {house!r}")
        if token in token_to_house:
            raise ValueError(f"Duplicate token assigned to {house!r} and {token_to_house[token]!r}")
        token_to_house[token] = house
    return token_to_house


class SessionRegistry:
    """Thread-safe MCP session -> owner binding with SQLite persistence across restarts."""

    def __init__(self, db_path: Path | None = None, *, max_cached: int = 10000) -> None:
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, str] = OrderedDict()
        self._max_cached = max_cached
        self._conn = connect(db_path) if db_path is not None else None
        if self._conn is not None:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS mcp_session (sid TEXT PRIMARY KEY, owner TEXT NOT NULL, updated_at REAL NOT NULL)"
            )
            self._conn.commit()

    def get(self, sid: str) -> str | None:
        with self._lock:
            owner = self._cache.get(sid)
            if owner is not None:
                self._cache.move_to_end(sid)
                return owner
            if self._conn is not None:
                row = self._conn.execute("SELECT owner FROM mcp_session WHERE sid = ?", (sid,)).fetchone()
                if row is not None:
                    self._remember(sid, row[0])
                    return row[0]
            return None

    def bind(self, sid: str, owner: str) -> None:
        with self._lock:
            self._remember(sid, owner)
            if self._conn is not None:
                self._conn.execute(
                    "INSERT OR REPLACE INTO mcp_session (sid, owner, updated_at) VALUES (?, ?, ?)",
                    (sid, owner, time.time()),
                )
                self._conn.commit()

    def delete(self, sid: str) -> None:
        with self._lock:
            self._cache.pop(sid, None)
            if self._conn is not None:
                self._conn.execute("DELETE FROM mcp_session WHERE sid = ?", (sid,))
                self._conn.commit()

    def _remember(self, sid: str, owner: str) -> None:
        self._cache[sid] = owner
        self._cache.move_to_end(sid)
        while len(self._cache) > self._max_cached:
            self._cache.popitem(last=False)

    def close(self) -> None:
        with self._lock:
            self._cache.clear()
            if self._conn is not None:
                self._conn.close()
                self._conn = None


class TenantManager:
    """Manages isolated per-household Kitchen instances backed by one shared OfferStore."""

    def __init__(self, *, tenants_dir: Path, token_to_house: dict[str, str], default_db: Path | None = None,
                 offers_db: Path | None = None, offers_file: Path | None = None, auto_refresh: bool = True,
                 max_open_tenants: int = 64, oauth_provider: KitchenOAuthProvider | None = None) -> None:
        self.tenants_dir = tenants_dir
        self.token_to_house = dict(token_to_house)
        self.default_db = default_db
        self.max_open_tenants = max(1, max_open_tenants)
        self.oauth_provider = oauth_provider
        self._lock = threading.RLock()
        self._kitchens: OrderedDict[str, Kitchen] = OrderedDict()
        self.offer_store = OfferStore(offers_db or (tenants_dir / "offers.sqlite3"),
                                      offers_file=offers_file, auto_refresh=auto_refresh)
        self.sessions = SessionRegistry(tenants_dir / "sessions.sqlite3")

    def resolve_token(self, candidate: str) -> str | None:
        for token, house in self.token_to_house.items():
            if hmac.compare_digest(candidate, token):
                return house
        return None

    def get(self, house: str) -> Kitchen:
        with self._lock:
            k = self._kitchens.get(house)
            if k is not None:
                self._kitchens.move_to_end(house)
                return k
            if house == "default" and self.default_db is not None:
                db_path = self.default_db
            else:
                if not _TENANT_RE.match(house):
                    raise ValueError(f"Invalid household id {house!r}")
                db_path = self.tenants_dir / f"{house}.sqlite3"
            k = Kitchen(db_path, offer_store=self.offer_store)
            self._kitchens[house] = k
            while len(self._kitchens) > self.max_open_tenants:
                _, evicted = self._kitchens.popitem(last=False)
                evicted.close()
            return k

    def close(self) -> None:
        with self._lock:
            for k in self._kitchens.values():
                k.close()
            self._kitchens.clear()
            self.offer_store.close()
            self.sessions.close()
            if self.oauth_provider is not None:
                self.oauth_provider.close()


def register_http_routes(
    mcp: MCPServer,
    *,
    api_version: str,
    default_kitchen: Kitchen | None,
    tenant_manager: TenantManager | None,
    oauth_provider: KitchenOAuthProvider | None,
) -> None:
    """Attach /healthz, /digest, /api/digest, and (when OAuth is enabled) /login to an MCPServer."""

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> Response:
        return JSONResponse({"ok": True, "api_version": api_version})

    async def _digest_http(request: Request) -> Response:
        k: Kitchen | None = active_kitchen.get()
        if k is None and tenant_manager is not None:
            auth = request.headers.get("authorization", "")
            if auth.startswith("Bearer "):
                bearer = auth[7:].strip()
                house = tenant_manager.resolve_token(bearer)
                if house is not None:
                    k = await anyio.to_thread.run_sync(tenant_manager.get, house)
                elif oauth_provider is not None:
                    tok = await oauth_provider.load_access_token(bearer)
                    if tok and tok.subject:
                        k = await anyio.to_thread.run_sync(tenant_manager.get, tok.subject)
        if k is None:
            k = default_kitchen
        if k is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            expiry_days = int(request.query_params.get("expiry_days", "2"))
        except ValueError:
            expiry_days = 2
        include_offers = request.query_params.get("include_offers", "1").lower() not in ("0", "false", "no")
        try:
            offer_limit = int(request.query_params.get("offer_limit", "5"))
        except ValueError:
            offer_limit = 5
        kitchen_ref = k
        result = await anyio.to_thread.run_sync(
            lambda: kitchen_ref.get_proactive_digest(
                expiry_days=expiry_days,
                include_offers=include_offers,
                offer_limit=offer_limit,
            )
        )
        return JSONResponse(result)

    @mcp.custom_route("/digest", methods=["GET"])
    async def digest_route(request: Request) -> Response:
        return await _digest_http(request)

    @mcp.custom_route("/api/digest", methods=["GET"])
    async def api_digest_route(request: Request) -> Response:
        return await _digest_http(request)

    if oauth_provider is not None:
        @mcp.custom_route("/login", methods=["GET", "POST"])
        async def login_route(request: Request) -> Response:
            if request.method == "GET":
                req_id = request.query_params.get("req", "")
                pending = oauth_provider.get_pending(req_id)
                if pending is None:
                    return HTMLResponse("Authorization request expired. Please reconnect from your AI app.",
                                        status_code=400, headers=_LOGIN_SECURITY_HEADERS)
                body = render_login_page(req_id=req_id, csrf=pending["csrf"], public_signup=oauth_provider.public_signup)
                return HTMLResponse(body, headers=_LOGIN_SECURITY_HEADERS)

            ip = (
                request.headers.get("cf-connecting-ip")
                or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
                or (request.client.host if request.client else "unknown")
            )
            if not oauth_provider.check_rate_limit(ip):
                return HTMLResponse("Too many attempts. Please wait a few minutes.", status_code=429, headers=_LOGIN_SECURITY_HEADERS)
            form = await request.form()
            req_id = str(form.get("req") or "")
            csrf = str(form.get("csrf") or "")
            act = str(form.get("action") or "login")
            username = str(form.get("username") or "")
            password = str(form.get("password") or "")
            invite_code = str(form.get("invite_code") or "")
            pending = oauth_provider.get_pending(req_id)
            if pending is None:
                return HTMLResponse("Authorization request expired. Please reconnect from your AI app.",
                                    status_code=400, headers=_LOGIN_SECURITY_HEADERS)

            if act == "register":
                subject, err = await anyio.to_thread.run_sync(
                    lambda: oauth_provider.register_user(username, password, invite_code=invite_code)
                )
                if err or subject is None:
                    body = render_login_page(req_id=req_id, csrf=pending["csrf"], public_signup=oauth_provider.public_signup,
                                             error=err or "Registration failed.", mode="register", username=username)
                    return HTMLResponse(body, status_code=400, headers=_LOGIN_SECURITY_HEADERS)
            else:
                subject = await anyio.to_thread.run_sync(oauth_provider.authenticate_user, username, password)
                if subject is None:
                    body = render_login_page(req_id=req_id, csrf=pending["csrf"], public_signup=oauth_provider.public_signup,
                                             error="Invalid household name or password.", mode="login", username=username)
                    return HTMLResponse(body, status_code=401, headers=_LOGIN_SECURITY_HEADERS)

            redirect_url = await anyio.to_thread.run_sync(oauth_provider.complete_authorization, req_id, csrf, subject)
            return RedirectResponse(redirect_url, status_code=302, headers={"Cache-Control": "no-store"})


def oauth_session_guard(app: ASGIApp, oauth_provider: KitchenOAuthProvider, sessions: SessionRegistry) -> ASGIApp:
    """Bind MCP session IDs to the OAuth subject that created them, blocking cross-user session reuse."""

    async def guarded_app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") != "/mcp":
            await app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in (scope.get("headers") or [])}
        auth = headers.get(b"authorization", b"").decode("latin1")
        subject: str | None = None
        if auth.startswith("Bearer "):
            tok = await oauth_provider.load_access_token(auth[7:].strip())
            if tok and tok.subject:
                subject = tok.subject
        req_sid = headers.get(b"mcp-session-id", b"").decode("latin1").strip()
        if req_sid and subject:
            owner = sessions.get(req_sid)
            if owner is not None and owner != subject:
                await send({"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": b'{"error":"forbidden"}'})
                return
            if scope.get("method") == "DELETE":
                sessions.delete(req_sid)

        async def tracked_send(message: Message) -> None:
            if subject and message["type"] == "http.response.start":
                for k, v in message.get("headers") or ():
                    if k.lower() == b"mcp-session-id":
                        sid = v.decode("latin1").strip()
                        if sid:
                            sessions.bind(sid, subject)
            await send(message)

        await app(scope, receive, tracked_send)

    return guarded_app


def tenant_gate(app: ASGIApp, manager: TenantManager) -> ASGIApp:
    """Multi-tenant secret gate for HTTP mode; /healthz stays open for uptime checks."""
    sessions = manager.sessions

    async def reject(send: Send, status: int, code: str) -> None:
        body = json.dumps({"error": code}).encode()
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})

    async def gated(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") == "/healthz":
            await app(scope, receive, send)
            return

        path = scope.get("path") or ""
        headers = {k.lower(): v for k, v in (scope.get("headers") or [])}
        house: str | None = None

        segments = path.split("/", 2)
        if len(segments) >= 2 and segments[1]:
            house = manager.resolve_token(segments[1])
            if house is not None:
                inner = "/" + segments[2] if len(segments) == 3 else "/"
                scope = dict(scope, path=inner, raw_path=inner.encode())

        if house is None:
            auth = headers.get(b"authorization", b"").decode("latin1")
            if auth.startswith("Bearer "):
                house = manager.resolve_token(auth[7:].strip())

        if house is None:
            await reject(send, 401, "unauthorized")
            return

        req_sid = headers.get(b"mcp-session-id", b"").decode("latin1").strip()
        if req_sid:
            owner = sessions.get(req_sid)
            if owner is not None and owner != house:
                await reject(send, 403, "forbidden")
                return
            if scope.get("method") == "DELETE":
                sessions.delete(req_sid)

        async def tracked_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                for k, v in message.get("headers") or ():
                    if k.lower() == b"mcp-session-id":
                        sid = v.decode("latin1").strip()
                        if sid:
                            sessions.bind(sid, house)
            await send(message)

        kitchen = await anyio.to_thread.run_sync(manager.get, house)
        token_ctx = active_kitchen.set(kitchen)
        try:
            await app(scope, receive, tracked_send)
        finally:
            active_kitchen.reset(token_ctx)

    return gated


def build_http_app_with_factory(
    server_factory: Callable[..., MCPServer],
    *,
    host: str,
    db_path: Path,
    tenants_dir: Path | None = None,
    token_to_house: dict[str, str] | None = None,
    issuer_url: str | None = None,
    invite_codes: list[str] | None = None,
    public_signup: bool = False,
    max_households: int = 500,
    offers_file: Path | None = None,
    auto_refresh: bool = True,
) -> tuple[ASGIApp, TenantManager | None, Kitchen | None]:
    """Build the Streamable HTTP ASGI app (OAuth 2.1 multi-tenant, static-token multi-tenant, or single-tenant)."""
    if issuer_url:
        tdir = tenants_dir or (db_path.parent / "households")
        issuer = issuer_url.rstrip("/")
        oauth_provider = KitchenOAuthProvider(
            tdir / "auth.sqlite3",
            issuer_url=issuer,
            invite_codes=invite_codes,
            public_signup=public_signup,
            max_households=max_households,
        )
        manager = TenantManager(
            tenants_dir=tdir,
            token_to_house=token_to_house or {},
            offers_file=offers_file,
            auto_refresh=auto_refresh,
            oauth_provider=oauth_provider,
        )
        auth_settings = AuthSettings.model_validate({
            "issuer_url": issuer,
            "resource_server_url": f"{issuer}/mcp",
            "validate_token_resource": True,
            "client_registration_options": ClientRegistrationOptions(
                enabled=True, valid_scopes=["kitchen"], default_scopes=["kitchen"]
            ),
            "revocation_options": RevocationOptions(enabled=True),
        })
        server = server_factory(None, tenant_manager=manager, oauth_provider=oauth_provider, auth_settings=auth_settings)
        app = oauth_session_guard(server.streamable_http_app(host=host), oauth_provider, manager.sessions)
        return app, manager, None
    if token_to_house:
        single_default = set(token_to_house.values()) == {"default"} and tenants_dir is None
        tdir = tenants_dir or (db_path.parent / "households")
        manager = TenantManager(
            tenants_dir=tdir,
            token_to_house=token_to_house,
            default_db=db_path if "default" in token_to_house.values() else None,
            offers_db=db_path if single_default else None,
            offers_file=offers_file,
            auto_refresh=auto_refresh,
        )
        server = server_factory(None)
        app = tenant_gate(server.streamable_http_app(host=host), manager)
        return app, manager, None
    kitchen = Kitchen(db_path, offers_file=offers_file, auto_refresh=auto_refresh)
    server = server_factory(kitchen)
    return server.streamable_http_app(host=host), None, kitchen
