"""End-to-end scenarios over MCP against the real server process."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from harness import CARBONARA, CURRY, FIXTURE, LACHS, MONDAY, OMELETT, PASTA, ROOT, http_kitchen, http_server, items, kitchen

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


def test_allergies_are_enforced_by_the_server(db):
    async def scenario():
        async with kitchen(db) as k:
            await k.call("manage_household", restrictions=[{"kind": "intolerance", "value": "Laktose"}], stores_answered=True)
            await k.call("save_recipe", recipe=PASTA)
            saved = await k.call("save_recipe", recipe=CARBONARA)
            assert any("Haushaltsregeln" in w for w in saved["warnings"])
            auto = await k.call("plan_meals", days=2)
            chosen = {m["recipe"] for m in auto["data"]["meals"]}
            assert "Pasta Carbonara" not in chosen, "auto planning never picks a recipe that breaks a rule"
            forced = await k.call("plan_meals", days=1, meals=[{"recipe": "Pasta Carbonara"}])
            assert forced["data"]["meals"][0]["violations"]
            blocked = await k.fails("confirm_plan", proposal_id=forced["data"]["proposal_id"])
            assert blocked.code == "rule_violation"
            assert blocked.payload["next_actions"][0]["tool"] == "revise_plan"
    run(scenario())


def test_vegetarian_rule_and_dislikes(db):
    async def scenario():
        async with kitchen(db) as k:
            await k.call("manage_household", restrictions=[{"kind": "diet", "value": "vegetarisch"}],
                         preferences=[{"value": "Pilze", "like": False}], stores_answered=True)
            for recipe in (CURRY, PASTA, LACHS):
                await k.call("save_recipe", recipe=recipe)
            plan = await k.call("plan_meals", days=3)
            planned = [m["recipe"] for m in plan["data"]["meals"] if m.get("recipe")]
            assert planned == ["Pasta mit Tomatensoße"], planned
            assert len(plan["data"]["open_slots"]) == 2
    run(scenario())


def test_budget_and_store_limits(db):
    async def scenario():
        async with kitchen(db) as k:
            await k.call("manage_household", stores_answered=True)
            plan = await k.call("plan_meals", days=3, budget_eur=5, meals=[{"recipe": CURRY}, {"recipe": LACHS}, {"recipe": PASTA}])
            assert plan["data"]["totals"]["over_budget_cents"] > 0
            assert any("Budget" in q["question"] for q in plan["ask_user"])
            one = await k.call("revise_plan", proposal_id=plan["data"]["proposal_id"], max_stores=1, budget_eur=60)
            by_date: dict[str, set[str]] = {}
            for trip in one["data"]["shopping"]:
                by_date.setdefault(trip["date"], set()).add(trip["store"])
            assert all(len(stores) == 1 for stores in by_date.values()), by_date
            assert one["data"]["totals"]["over_budget_cents"] == 0
    run(scenario())


def test_offers_flow_into_the_basket(db):
    async def scenario():
        async with kitchen(db) as k:
            await k.call("manage_household", stores_answered=True)
            offers = await k.call("find_offers", query="Hähnchenbrust", sort_by="price")
            assert offers["data"]["offers"], "fixture has chicken offers"
            big = {"name": "Meal-Prep Hähnchen", "servings": 6, "ingredients": ["1500 g Hähnchenbrust", "600 g Reis", "900 g Brokkoli"]}
            plan = await k.call("plan_meals", days=1, servings=6, meals=[{"recipe": big}])
            chicken = items(plan)["Hähnchenbrust"]
            assert chicken["price_source"] == "Angebot", chicken
            assert chicken["offer"]
    run(scenario())


def test_leftovers_are_planned_first(db):
    async def scenario():
        async with kitchen(db) as k:
            await k.call("manage_household", stores_answered=True)
            await k.call("save_recipe", recipe=PASTA)
            cooked = await k.call("record_cooking", recipe="Pasta mit Tomatensoße", servings_cooked=3, servings_eaten=1)
            assert cooked["data"]["leftover_servings"] == 2
            plan = await k.call("plan_meals", start="morgen", days=3)
            meals = plan["data"]["meals"]
            assert meals[0].get("leftover") and meals[1].get("leftover"), meals
            assert meals[2]["recipe"] is None or meals[2]["recipe"] != "Pasta mit Tomatensoße"
    run(scenario())


def test_confirmed_list_matches_the_approved_proposal_after_budget_swaps(db):
    async def scenario():
        async with kitchen(db) as k:
            await k.call("manage_household", stores_answered=True)
            for recipe in (CURRY, LACHS, PASTA, OMELETT):
                await k.call("save_recipe", recipe=recipe)
            draft = await k.call("plan_meals", days=2, budget_eur=6)
            shown = {m["date"]: m["recipe"] for m in draft["data"]["meals"]}
            shown_total = draft["data"]["totals"]["food_cents"]
            await k.call("confirm_plan", proposal_id=draft["data"]["proposal_id"])
            status = await k.call("get_kitchen_status")
            planned = [m["recipe"] for m in status["data"]["upcoming_meals"]]
            assert planned == [r for r in shown.values() if r], (planned, shown)
            trips = (await k.call("get_shopping_list"))["data"]["trips"]
            listed = sum(round(float(t["estimated_total"].replace(" €", "").replace(",", ".")) * 100) for t in trips)
            assert abs(listed - shown_total) <= 2, (listed, shown_total)
    run(scenario())


def test_reconfirming_a_revised_plan_keeps_cooked_skipped_and_moved_meals(db):
    async def monday():
        async with kitchen(db, MONDAY, hour=19) as k:
            await k.call("manage_household", stores_answered=True)
            draft = await k.call("plan_meals", start="heute", days=4,
                                 meals=[{"recipe": PASTA}, {"recipe": CURRY}, {"recipe": LACHS}, {"recipe": OMELETT}])
            await k.call("confirm_plan", proposal_id=draft["data"]["proposal_id"])
            await k.call("record_purchase", rest_of_list_bought=True)
            await k.call("record_cooking")  # Monday: Pasta
            await k.call("skip_meal", date="Mittwoch")  # Lachs skipped
            await k.call("skip_meal", recipe="Spinat-Omelett", move_to="Dienstag")  # swap Tue <-> Thu
            revised = await k.call("revise_plan", servings=2)
            notes = {m["date"]: (m["recipe"], m.get("note")) for m in revised["data"]["meals"]}
            assert notes["2026-07-27"] == ("Pasta mit Tomatensoße", "gekocht")
            assert notes["2026-07-29"][1] == "ausgelassen"
            assert notes["2026-07-28"][0] == "Spinat-Omelett" and notes["2026-07-30"][0] == "Hähnchen-Curry"
            await k.call("confirm_plan", proposal_id=revised["data"]["proposal_id"])
            upcoming = [(m["day"], m["recipe"]) for m in (await k.call("get_kitchen_status"))["data"]["upcoming_meals"]]
            assert [r for _, r in upcoming] == ["Spinat-Omelett", "Hähnchen-Curry"], upcoming
            on_list = items(await k.call("get_shopping_list"))
            assert "Spaghetti" not in on_list and "Lachs" not in on_list, on_list.keys()
    run(monday())


def test_overlapping_plan_keeps_the_earlier_plans_open_shopping(db):
    async def scenario():
        async with kitchen(db) as k:
            await k.call("manage_household", stores_answered=True)
            a = await k.call("plan_meals", days=4, shopping_days=["heute", "Donnerstag"],
                             meals=[{"recipe": CURRY}, {"recipe": PASTA}, {"recipe": LACHS}, {"recipe": OMELETT}])
            await k.call("confirm_plan", proposal_id=a["data"]["proposal_id"])
            b = await k.call("plan_meals", start="Donnerstag", days=2, meals=[{"recipe": CARBONARA}])
            await k.call("confirm_plan", proposal_id=b["data"]["proposal_id"])
            on_list = items(await k.call("get_shopping_list", date="heute"))
            assert {"Hähnchenbrust", "Spaghetti"} <= set(on_list), on_list.keys()
            upcoming = [m["recipe"] for m in (await k.call("get_kitchen_status"))["data"]["upcoming_meals"]]
            assert upcoming[:3] == ["Hähnchen-Curry", "Pasta mit Tomatensoße", "Ofenlachs mit Kartoffeln"], upcoming
    run(scenario())


def test_purchase_matches_spoken_names_against_the_list_and_books_lines_once(db):
    async def scenario():
        async with kitchen(db) as k:
            await k.call("manage_household", stores_answered=True)
            sandwich = {"name": "Käsebrot", "servings": 1, "ingredients": ["100 g Vollkornbrot", "50 g Gouda"]}
            draft = await k.call("plan_meals", days=1, meals=[{"recipe": sandwich}])
            await k.call("confirm_plan", proposal_id=draft["data"]["proposal_id"])
            await k.call("update_shopping_list", add=["1 kg Hähnchenbrust"], date="morgen")
            bought = await k.call("record_purchase", missing=["Käse"], bought=[{"name": "1 kg Hähnchenbrust", "price_eur": 10}])
            assert bought["data"]["missing"] == ["Gouda"]
            chicken = (await k.call("get_pantry", query="Hähnchenbrust"))["data"]["items"]
            assert [c["qty"] for c in chicken] == ["1 kg"], chicken
            spent = (await k.call("get_insights", topic="spending"))["data"]["spending"]["total"]
            assert spent.startswith("1") and float(spent.split()[0].replace(",", ".")) < 15, spent
            note = await k.call("record_purchase", missing=["Feta"], bought=["Milch"])
            assert any("Feta" in w for w in note["warnings"])
    run(scenario())


def test_extractor_skips_empty_cards_and_supports_gzip_and_304(monkeypatch):
    """MuskelMarkt extractor drops empty cards, decompresses gzip, and handles HTTP 304 (0 bytes)."""
    import gzip
    import io
    import urllib.error
    sys.path.insert(0, str(ROOT))
    import muskelmarkt_extractor as ext

    sample_html = (
        '<article class="offer-card"></article>'
        '<article class="offer-card" data-id="1" data-store="Lidl" data-name="Skyr 500g" '
        'data-price="1.49" data-protein="11.0" data-kcal="62">2,98 €/kg 36,9 g Prot./€</article>'
    )
    export = ext.extract_export(sample_html)
    assert export["offer_count"] == 1
    assert export["offers"][0]["name"] == "Skyr 500g"

    # Verify gzip decompression + ETag capture
    gz_bytes = gzip.compress(sample_html.encode("utf-8"))

    class FakeResp(io.BytesIO):
        def __init__(self, data, headers):
            super().__init__(data)
            self.headers = headers
        def __enter__(self): return self
        def __exit__(self, *a): pass

    class FakeHeaders(dict):
        def get_content_charset(self): return "utf-8"

    seen_headers = {}

    def fake_urlopen(req, timeout=30):
        seen_headers.update(dict(req.header_items()))
        if req.get_header("If-none-match") == '"v1"':
            raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", FakeHeaders({"ETag": '"v1"'}), None)
        return FakeResp(gz_bytes, FakeHeaders({"Content-Encoding": "gzip", "ETag": '"v1"'}))

    monkeypatch.setattr(ext, "urlopen", fake_urlopen)
    first = ext.download_conditional(ext.DEFAULT_URL)
    assert "gzip" in seen_headers.get("Accept-encoding", "")
    assert first.bytes_transferred == len(gz_bytes) < len(sample_html.encode("utf-8"))
    assert first.etag == '"v1"' and not first.not_modified
    assert ext.extract_export(first.html)["offer_count"] == 1

    second = ext.download_conditional(ext.DEFAULT_URL, etag=first.etag)
    assert second.not_modified and second.html is None and second.bytes_transferred == 0


def test_offer_matching_restrictions_and_discounts(db):
    """Expanded offer matching, single-piece produce packs, restriction filtering, store prefs, and discount sorting."""
    async def scenario():
        async with kitchen(db, "2026-07-30") as k:
            await k.call("manage_household",
                         members=[{"name": "Alex"}],
                         restrictions=[{"kind": "intolerance", "value": "Laktose"}],
                         stores=[{"name": "Lidl", "stance": "preferred"}, {"name": "Rewe", "stance": "avoid"}])
            # Browsing without query filters out lactose offers and avoided stores
            browsed = await k.call("find_offers", sort_by="discount", limit=20)
            assert browsed["data"]["offers"]
            assert browsed["data"]["filtered_by_restrictions"] > 0
            assert all(o["store"] != "Rewe" for o in browsed["data"]["offers"])
            discounts = [o["discount_pct"] for o in browsed["data"]["offers"] if o.get("discount_pct") is not None]
            assert discounts == sorted(discounts, reverse=True)
            assert any(o.get("preferred_store") for o in browsed["data"]["offers"] if o["store"] == "Lidl")

            # Explicit query for a restricted item still returns it with a restriction_warning
            skyr = await k.call("find_offers", query="Skyr", stores=["Penny"])
            assert skyr["data"]["offers"] and skyr["data"]["offers"][0].get("restriction_warning")

            # Newly matched staples & single-piece produce packs
            for query, expected_ing in [("Pistazien", "Pistazien"), ("Schafkäse", "Feta"), ("Beerenmix", "TK-Beeren"),
                                        ("Patros", "Feta"), ("Avocado", "Avocado")]:
                res = await k.call("find_offers", query=query, respect_restrictions=False)
                matched = [o for o in res["data"]["offers"] if o.get("matches_ingredient") == expected_ing]
                assert matched, f"{query} should match {expected_ing}"
                assert matched[0]["pack"], f"{query} should have a usable pack size"
    run(scenario())


def test_planning_context_savings_and_synergy(db):
    """Status and open-slot plans surface restriction-safe offers & pantry context; plans track savings and share ingredients."""
    async def scenario():
        async with kitchen(db, MONDAY) as k:
            await k.call("manage_household",
                         members=[{"name": "Alex"}],
                         restrictions=[{"kind": "intolerance", "value": "Laktose"}],
                         stores=[{"name": "Lidl", "stance": "preferred"}],
                         nutrition_targets=[{"nutrient": "Protein", "daily_min": 140}])
            await k.call("update_pantry", items=[{"name": "300 g Spinat", "best_before": "2026-07-29"}])

            status = await k.call("get_kitchen_status")
            top = status["data"]["offers"]["top_offers"]
            assert top and all(o["store"] == "Lidl" for o in top)
            assert all(o["ingredient"] not in {"Milch", "Magerquark", "Mozzarella", "Skyr"} for o in top)

            # Empty plan_meals delivers rich planning_context in one call
            draft = await k.call("plan_meals", days=2)
            ctx = draft["data"].get("planning_context")
            assert ctx and ctx["top_offers"] and ctx["pantry_expiring"]
            assert any("Spinat" in e["item"] for e in ctx["pantry_expiring"])
            assert "intolerance: lactose" in ctx["restrictions"]

            # find_recipes also surfaces top_offers when no saved recipes match
            rec_hints = (await k.call("find_recipes", query="Curry"))["data"]["hints"]
            assert rec_hints["top_offers"]

            # Offer savings are computed and surfaced on proposals using deals
            big = {"name": "Lidl-Hähnchenpfanne", "servings": 6,
                   "ingredients": ["1500 g Hähnchenbrust", "1000 g Nudeln", "200 g Spinat"]}
            deal_plan = await k.call("plan_meals", days=1, servings=6, meals=[{"recipe": big}])
            assert deal_plan["data"]["totals"]["offers_used"] >= 2
            assert deal_plan["data"]["totals"].get("offer_savings_cents", 0) > 0
            assert "Spart" in deal_plan["summary"]

            # Auto-planner favors recipes that share ingredients with already-planned meals
            await k.call("save_recipe", recipe={"name": "Kokos-Linsen", "servings": 1,
                                                "ingredients": ["100 g Rote Linsen", "200 ml Kokosmilch", "100 g Reis"]})
            await k.call("save_recipe", recipe={"name": "Kartoffel-Eintopf", "servings": 1,
                                                "ingredients": ["300 g Kartoffeln", "200 g Karotten", "100 g Erbsen TK"]})
            paired = await k.call("plan_meals", days=3, meals=[{"recipe": CURRY}])
            assert "Kokos-Linsen" in [m["recipe"] for m in paired["data"]["meals"]]
            assert "Kartoffel-Eintopf" not in [m["recipe"] for m in paired["data"]["meals"]]
    run(scenario())


def test_pluggable_offer_adapters_offer_nutrition_and_durable_sessions(tmp_path):
    """Multi-source OfferAdapter, shared builtin mapping cache, offer-backed nutrition, composition, and durable sessions."""
    import os
    sys.path.insert(0, str(ROOT))
    from kitchen.offers import AdapterResult, OfferStore
    from kitchen.server import SessionRegistry
    from kitchen.status import Kitchen

    class FakeSecondAdapter:
        name = "partner_feed"

        def fetch(self, *, etag=None, last_modified=None):
            return AdapterResult(
                export={
                    "retrieved_at": "2026-07-27T08:00:00Z",
                    "offers": [{
                        "id": "pf-1",
                        "supermarket": "Lidl",
                        "name": "200g Extra-Protein Tofu",
                        "price": {"current_eur": 1.29, "regular_eur": 1.99},
                        "offer_period": {"starts_at": "2026-07-26T00:00:00Z", "ends_at": "2026-08-02T00:00:00Z"},
                        "nutrition_per_100g": {"kcal": 180.0, "protein_g": 28.0, "carbs_g": 2.0, "fat_g": 7.0},
                        "agent_features": {"categories": ["Vegane Alternativen"]},
                    }],
                },
                etag='"pf-v1"',
                bytes_transferred=200,
            )

    old_today = os.environ.get("KITCHEN_TODAY")
    os.environ["KITCHEN_TODAY"] = MONDAY
    try:
        store = OfferStore(tmp_path / "offers.sqlite3", offers_file=FIXTURE, auto_refresh=False,
                           adapters=[FakeSecondAdapter()])
        store._refresh()
        assert store.last_error is None
        _, all_offers = store.all_offers()
        sources = {o["source"] for o in all_offers}
        assert sources == {"muskelmarkt", "partner_feed"}

        # Shared builtin mapping is computed once and reused across tenants
        stamp1, map1 = store.builtin_mappings()
        stamp2, map2 = store.builtin_mappings()
        assert stamp1 == stamp2 and map1 is map2 and map1["partner_feed:pf-1"] == "tofu"

        # Kitchen is a thin composition facade (not a mixin hierarchy)
        k = Kitchen(tmp_path / "house.sqlite3", offer_store=store)
        try:
            assert Kitchen.__mro__ == (Kitchen, object)
            k.manage_household({"stores": [{"name": "Lidl"}]})
            # Offer-backed nutrition (28g protein/100g vs catalog 13g/100g) flows into meal plan
            plan = k.plan_meals({"days": 1, "meals": [{"recipe": {
                "name": "Tofu-Pfanne", "servings": 1, "ingredients": ["200 g Tofu"]
            }}]})
            assert plan["data"]["meals"][0]["per_serving"]["protein_g"] == 56.0
            assert "Produktangaben aus Angeboten" in plan["data"]["nutrition"]["source"]

            # Joint optimizer prefers lower-cost basket when swapping auto-filled meals under budget
            k.save_recipe(LACHS)
            k.save_recipe(PASTA)
            k.save_recipe(OMELETT)
            tight = k.plan_meals({"days": 2, "budget_eur": 8})
            chosen = {m["recipe"] for m in tight["data"]["meals"]}
            assert "Ofenlachs mit Kartoffeln" not in chosen
        finally:
            k.close()
        store.close()

        # Durable SessionRegistry persists across restarts
        sess_db = tmp_path / "sessions.sqlite3"
        reg1 = SessionRegistry(sess_db)
        reg1.bind("sid-abc", "alice")
        reg1.close()
        reg2 = SessionRegistry(sess_db)
        assert reg2.get("sid-abc") == "alice"
        reg2.delete("sid-abc")
        assert reg2.get("sid-abc") is None
        reg2.close()
    finally:
        if old_today is None:
            os.environ.pop("KITCHEN_TODAY", None)
        else:
            os.environ["KITCHEN_TODAY"] = old_today
