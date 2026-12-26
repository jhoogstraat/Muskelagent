"""End-to-end scenarios over MCP against the real server process."""

from __future__ import annotations

import asyncio
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from harness import FIXTURE, MONDAY, PASTA, ROOT, http_kitchen, http_server

INTENT_TOOLS = {
    "get_kitchen_status", "plan_meals", "revise_plan", "confirm_plan", "get_shopping_list", "update_shopping_list",
    "record_purchase", "record_cooking", "skip_meal", "get_pantry", "update_pantry", "find_recipes", "save_recipe",
    "manage_household", "find_offers", "get_insights", "undo_last_action",
    "get_proactive_digest", "import_recipe", "lookup_product",
}


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "kitchen.sqlite3"


def test_http_transport_requires_token(db):
    with http_server(db, token="s3cret") as base:
        with urllib.request.urlopen(f"{base}/healthz") as response:
            assert json.loads(response.read())["ok"] is True
        request = urllib.request.Request(f"{base}/mcp", data=b"{}", method="POST", headers={"content-type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(request)
        assert denied.value.code == 401

        async def scenario():
            async with http_kitchen(base, "s3cret") as k:
                status = await k.call("get_kitchen_status")
                assert status["data"]["today"] == MONDAY
        run(scenario())


def test_secret_url_works_for_connectors_without_headers(db):
    """ChatGPT/claude.ai connectors cannot send a bearer token; https://host/<token>/mcp with no auth must work."""
    with http_server(db, token="s3cret") as base:
        async def scenario():
            async with http_kitchen(base, None, "/s3cret/mcp") as k:
                assert (await k.call("get_kitchen_status"))["data"]["today"] == MONDAY
        run(scenario())
        for wrong in ("/wrong/mcp", "/s3cretX/mcp", "/mcp"):
            request = urllib.request.Request(f"{base}{wrong}", data=b"{}", method="POST", headers={"content-type": "application/json"})
            with pytest.raises(urllib.error.HTTPError) as denied:
                urllib.request.urlopen(request)
            assert denied.value.code == 401, wrong


def test_multitenancy_isolates_households_and_shares_offers(tmp_path):
    """Multiple households share one server and one offer cache, with strict data and session isolation."""
    import httpx2 as httpx
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    sys.path.insert(0, str(ROOT))
    from harness import Kitchen as KitchenClient
    from kitchen.server import build_http_app, parse_tenants

    token_map = parse_tenants("alice=tok-alice,bob=tok-bob")
    app, manager, _ = build_http_app(
        tenants_dir=tmp_path / "households",
        token_to_house=token_map,
        offers_file=FIXTURE,
        auto_refresh=False,
    )
    assert manager is not None

    async def run_multi():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000") as raw:
            assert (await raw.get("/healthz")).json()["ok"] is True
            assert (await raw.post("/mcp", content=b"{}")).status_code == 401
            assert (await raw.post("/wrong/mcp", content=b"{}")).status_code == 401

        # Alice connects via secret URL (ChatGPT/claude.ai connector style)
        alice_http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000")
        # Bob connects via Authorization: Bearer header
        bob_http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
            headers={"Authorization": "Bearer tok-bob"},
        )
        async with alice_http, bob_http:
            async with Client(streamable_http_client("http://127.0.0.1:8000/tok-alice/mcp", http_client=alice_http)) as ca, \
                       Client(streamable_http_client("http://127.0.0.1:8000/mcp", http_client=bob_http)) as cb:
                alice, bob = KitchenClient(ca), KitchenClient(cb)

                await alice.call("manage_household", members=[{"name": "Alice"}],
                                 restrictions=[{"kind": "diet", "value": "vegan"}], stores=[{"name": "Lidl"}])
                await alice.call("update_pantry", items=[{"name": "500 g Tofu"}])
                await alice.call("save_recipe", recipe=PASTA)

                # Bob must not see Alice's profile, pantry, or recipes
                bob_status = await bob.call("get_kitchen_status")
                assert bob_status["ask_user"] and "Personen" in bob_status["ask_user"][0]["question"]
                assert (await bob.call("get_pantry"))["data"]["items"] == []
                assert (await bob.call("find_recipes"))["data"]["recipes"] == []

                # Bob adds his own data; Alice must not see it
                await bob.call("manage_household", members=[{"name": "Bob"}], stores=[{"name": "Rewe"}])
                await bob.call("update_pantry", items=[{"name": "1 kg Hähnchenbrust"}])
                alice_pantry = {i["name"] for i in (await alice.call("get_pantry"))["data"]["items"]}
                bob_pantry = {i["name"] for i in (await bob.call("get_pantry"))["data"]["items"]}
                assert alice_pantry == {"Tofu"}
                assert bob_pantry == {"Hähnchenbrust"}

                # Both share the same offer cache
                alice_offers = await alice.call("find_offers", query="Hähnchenbrust")
                bob_offers = await bob.call("find_offers", query="Hähnchenbrust")
                assert alice_offers["data"]["total"] > 0
                assert alice_offers["data"]["total"] == bob_offers["data"]["total"]

            # Cross-tenant session hijack must be rejected with 403
            init_body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                         "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "e2e", "version": "1"}}}
            init_resp = await alice_http.post("/tok-alice/mcp", json=init_body,
                                              headers={"Accept": "application/json, text/event-stream"})
            alice_sid = init_resp.headers.get("mcp-session-id")
            assert alice_sid
            hijack = await bob_http.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                                         headers={"mcp-session-id": alice_sid, "Accept": "application/json, text/event-stream"})
            assert hijack.status_code == 403

    # Enter the inner Starlette app lifespan so MCP's StreamableHTTP session manager is running.
    inner_app = app.__closure__[0].cell_contents if app.__closure__ else app

    async def run_with_lifespan():
        async with inner_app.router.lifespan_context(inner_app):
            await run_multi()

    import os
    old_today = os.environ.get("KITCHEN_TODAY")
    os.environ["KITCHEN_TODAY"] = MONDAY
    try:
        run(run_with_lifespan())
    finally:
        if old_today is None:
            os.environ.pop("KITCHEN_TODAY", None)
        else:
            os.environ["KITCHEN_TODAY"] = old_today
        manager.close()

    assert (tmp_path / "households" / "offers.sqlite3").exists()
    assert (tmp_path / "households" / "alice.sqlite3").exists()
    assert (tmp_path / "households" / "bob.sqlite3").exists()


