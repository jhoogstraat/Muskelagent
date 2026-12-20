"""MCP OAuth 2.1 Authorization Server provider with SQLite persistence, invite codes, and login UI.

Supports ChatGPT, claude.ai, and any MCP OAuth 2.1 client (Dynamic Client Registration + PKCE + refresh rotation).
- Friends & family mode (default): set KITCHEN_INVITE_CODE (or create one-time invites via `python -m kitchen.auth create-invite`).
- Public mode: set KITCHEN_PUBLIC_SIGNUP=1 (with KITCHEN_MAX_HOUSEHOLDS cap and per-IP rate limiting).
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import anyio
from pydantic import AnyUrl

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .db import connect, utc_now

_USER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
ACCESS_TTL = 3600           # 1 hour
REFRESH_TTL = 30 * 86400    # 30 days
CODE_TTL = 300              # 5 minutes
PENDING_TTL = 600           # 10 minutes

AUTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS user (
    id TEXT PRIMARY KEY,
    pw_salt TEXT NOT NULL,
    pw_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invite (
    code_hash TEXT PRIMARY KEY,
    uses_left INTEGER,
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_client (
    client_id TEXT PRIMARY KEY,
    info TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_pending (
    id TEXT PRIMARY KEY,
    csrf TEXT NOT NULL,
    client_id TEXT NOT NULL,
    params TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_code (
    code_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    scopes TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    redirect_uri_explicit INTEGER NOT NULL,
    resource TEXT,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_token (
    token_hash TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('access','refresh')),
    pair_hash TEXT,
    client_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    scopes TEXT NOT NULL,
    resource TEXT,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oauth_token_sub ON oauth_token (subject);
CREATE INDEX IF NOT EXISTS idx_oauth_token_exp ON oauth_token (expires_at);
"""


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _hash_password(password: str, salt: bytes | None = None) -> tuple[str, str]:
    raw_salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=raw_salt, n=16384, r=8, p=1, dklen=32)
    return raw_salt.hex(), digest.hex()


def _verify_password(password: str, salt_hex: str, hash_hex: str) -> bool:
    _, candidate = _hash_password(password, bytes.fromhex(salt_hex))
    return hmac.compare_digest(candidate, hash_hex)


_DUMMY_SALT, _DUMMY_HASH = _hash_password("dummy-timing-guard")


class KitchenOAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    """Persistent SQLite-backed OAuth 2.1 Authorization Server for multi-tenant Kitchen Agent."""

    def __init__(
        self,
        db_path: Path,
        *,
        issuer_url: str,
        invite_codes: list[str] | None = None,
        public_signup: bool = False,
        max_households: int = 500,
    ) -> None:
        self.db_path = db_path
        self.issuer_url = issuer_url.rstrip("/")
        self.static_invites = [c.strip() for c in (invite_codes or []) if c.strip()]
        self.public_signup = public_signup
        self.max_households = max(1, max_households)
        self._lock = threading.RLock()
        self.conn = connect(db_path)
        self.conn.executescript(AUTH_SCHEMA)
        self._attempts: dict[str, list[float]] = defaultdict(list)
        self._token_cache: dict[str, AccessToken] = {}

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def _prune(self) -> None:
        now = time.time()
        self.conn.execute("DELETE FROM oauth_pending WHERE expires_at < ?", (now,))
        self.conn.execute("DELETE FROM oauth_code WHERE expires_at < ?", (now,))
        self.conn.execute("DELETE FROM oauth_token WHERE expires_at < ?", (int(now),))

    # --- rate limiting ------------------------------------------------------------------------
    def check_rate_limit(self, ip: str, limit: int = 20, window: float = 300.0) -> bool:
        now = time.time()
        with self._lock:
            hits = [t for t in self._attempts[ip] if now - t < window]
            if len(hits) >= limit:
                self._attempts[ip] = hits
                return False
            hits.append(now)
            self._attempts[ip] = hits
            if len(self._attempts) > 2000:
                self._attempts.clear()
            return True

    # --- user & invite management -------------------------------------------------------------
    def create_invite(self, *, uses: int | None = 1, note: str | None = None) -> str:
        code = secrets.token_urlsafe(12)
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.execute(
                "INSERT INTO invite (code_hash, uses_left, note, created_at) VALUES (?,?,?,?)",
                (_sha256(code), uses, note, utc_now()),
            )
            self.conn.execute("COMMIT")
        return code

    def _consume_invite(self, code: str) -> bool:
        code = code.strip()
        if not code:
            return False
        for static in self.static_invites:
            if hmac.compare_digest(code, static):
                return True
        digest = _sha256(code)
        row = self.conn.execute("SELECT uses_left FROM invite WHERE code_hash = ?", (digest,)).fetchone()
        if row is None:
            return False
        uses = row["uses_left"]
        if uses is not None:
            if uses <= 0:
                return False
            if uses == 1:
                self.conn.execute("DELETE FROM invite WHERE code_hash = ?", (digest,))
            else:
                self.conn.execute("UPDATE invite SET uses_left = uses_left - 1 WHERE code_hash = ?", (digest,))
        return True

    def register_user(self, username: str, password: str, *, invite_code: str = "") -> tuple[str | None, str | None]:
        """Create a new household account. Returns (household_id, error_message)."""
        house = username.strip().lower()
        if not _USER_RE.match(house):
            return None, "Household name must be 2–32 characters (lowercase letters, digits, -, _)."
        if len(password) < 8:
            return None, "Password must be at least 8 characters."
        with self._lock:
            count = self.conn.execute("SELECT count(*) FROM user").fetchone()[0]
            if count >= self.max_households:
                return None, "This server has reached its maximum number of households."
            if self.conn.execute("SELECT 1 FROM user WHERE id = ?", (house,)).fetchone():
                return None, "That household name is already taken."
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                if not self.public_signup and not self._consume_invite(invite_code):
                    self.conn.execute("ROLLBACK")
                    return None, "Invalid or already used invite code."
                salt_hex, hash_hex = _hash_password(password)
                self.conn.execute(
                    "INSERT INTO user (id, pw_salt, pw_hash, created_at) VALUES (?,?,?,?)",
                    (house, salt_hex, hash_hex, utc_now()),
                )
                self.conn.execute("COMMIT")
                return house, None
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def authenticate_user(self, username: str, password: str) -> str | None:
        house = username.strip().lower()
        with self._lock:
            row = self.conn.execute("SELECT pw_salt, pw_hash FROM user WHERE id = ?", (house,)).fetchone()
        if row is None:
            _verify_password(password, _DUMMY_SALT, _DUMMY_HASH)
            return None
        return house if _verify_password(password, row["pw_salt"], row["pw_hash"]) else None

    def list_users(self) -> list[dict[str, str]]:
        with self._lock:
            return [dict(r) for r in self.conn.execute("SELECT id, created_at FROM user ORDER BY created_at")]

    def delete_user(self, username: str) -> bool:
        house = username.strip().lower()
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.execute("DELETE FROM oauth_token WHERE subject = ?", (house,))
            self.conn.execute("DELETE FROM oauth_code WHERE subject = ?", (house,))
            deleted = self.conn.execute("DELETE FROM user WHERE id = ?", (house,)).rowcount > 0
            self.conn.execute("COMMIT")
            self._token_cache = {k: v for k, v in self._token_cache.items() if v.subject != house}
            return deleted

    # --- OAuthAuthorizationServerProvider -----------------------------------------------------
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._lock:
            row = self.conn.execute("SELECT info FROM oauth_client WHERE client_id = ?", (client_id,)).fetchone()
        if row is None:
            return None
        return OAuthClientInformationFull.model_validate_json(row["info"])

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        assert client_info.client_id is not None
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.execute(
                "INSERT OR REPLACE INTO oauth_client (client_id, info, created_at) VALUES (?,?,?)",
                (client_info.client_id, client_info.model_dump_json(), utc_now()),
            )
            self.conn.execute("COMMIT")

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        assert client.client_id is not None
        req_id = secrets.token_urlsafe(24)
        csrf = secrets.token_urlsafe(24)
        payload = json.dumps({
            "state": params.state,
            "scopes": params.scopes or [],
            "code_challenge": params.code_challenge,
            "redirect_uri": str(params.redirect_uri),
            "redirect_uri_explicit": params.redirect_uri_provided_explicitly,
            "resource": params.resource or f"{self.issuer_url}/mcp",
        })
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            self._prune()
            self.conn.execute(
                "INSERT INTO oauth_pending (id, csrf, client_id, params, expires_at) VALUES (?,?,?,?,?)",
                (req_id, csrf, client.client_id, payload, time.time() + PENDING_TTL),
            )
            self.conn.execute("COMMIT")
        return f"{self.issuer_url}/login?{urlencode({'req': req_id})}"

    def get_pending(self, req_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM oauth_pending WHERE id = ?", (req_id,)).fetchone()
        if row is None or row["expires_at"] < time.time():
            return None
        return dict(row)

    def complete_authorization(self, req_id: str, csrf: str, subject: str) -> str:
        """Consume pending request and mint a single-use AuthorizationCode bound to `subject`."""
        with self._lock:
            row = self.conn.execute("SELECT * FROM oauth_pending WHERE id = ?", (req_id,)).fetchone()
            if row is None or row["expires_at"] < time.time():
                raise AuthorizeError(error="invalid_request", error_description="Authorization request expired.")
            if not hmac.compare_digest(csrf, row["csrf"]):
                raise AuthorizeError(error="invalid_request", error_description="Invalid CSRF token.")
            params = json.loads(row["params"])
            code = secrets.token_urlsafe(32)
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.execute("DELETE FROM oauth_pending WHERE id = ?", (req_id,))
            self.conn.execute(
                "INSERT INTO oauth_code (code_hash, client_id, subject, scopes, code_challenge, redirect_uri, "
                "redirect_uri_explicit, resource, expires_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    _sha256(code), row["client_id"], subject, json.dumps(params["scopes"]),
                    params["code_challenge"], params["redirect_uri"], int(params["redirect_uri_explicit"]),
                    params.get("resource"), time.time() + CODE_TTL,
                ),
            )
            self.conn.execute("COMMIT")
        return construct_redirect_uri(params["redirect_uri"], code=code, state=params.get("state"))

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM oauth_code WHERE code_hash = ? AND client_id = ?",
                (_sha256(authorization_code), client.client_id),
            ).fetchone()
        if row is None or row["expires_at"] < time.time():
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=json.loads(row["scopes"]),
            expires_at=row["expires_at"],
            client_id=row["client_id"],
            code_challenge=row["code_challenge"],
            redirect_uri=AnyUrl(row["redirect_uri"]),
            redirect_uri_provided_explicitly=bool(row["redirect_uri_explicit"]),
            resource=row["resource"],
            subject=row["subject"],
        )

    def _issue_pair(self, client_id: str, subject: str, scopes: list[str], resource: str | None) -> OAuthToken:
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        a_hash, r_hash = _sha256(access), _sha256(refresh)
        now = int(time.time())
        scopes_json = json.dumps(scopes)
        self.conn.execute(
            "INSERT INTO oauth_token (token_hash, kind, pair_hash, client_id, subject, scopes, resource, expires_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (a_hash, "access", r_hash, client_id, subject, scopes_json, resource, now + ACCESS_TTL),
        )
        self.conn.execute(
            "INSERT INTO oauth_token (token_hash, kind, pair_hash, client_id, subject, scopes, resource, expires_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (r_hash, "refresh", a_hash, client_id, subject, scopes_json, resource, now + REFRESH_TTL),
        )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TTL,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=refresh,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        assert client.client_id is not None and authorization_code.subject is not None
        code_hash = _sha256(authorization_code.code)
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            deleted = self.conn.execute("DELETE FROM oauth_code WHERE code_hash = ?", (code_hash,)).rowcount
            if not deleted:
                self.conn.execute("ROLLBACK")
                raise TokenError(error="invalid_grant", error_description="Authorization code already used or expired.")
            token = self._issue_pair(client.client_id, authorization_code.subject, authorization_code.scopes, authorization_code.resource)
            self.conn.execute("COMMIT")
            return token

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM oauth_token WHERE token_hash = ? AND kind = 'refresh' AND client_id = ?",
                (_sha256(refresh_token), client.client_id),
            ).fetchone()
        if row is None or row["expires_at"] < int(time.time()):
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes"]),
            expires_at=row["expires_at"],
            resource=row["resource"],
            subject=row["subject"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        assert client.client_id is not None and refresh_token.subject is not None
        old_hash = _sha256(refresh_token.token)
        granted = scopes or refresh_token.scopes
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.conn.execute("SELECT pair_hash FROM oauth_token WHERE token_hash = ? AND kind = 'refresh'", (old_hash,)).fetchone()
            if row is None:
                self.conn.execute("ROLLBACK")
                raise TokenError(error="invalid_grant", error_description="Refresh token invalid or already rotated.")
            self.conn.execute("DELETE FROM oauth_token WHERE token_hash IN (?, ?)", (old_hash, row["pair_hash"] or ""))
            self._token_cache.pop(row["pair_hash"] or "", None)
            token = self._issue_pair(client.client_id, refresh_token.subject, granted, refresh_token.resource)
            self.conn.execute("COMMIT")
            return token

    def _load_access_token_db(self, token: str, t_hash: str, now: int) -> AccessToken | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM oauth_token WHERE token_hash = ? AND kind = 'access'",
                (t_hash,),
            ).fetchone()
            if row is None or row["expires_at"] < now:
                return None
            tok = AccessToken(
                token=token,
                client_id=row["client_id"],
                scopes=json.loads(row["scopes"]),
                expires_at=row["expires_at"],
                resource=row["resource"],
                subject=row["subject"],
            )
            if len(self._token_cache) >= 1000:
                self._token_cache.clear()
            self._token_cache[t_hash] = tok
            return tok

    async def load_access_token(self, token: str) -> AccessToken | None:
        t_hash = _sha256(token)
        now = int(time.time())
        with self._lock:
            cached = self._token_cache.get(t_hash)
            if cached is not None:
                if cached.expires_at is not None and cached.expires_at < now:
                    self._token_cache.pop(t_hash, None)
                    return None
                return cached
        return await anyio.to_thread.run_sync(self._load_access_token_db, token, t_hash, now)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        t_hash = _sha256(token.token)
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.conn.execute("SELECT pair_hash FROM oauth_token WHERE token_hash = ?", (t_hash,)).fetchone()
            if row:
                pair = row["pair_hash"] or ""
                self.conn.execute("DELETE FROM oauth_token WHERE token_hash IN (?, ?)", (t_hash, pair))
                self._token_cache.pop(t_hash, None)
                self._token_cache.pop(pair, None)
            self.conn.execute("COMMIT")