def test_concurrency_lru_eviction_and_cache_immutability(tmp_path, monkeypatch):
    """Verify immutable Catalog cache, TenantManager LRU eviction, and concurrent multi-tenant + offer refresh."""
    import concurrent.futures
    import os
    sys.path.insert(0, str(ROOT))
    import muskelmarkt_extractor as ext
    from kitchen.server import TenantManager

    old_today = os.environ.get("KITCHEN_TODAY")
    os.environ["KITCHEN_TODAY"] = MONDAY
    try:
        tdir = tmp_path / "households"
        # 1. Verify LRU eviction with max_open_tenants=2 and data persistence across reopen
        mgr_lru = TenantManager(tenants_dir=tdir, token_to_house={"t1": "h1", "t2": "h2", "t3": "h3"},
                                offers_file=FIXTURE, auto_refresh=False, max_open_tenants=2)
        try:
            k1 = mgr_lru.get("h1")
            k1.update_pantry([{"name": "4 Eier"}])
            # Catalog cache must be immutable
            egg_id = k1.catalog.candidates("Ei")[0]
            with pytest.raises(TypeError):
                k1.catalog.get(egg_id)["name"] = "corrupted"  # type: ignore[index]
            mgr_lru.get("h2")
            mgr_lru.get("h3")  # evicts h1
            assert set(mgr_lru._kitchens) == {"h2", "h3"}
            reopened = mgr_lru.get("h1")
            assert reopened.get_pantry(query="Ei")["data"]["items"][0]["qty"] == "4 Stück"
        finally:
            mgr_lru.close()

        # 2. Concurrent multi-tenant operations alongside OfferStore._refresh (and hash-match skip)
        sample_html = (
            '<article class="offer-card" data-id="99" data-store="Lidl" data-name="Skyr 500g" '
            'data-price="1.29" data-protein="11.0" data-kcal="62" '
            'data-offer-start="2026-07-26T00:00:00Z" data-offer-end="2026-08-02T00:00:00Z">2,58 €/kg</article>'
        )
        monkeypatch.setattr(ext, "download_conditional",
                            lambda url, etag=None, last_modified=None, timeout=30: ext.FetchResult(
                                html=sample_html, etag='"v2"', bytes_transferred=len(sample_html)))

        mgr = TenantManager(tenants_dir=tmp_path / "conc", token_to_house={f"t{i}": f"house{i}" for i in range(4)},
                            offers_file=FIXTURE, auto_refresh=False)
        try:
            def worker(idx: int) -> str:
                k = mgr.get(f"house{idx}")
                k.manage_household({"members": [{"name": f"User{idx}"}], "stores": [{"name": "Lidl"}]})
                k.update_pantry([{"name": f"{idx + 1} Eier"}])
                k.save_recipe(PASTA)
                draft = k.plan_meals({"days": 3, "meals": [{"recipe": "Pasta mit Tomatensoße"}]})
                k.confirm_plan(draft["data"]["proposal_id"])
                k.find_offers(query="Skyr")
                k.get_kitchen_status()
                return k.get_pantry(query="Ei")["data"]["items"][0]["qty"]

            def refresher() -> None:
                mgr.offer_store._refresh(None, None)
                mgr.offer_store._refresh(None, None)  # second call hits content-hash skip

            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
                futs = [ex.submit(worker, i) for i in range(4)]
                rfut = ex.submit(refresher)
                results = [f.result() for f in futs]
                rfut.result()

            assert results == ["1 Stück", "2 Stück", "3 Stück", "4 Stück"]
            assert mgr.offer_store.last_error is None
            assert mgr.get("house0").find_offers(query="Skyr")["data"]["total"] >= 1
        finally:
            mgr.close()
    finally:
        if old_today is None:
            os.environ.pop("KITCHEN_TODAY", None)
        else:
            os.environ["KITCHEN_TODAY"] = old_today


def test_oauth21_public_and_invite_multitenancy(tmp_path):
    """Full MCP OAuth 2.1 flow: discovery, DCR, PKCE, invite-only signup, isolation, 403 hijack, refresh rotation, revoke."""
    import base64
    import hashlib
    import os
    import re
    from urllib.parse import parse_qs, urlparse

    import httpx2 as httpx
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    sys.path.insert(0, str(ROOT))
    from harness import Kitchen as KitchenClient
    from kitchen.server import build_http_app

    issuer = "http://127.0.0.1:8000"
    app, manager, _ = build_http_app(
        host="127.0.0.1",
        tenants_dir=tmp_path / "households",
        issuer_url=issuer,
        invite_codes=["family-2026"],
        public_signup=False,
        offers_file=FIXTURE,
        auto_refresh=False,
    )
    assert manager is not None and manager.oauth_provider is not None
    one_time_invite = manager.oauth_provider.create_invite(uses=1, note="Bob")

    def pkce_pair() -> tuple[str, str]:
        verifier = "v" * 64
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        return verifier, challenge

    async def oauth_signup(client: httpx.AsyncClient, client_id: str, client_secret: str,
                           username: str, password: str, invite: str, *, include_resource: bool = True) -> dict:
        verifier, challenge = pkce_pair()
        auth_params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "st-123",
            "scope": "kitchen",
        }
        if include_resource:
            auth_params["resource"] = f"{issuer}/mcp"
        auth_resp = await client.get("/authorize", params=auth_params)
        assert auth_resp.status_code == 302
        login_url = auth_resp.headers["location"]
        page = await client.get(login_url)
        assert page.status_code == 200
        assert "form-action" not in page.headers.get("content-security-policy", "").lower()
        req_id = re.search(r'name="req" value="([^"]+)"', page.text).group(1)
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)

        # Wrong invite must be rejected
        bad = await client.post("/login", data={
            "req": req_id, "csrf": csrf, "action": "register",
            "username": username, "password": password, "invite_code": "wrong-code",
        })
        assert bad.status_code == 400 and "Invalid" in bad.text

        # Valid invite succeeds and redirects back with authorization code
        ok = await client.post("/login", data={
            "req": req_id, "csrf": csrf, "action": "register",
            "username": username, "password": password, "invite_code": invite,
        })
        assert ok.status_code == 302
        qs = parse_qs(urlparse(ok.headers["location"]).query)
        assert qs["state"] == ["st-123"]
        code = qs["code"][0]

        tok_data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "client_id": client_id,
            "client_secret": client_secret,
            "code_verifier": verifier,
        }
        if include_resource:
            tok_data["resource"] = f"{issuer}/mcp"
        tok = await client.post("/token", data=tok_data)
        assert tok.status_code == 200, tok.text
        return tok.json()

    inner_app = app.__closure__[0].cell_contents if app.__closure__ else app

    async def scenario():
        async with inner_app.router.lifespan_context(inner_app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=issuer) as http:
                # 1. OAuth discovery & unauthenticated 401
                as_meta = (await http.get("/.well-known/oauth-authorization-server")).json()
                assert as_meta["issuer"] == issuer and as_meta["registration_endpoint"].endswith("/register")
                rs_meta = (await http.get("/.well-known/oauth-protected-resource/mcp")).json()
                assert rs_meta["resource"] == f"{issuer}/mcp"
                unauth = await http.post("/mcp", content=b"{}")
                assert unauth.status_code == 401

                # 2. Dynamic Client Registration (RFC 7591)
                reg = await http.post("/register", json={
                    "client_name": "Claude",
                    "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "client_secret_post",
                })
                assert reg.status_code == 201, reg.text
                cid, csec = reg.json()["client_id"], reg.json()["client_secret"]

                # 3. Alice (with explicit resource) and Bob (without resource, one-time invite) register & authorize
                alice_tok = await oauth_signup(http, cid, csec, "alice", "alice-pass-123", "family-2026", include_resource=True)
                bob_tok = await oauth_signup(http, cid, csec, "bob", "bob-pass-1234", one_time_invite, include_resource=False)

                # Per-IP rate limiting respects CF-Connecting-IP behind Cloudflare Tunnel
                for _ in range(20):
                    await http.post("/login", data={"req": "missing"}, headers={"CF-Connecting-IP": "1.2.3.4"})
                assert (await http.post("/login", data={"req": "missing"}, headers={"CF-Connecting-IP": "1.2.3.4"})).status_code == 429
                assert (await http.post("/login", data={"req": "missing"}, headers={"CF-Connecting-IP": "5.6.7.8"})).status_code == 400

                # One-time invite cannot be reused
                _, reused_err = manager.oauth_provider.register_user("charlie", "charlie-pass", invite_code=one_time_invite)
                assert reused_err is not None

                # 4. Alice and Bob use MCP concurrently with strict tenant isolation + shared offers
                alice_http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=issuer,
                                               headers={"Authorization": f"Bearer {alice_tok['access_token']}"})
                bob_http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=issuer,
                                             headers={"Authorization": f"Bearer {bob_tok['access_token']}"})
                async with alice_http, bob_http:
                    async with Client(streamable_http_client(f"{issuer}/mcp", http_client=alice_http)) as ca, \
                               Client(streamable_http_client(f"{issuer}/mcp", http_client=bob_http)) as cb:
                        alice, bob = KitchenClient(ca), KitchenClient(cb)
                        await alice.call("update_pantry", items=[{"name": "500 g Tofu"}])
                        assert (await bob.call("get_pantry"))["data"]["items"] == []
                        await bob.call("update_pantry", items=[{"name": "1 kg Hähnchenbrust"}])
                        assert {i["name"] for i in (await alice.call("get_pantry"))["data"]["items"]} == {"Tofu"}
                        assert (await alice.call("find_offers", query="Hähnchenbrust"))["data"]["total"] > 0

                    # 5. Cross-user MCP session hijack rejected with 403
                    init_body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                 "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                            "clientInfo": {"name": "e2e", "version": "1"}}}
                    init_resp = await alice_http.post("/mcp", json=init_body,
                                                      headers={"Accept": "application/json, text/event-stream"})
                    alice_sid = init_resp.headers.get("mcp-session-id")
                    assert alice_sid
                    hijack = await bob_http.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                                                 headers={"mcp-session-id": alice_sid,
                                                          "Accept": "application/json, text/event-stream"})
                    assert hijack.status_code == 403

                # 6. Refresh token rotation invalidates old refresh token
                refreshed = await http.post("/token", data={
                    "grant_type": "refresh_token",
                    "refresh_token": alice_tok["refresh_token"],
                    "client_id": cid,
                    "client_secret": csec,
                })
                assert refreshed.status_code == 200, refreshed.text
                new_tok = refreshed.json()
                assert new_tok["access_token"] != alice_tok["access_token"]
                assert new_tok["refresh_token"] != alice_tok["refresh_token"]
                old_reuse = await http.post("/token", data={
                    "grant_type": "refresh_token",
                    "refresh_token": alice_tok["refresh_token"],
                    "client_id": cid,
                    "client_secret": csec,
                })
                assert old_reuse.status_code == 400

                # 7. Token revocation invalidates access token
                rev = await http.post("/revoke", data={
                    "token": new_tok["access_token"],
                    "client_id": cid,
                    "client_secret": csec,
                })
                assert rev.status_code == 200
                denied = await http.post("/mcp", content=b"{}",
                                         headers={"Authorization": f"Bearer {new_tok['access_token']}"})
                assert denied.status_code == 401

    old_today = os.environ.get("KITCHEN_TODAY")
    os.environ["KITCHEN_TODAY"] = MONDAY
    try:
        run(scenario())
    finally:
        if old_today is None:
            os.environ.pop("KITCHEN_TODAY", None)
        else:
            os.environ["KITCHEN_TODAY"] = old_today
        manager.close()

    assert (tmp_path / "households" / "auth.sqlite3").exists()
    assert (tmp_path / "households" / "alice.sqlite3").exists()
    assert (tmp_path / "households" / "bob.sqlite3").exists()