def render_login_page(*, req_id: str, csrf: str, public_signup: bool, error: str | None = None,
                      mode: str = "login", username: str = "") -> str:
    err_html = f'<div class="err">{html.escape(error)}</div>' if error else ""
    invite_field = "" if public_signup else (
        '<label>Invite code<input name="invite_code" autocomplete="one-time-code" placeholder="Family & friends code" required></label>'
    )
    signup_hint = "Anyone can create a private household." if public_signup else "Invite-only (family & friends)."
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kitchen Agent — Sign in</title>
<style>
  body{{font-family:system-ui,-apple-system,sans-serif;background:#0f172a;color:#e2e8f0;margin:0;padding:24px;display:flex;justify-content:center;align-items:center;min-height:100vh;box-sizing:border-box}}
  .card{{background:#1e293b;border:1px solid #334155;border-radius:14px;padding:28px;max-width:400px;width:100%;box-shadow:0 12px 32px rgba(0,0,0,.35)}}
  h1{{margin:0 0 6px;font-size:1.35rem}} p.sub{{margin:0 0 18px;color:#94a3b8;font-size:.9rem}}
  .err{{background:#7f1d1d;border:1px solid #ef4444;color:#fecaca;padding:10px 12px;border-radius:8px;margin-bottom:14px;font-size:.9rem}}
  label{{display:block;font-size:.85rem;color:#cbd5e1;margin-bottom:12px}}
  input{{width:100%;box-sizing:border-box;margin-top:4px;padding:10px 12px;border-radius:8px;border:1px solid #475569;background:#0f172a;color:#f8fafc;font-size:.95rem}}
  button{{width:100%;padding:11px;border:0;border-radius:8px;background:#10b981;color:#052e16;font-weight:600;font-size:.95rem;cursor:pointer;margin-top:4px}}
  button:hover{{background:#34d399}}
  hr{{border:0;border-top:1px solid #334155;margin:22px 0}}
  details summary{{cursor:pointer;color:#93c5fd;font-size:.9rem;margin-bottom:12px}}
</style>
</head>
<body>
<div class="card">
  <h1>Kitchen Agent</h1>
  <p class="sub">Sign in to connect your private pantry, recipes &amp; shopping list.</p>
  {err_html}
  <form method="post" action="/login">
    <input type="hidden" name="req" value="{html.escape(req_id)}">
    <input type="hidden" name="csrf" value="{html.escape(csrf)}">
    <input type="hidden" name="action" value="login">
    <label>Household name<input name="username" value="{html.escape(username) if mode == 'login' else ''}" autocomplete="username" required></label>
    <label>Password<input type="password" name="password" autocomplete="current-password" required></label>
    <button type="submit">Sign in &amp; Authorize</button>
  </form>
  <hr>
  <details{" open" if mode == "register" else ""}>
    <summary>New here? Create your household</summary>
    <p class="sub">{signup_hint}</p>
    <form method="post" action="/login">
      <input type="hidden" name="req" value="{html.escape(req_id)}">
      <input type="hidden" name="csrf" value="{html.escape(csrf)}">
      <input type="hidden" name="action" value="register">
      <label>Choose household name<input name="username" value="{html.escape(username) if mode == 'register' else ''}" placeholder="e.g. mueller" autocomplete="username" required></label>
      <label>Choose password (min. 8 chars)<input type="password" name="password" minlength="8" autocomplete="new-password" required></label>
      {invite_field}
      <button type="submit">Create household &amp; Authorize</button>
    </form>
  </details>
</div>
</body>
</html>"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage Kitchen Agent OAuth households and invite codes")
    default_dir = Path(os.environ.get("KITCHEN_TENANTS_DIR", Path.home() / ".local" / "share" / "muskelagent" / "households"))
    parser.add_argument("--tenants-dir", type=Path, default=default_dir)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_inv = sub.add_parser("create-invite", help="Create a new invite code for friends & family")
    p_inv.add_argument("--uses", type=int, default=1, help="Number of times the invite can be used (0 = unlimited)")
    p_inv.add_argument("--note", default=None, help="Optional label, e.g. 'Mama'")

    sub.add_parser("list-users", help="List registered households")

    p_add = sub.add_parser("create-user", help="Pre-create a household account")
    p_add.add_argument("username")
    p_add.add_argument("password")

    p_del = sub.add_parser("delete-user", help="Delete a household account and revoke its tokens")
    p_del.add_argument("username")

    args = parser.parse_args(argv)
    provider = KitchenOAuthProvider(args.tenants_dir / "auth.sqlite3", issuer_url="http://localhost", public_signup=True)
    try:
        if args.cmd == "create-invite":
            code = provider.create_invite(uses=None if args.uses == 0 else args.uses, note=args.note)
            print(code)
        elif args.cmd == "list-users":
            for u in provider.list_users():
                print(f"{u['id']}\t{u['created_at']}")
        elif args.cmd == "create-user":
            house, err = provider.register_user(args.username, args.password)
            if err:
                print(err)
                return 1
            print(f"Created household: {house}")
        elif args.cmd == "delete-user":
            print("Deleted" if provider.delete_user(args.username) else "Not found")
    finally:
        provider.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
