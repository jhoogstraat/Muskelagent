"""End-to-end & service tests for proactive digest, MCP resources, recipe URL import, OpenFoodFacts, and batch-cooking."""

from __future__ import annotations

import asyncio
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from harness import CURRY, FIXTURE, LACHS, MONDAY, OMELETT, PASTA, ROOT, http_server, kitchen

sys.path.insert(0, str(ROOT))

from kitchen.db import KitchenError
from kitchen.openfoodfacts import OpenFoodFactsService
from kitchen.recipe_import import extract_recipe_from_html
from kitchen.status import Kitchen

TUESDAY = "2026-07-28"
WEDNESDAY = "2026-07-29"
THURSDAY = "2026-07-30"
FRIDAY = "2026-07-31"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "kitchen.sqlite3"


# --- 1. MCP Resources -----------------------------------------------------------------------
def test_mcp_resources_expose_live_kitchen_context(db):
    """MCP clients can list and read live JSON resources without calling tools."""
    async def scenario():
        async with kitchen(db, day=MONDAY) as k:
            res_list = await k.client.list_resources()
            uris = {str(r.uri) for r in res_list.resources}
            assert {
                "kitchen://status",
                "kitchen://shopping-list",
                "kitchen://pantry/expiring",
                "kitchen://plan/current",
                "kitchen://digest",
            } <= uris

            # Seed expiring item, shopping item, and a confirmed meal plan
            await k.call("update_pantry", items=[{"name": "400 g Hähnchenbrust", "action": "add", "best_before": TUESDAY}])
            await k.call("update_shopping_list", add=["1 l Milch"])
            await k.call("save_recipe", recipe=CURRY)
            plan = await k.call("plan_meals", days=2, start=MONDAY, meals=[{"recipe": CURRY["name"], "date": MONDAY}])
            await k.call("confirm_plan", proposal_id=plan["data"]["proposal_id"])

            for uri in ("kitchen://status", "kitchen://shopping-list", "kitchen://pantry/expiring",
                        "kitchen://plan/current", "kitchen://digest"):
                read_res = await k.client.read_resource(uri)
                assert read_res.contents
                payload = json.loads(read_res.contents[0].text)
                assert "summary" in payload and "data" in payload and "today" in payload

            exp = json.loads((await k.client.read_resource("kitchen://pantry/expiring")).contents[0].text)
            assert any("Hähnchenbrust" in item["name"] for item in exp["data"]["items"])

            plan_res = json.loads((await k.client.read_resource("kitchen://plan/current")).contents[0].text)
            assert plan_res["data"]["plan"]["status"] == "confirmed"
            assert any(m["recipe"] == CURRY["name"] for m in plan_res["data"]["meals"])

    run(scenario())


# --- 2. Proactive Digest (MCP tool + HTTP /digest endpoint) ---------------------------------
def test_proactive_digest_covers_expiry_thaw_dinner_restock_and_offers(db):
    """Proactive digest produces structured alerts and a Telegram/HA-ready message."""
    async def scenario():
        async with kitchen(db, day=MONDAY) as k:
            await k.call("manage_household",
                         members=[{"name": "Josh"}],
                         nutrition_targets=[{"nutrient": "Protein", "daily_min": 150}],
                         stores=[{"name": "Lidl"}])
            await k.call("save_recipe", recipe=CURRY)
            await k.call("save_recipe", recipe=LACHS)

            # Expiring raw item (expires tomorrow), frozen item for tomorrow's meal
            await k.call("update_pantry", items=[
                {"name": "300 g Spinat", "action": "add", "best_before": TUESDAY, "location": "Kühlschrank"},
                {"name": "500 g Hähnchenbrust", "action": "add", "location": "Tiefkühler"},
            ])
            plan = await k.call("plan_meals", days=2, start=MONDAY, meals=[
                {"recipe": LACHS["name"], "date": MONDAY},
                {"recipe": CURRY["name"], "date": TUESDAY},
            ])
            await k.call("confirm_plan", proposal_id=plan["data"]["proposal_id"])
            # Mark a staple empty (or supply empty after plan confirmation) so restock nudge fires
            await k.call("update_pantry", items=[{"name": "Olivenöl", "action": "level", "level": "leer"}])

            digest = await k.call("get_proactive_digest", expiry_days=2, include_offers=True, offer_limit=5)
            data = digest["data"]
            assert data["has_alerts"] is True
            assert data["priority"] in ("medium", "high")
            kinds = {a["kind"] for a in data["alerts"]}
            assert {"expiry", "meal_today", "thaw", "restock"} <= kinds

            # Verify thaw alert specifically flags frozen Hähnchenbrust for tomorrow's Curry
            thaw = [a for a in data["alerts"] if a["kind"] == "thaw"]
            assert any("Hähnchenbrust" in a["detail"] and CURRY["name"] in a["detail"] for a in thaw), thaw

            # Verify Telegram-ready message contains all key sections
            msg = data["message"]
            assert "Bald fällig" in msg
            assert "Auftauen" in msg
            assert "Heute geplant" in msg
            assert "Nachkaufen" in msg

    run(scenario())


def test_proactive_digest_http_endpoint_with_auth(db):
    """GET /digest and /api/digest work with static Bearer token and reject unauthenticated requests."""
    token = "pi1-cron-secret-token"
    with http_server(db, token=token, day=MONDAY) as base:
        # Unauthenticated must be rejected
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"{base}/digest", timeout=5)
        assert exc.value.code == 401

        # Bearer token succeeds on both /digest and /api/digest
        for path in ("/digest", "/api/digest?expiry_days=3&include_offers=1"):
            req = urllib.request.Request(f"{base}{path}", headers={"Authorization": f"Bearer {token}"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                body = json.loads(resp.read().decode("utf-8"))
                assert "summary" in body and "data" in body
                assert "alerts" in body["data"] and "message" in body["data"]

        # Secret URL prefix also works for simple cron curls
        with urllib.request.urlopen(f"{base}/{token}/digest", timeout=5) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode("utf-8"))
            assert "message" in body["data"]


# --- 3. Schema.org JSON-LD Recipe Import ----------------------------------------------------
SAMPLE_CHEFKOCH_HTML = """<!doctype html>
<html lang="de">
<head>
<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@graph": [
    {"@type": "WebPage", "name": "Ignored"},
    {
      "@type": "Recipe",
      "name": "High-Protein Skyr Bowl &amp; Beeren",
      "recipeYield": "2 Portionen",
      "prepTime": "PT10M",
      "cookTime": "PT5M",
      "recipeCategory": "Frühstück",
      "keywords": "protein, schnell, meal-prep",
      "recipeIngredient": [
        "500 g Skyr",
        "100 g Haferflocken",
        "½ Banane"
      ],
      "recipeInstructions": [
        {"@type": "HowToStep", "text": "Skyr in eine Schüssel geben."},
        {"@type": "HowToStep", "text": "Haferflocken und Banane toppen."}
      ],
      "nutrition": {
        "@type": "NutritionInformation",
        "calories": "380 kcal",
        "proteinContent": "34 g",
        "carbohydrateContent": "42 g",
        "fatContent": "4 g"
      }
    }
  ]
}
</script>
</head>
<body>Recipe page</body>
</html>"""


def test_recipe_import_jsonld_extract_and_save(db):
    """Schema.org JSON-LD (including @graph, ISO durations, unicode fractions, nutrition) imports cleanly."""
    extracted = extract_recipe_from_html(SAMPLE_CHEFKOCH_HTML, source_url="https://example.com/skyr-bowl")
    assert extracted["schema"] == "kitchen.recipe.v1"
    assert extracted["name"] == "High-Protein Skyr Bowl & Beeren"
    assert extracted["servings"] == 2.0
    assert extracted["prep_min"] == 10
    assert extracted["cook_min"] == 5
    assert extracted["ingredients"] == ["500 g Skyr", "100 g Haferflocken", "0.5 Banane"]
    assert extracted["nutrition_from_source"] == {"kcal": 380.0, "protein_g": 34.0, "carbs_g": 42.0, "fat_g": 4.0}
    assert "Skyr in eine Schüssel geben." in (extracted["instructions"] or "")

    # Test via MCP tool using html_or_jsonld (no network needed)
    async def scenario():
        async with kitchen(db, day=MONDAY) as k:
            preview = await k.call("import_recipe", html_or_jsonld=SAMPLE_CHEFKOCH_HTML, save=False)
            assert preview["data"]["saved"] is False
            assert preview["data"]["extracted"]["name"] == "High-Protein Skyr Bowl & Beeren"

            saved = await k.call("import_recipe", html_or_jsonld=SAMPLE_CHEFKOCH_HTML, save=True)
            assert saved["data"]["saved"] is True
            assert saved["data"]["recipe"]["name"] == "High-Protein Skyr Bowl & Beeren"

            found = await k.call("find_recipes", query="Skyr Bowl")
            assert len(found["data"]["recipes"]) == 1

            # Undo removes the imported recipe
            await k.call("undo_last_action")
            found_after = await k.call("find_recipes", query="Skyr Bowl")
            assert found_after["data"]["recipes"] == []

    run(scenario())


def test_recipe_import_blocks_ssrf_local_urls(db):
    """URL fetcher refuses localhost / loopback / private IP targets."""
    k = Kitchen(db, offers_file=FIXTURE, auto_refresh=False)
    try:
        for bad_url in ("http://127.0.0.1:8000/secret", "http://localhost/admin", "file:///etc/passwd"):
            with pytest.raises(KitchenError) as exc:
                k.import_recipe(url=bad_url)
            assert exc.value.code == "validation_error"
    finally:
        k.close()


# --- 4. OpenFoodFacts Barcode & Product Lookup ----------------------------------------------
def test_openfoodfacts_barcode_search_and_catalog_save(db):
    """OpenFoodFacts lookup parses exact macros, pack size, allergens, and can enrich the catalog."""
    mock_barcode_resp = {
        "status": 1,
        "product": {
            "code": "4311501641234",
            "product_name_de": "Edeka High Protein Skyr Natur",
            "brands": "Gut & Günstig",
            "quantity": "450 g",
            "product_quantity": 450,
            "product_quantity_unit": "g",
            "nutriscore_grade": "a",
            "allergens_tags": ["en:milk"],
            "nutriments": {
                "energy-kcal_100g": 62,
                "proteins_100g": 11.0,
                "carbohydrates_100g": 4.0,
                "fat_100g": 0.2,
            },
        },
    }
    mock_search_resp = {
        "products": [mock_barcode_resp["product"]],
    }

    def fake_fetch(url: str) -> dict:
        if "/api/v2/product/4311501641234.json" in url:
            return mock_barcode_resp
        if "search_terms=" in url:
            return mock_search_resp
        return {"status": 0}

    k = Kitchen(db, offers_file=FIXTURE, auto_refresh=False)
    try:
        off = OpenFoodFactsService(k.core, fetcher=fake_fetch)

        # Barcode lookup without saving
        res = off.lookup_product(barcode="4311501641234", save_to_catalog=False)
        prod = res["data"]["product"]
        assert prod["schema"] == "kitchen.product.v1"
        assert prod["name"] == "Edeka High Protein Skyr Natur"
        assert prod["pack_qty"] == 450.0
        assert prod["base_unit"] == "g"
        assert prod["per_100g"] == {"kcal": 62.0, "protein_g": 11.0, "carbs_g": 4.0, "fat_g": 0.2}
        assert prod["allergens"] == ["milk"]
        assert prod["nutriscore"] == "a"
        assert res["data"]["saved_to_catalog"] is None

        # Text search lookup + save to catalog (matches built-in 'Skyr' and updates it with exact OpenFoodFacts data)
        saved = off.lookup_product(query="High Protein Skyr", save_to_catalog=True, ingredient_name="Edeka Protein Skyr")
        cat = saved["data"]["saved_to_catalog"]
        assert cat is not None
        assert cat["name"] == "Skyr"
        assert cat["pack_qty"] == 450.0
        assert cat["protein_g"] == 11.0
        assert cat["nutrient_source"] == "openfoodfacts"

        # Undo restores previous catalog nutrient_source
        k.undo_last_action()
        skyr_id = k.catalog.candidates("Skyr")[0]
        assert skyr_id is not None
        assert k.catalog.get(skyr_id)["nutrient_source"] != "openfoodfacts"
    finally:
        k.close()


# --- 5. Batch-Cooking / Meal-Prep Mode + Per-Meal Macro Budgets -----------------------------
def test_batch_cooking_sunday_prep_for_mon_to_thu_lunches(db):
    """Cook 4 portions on Monday for Tue–Fri lunches: no double-counting ingredients, auto-linked prep lot on cook."""
    async def scenario():
        async with kitchen(db, day=MONDAY) as k:
            await k.call("manage_household", members=[{"name": "Josh"}], stores=[{"name": "Lidl"}])
            await k.call("save_recipe", recipe=CURRY)

            # Plan: cook 4 portions on Monday (prep-only) for Tue, Wed, Thu, Fri lunches (1 portion each)
            proposal = await k.call(
                "plan_meals",
                days=5,
                start=MONDAY,
                meal_types=["Mittagessen"],
                batch_cooking=[{
                    "recipe": CURRY["name"],
                    "cook_date": MONDAY,
                    "eat_dates": [TUESDAY, WEDNESDAY, THURSDAY, FRIDAY],
                    "eat_meal_type": "Mittagessen",
                    "servings_per_meal": 1,
                }],
            )
            data = proposal["data"]
            meals = data["meals"]

            cook_slots = [m for m in meals if m.get("batch_role") == "cook"]
            eat_slots = [m for m in meals if m.get("batch_role") == "eat"]
            assert len(cook_slots) == 1
            assert len(eat_slots) == 4
            assert cook_slots[0]["prep_only"] is True
            assert cook_slots[0]["batch_servings"] == 4.0
            assert all(e["batch_id"] == cook_slots[0]["batch_id"] for e in eat_slots)

            # Shelf-life warning should appear for day +4 (Curry default cooked_shelf_life_days = 3)
            assert any("einfrieren" in w for w in proposal["warnings"]), proposal["warnings"]

            # Shopping list must need 4 portions total of Hähnchenbrust (CURRY has 400g / 2 servings = 200g/serving -> 800g for 4!)
            all_items = [i for trip in data["shopping"] for i in trip["items"]]
            chicken = next(i for i in all_items if "Hähnchenbrust" in i["name"])
            assert chicken["need"] == "800 g", chicken  # NOT 1600 g!

            # Confirm plan, buy groceries, then cook the Monday batch
            await k.call("confirm_plan", proposal_id=data["proposal_id"])
            await k.call("record_purchase", rest_of_list_bought=True)
            cooked = await k.call("record_cooking", recipe=CURRY["name"], date=MONDAY, meal_type="Mittagessen")
            assert "vorgekocht" in cooked["summary"]
            assert cooked["data"]["leftover_servings"] == 4.0

            # Prepared Meal-Prep lot exists with 4 portions
            status1 = await k.call("get_kitchen_status")
            prep_lots = [l for l in status1["data"]["leftovers"] if "Meal-Prep" in l["name"]]
            assert len(prep_lots) == 1 and prep_lots[0]["portions"] == 4.0

            # Eating Tuesday's lunch consumes 1 portion from the Meal-Prep lot (leaving 3)
            ate = await k.call("record_cooking", date=TUESDAY, meal_type="Mittagessen")
            assert "gegessen" in ate["summary"]
            status2 = await k.call("get_kitchen_status")
            prep_lots2 = [l for l in status2["data"]["leftovers"] if "Meal-Prep" in l["name"]]
            assert len(prep_lots2) == 1 and prep_lots2[0]["portions"] == 3.0

    run(scenario())


def test_per_meal_macro_budgets_guide_autofill_and_flag_mismatches(db):
    """Per-meal macro budgets steer auto-fill toward matching recipes and warn on violations."""
    async def scenario():
        async with kitchen(db, day=MONDAY) as k:
            await k.call("manage_household", members=[{"name": "Josh"}], stores=[{"name": "Lidl"}])
            await k.call("save_recipe", recipe=CURRY)    # high protein (~50g/serving)
            await k.call("save_recipe", recipe=PASTA)    # lower protein (~12g/serving)
            await k.call("save_recipe", recipe=OMELETT)  # moderate protein

            # Explicit low-protein meal against a high-protein lunch budget triggers a clear warning
            plan = await k.call(
                "plan_meals",
                days=2,
                start=MONDAY,
                meal_types=["Mittagessen"],
                meals=[{"recipe": PASTA["name"], "date": MONDAY, "meal_type": "Mittagessen"}],
                meal_macro_budgets={"Mittagessen": {"min_protein_g": 40, "max_kcal": 1000}},
            )
            mon = next(m for m in plan["data"]["meals"] if m["date"] == MONDAY)
            tue = next(m for m in plan["data"]["meals"] if m["date"] == TUESDAY)
            assert mon["macro_budget"]["status"] == "mismatch"
            assert any("Makro-Budget verfehlt" in w for w in plan["warnings"])
            # Auto-fill on Tuesday should pick high-protein CURRY to meet the >= 40g protein lunch budget
            assert tue["recipe"] == CURRY["name"]
            assert tue["macro_budget"]["status"] == "ok"

    run(scenario())


# --- 6. Kitchen Equipment (Cookware & Appliances) -------------------------------------------
def test_kitchen_equipment_management_inference_filtering_and_planning(db):
    """Household cookware/appliances normalize aliases, infer recipe gear, filter search, and guide planning."""
    async def scenario():
        async with kitchen(db, day=MONDAY) as k:
            # Register owned gear (with aliases, qty, note) + explicitly missing gear (have=False)
            hh = await k.call(
                "manage_household",
                members=[{"name": "Josh"}],
                stores=[{"name": "Lidl"}],
                equipment=[
                    {"name": "Heißluftfritteuse", "note": "5,5 L"},
                    {"name": "Topf", "qty": 2},
                    {"name": "Bratpfanne", "note": "28 cm"},
                    {"name": "Ofen", "have": False},
                ],
            )
            eq = hh["data"]["equipment"]
            owned_names = {item["name"] for item in eq["owned"]}
            missing_names = {item["name"] for item in eq["missing"]}
            assert owned_names == {"Airfryer", "Topf", "Pfanne"}
            assert missing_names == {"Backofen"}
            pot = next(i for i in eq["owned"] if i["name"] == "Topf")
            assert pot["qty"] == 2

            # Undo reverts equipment changes cleanly
            await k.call("undo_last_action")
            hh_empty = await k.call("manage_household")
            assert hh_empty["data"]["equipment"] == {"owned": [], "missing": []}

            # Re-apply equipment
            await k.call(
                "manage_household",
                members=[{"name": "Josh"}],
                stores=[{"name": "Lidl"}],
                equipment=[
                    {"name": "Airfryer"},
                    {"name": "Pfanne", "note": "28 cm"},
                    {"name": "Backofen", "have": False},
                ],
            )

            # Save an oven recipe (equipment auto-inferred from German instructions -> triggers missing-equipment warning)
            oven_recipe = {
                "name": "Ofen-Auflauf",
                "servings": 2,
                "ingredients": ["300 g Kartoffeln", "200 g Brokkoli", "100 g Gouda"],
                "instructions": "Alles in eine Auflaufform geben und bei 200 °C im Backofen 25 Min backen.",
            }
            saved_oven = await k.call("save_recipe", recipe=oven_recipe)
            assert "Backofen" in saved_oven["data"]["equipment"]
            assert "Auflaufform" in saved_oven["data"]["equipment"]
            assert any("Backofen" in w for w in saved_oven["warnings"]), saved_oven["warnings"]

            # Save an Airfryer recipe (explicit equipment)
            airfryer_recipe = {
                "name": "Airfryer-Hähnchen",
                "servings": 2,
                "ingredients": ["400 g Hähnchenbrust", "200 g Brokkoli", "1 EL Olivenöl"],
                "equipment": ["Heißluftfritteuse"],
            }
            saved_af = await k.call("save_recipe", recipe=airfryer_recipe)
            assert saved_af["data"]["equipment"] == ["Airfryer"]

            # find_recipes hides oven recipe (missing Backofen), supports equipment filter, and surfaces equipment in hints
            all_found = await k.call("find_recipes")
            assert [r["name"] for r in all_found["data"]["recipes"]] == ["Airfryer-Hähnchen"]
            assert any(i["name"] == "Airfryer" for i in all_found["data"]["hints"]["equipment"]["owned"])
            assert any(i["name"] == "Backofen" for i in all_found["data"]["hints"]["equipment"]["missing"])

            af_found = await k.call("find_recipes", equipment=["Heißluftfritteuse"])
            assert [r["name"] for r in af_found["data"]["recipes"]] == ["Airfryer-Hähnchen"]

            # plan_meals: auto-fill skips oven recipe; explicitly requesting oven recipe warns about missing Backofen
            plan = await k.call(
                "plan_meals",
                days=2,
                start=MONDAY,
                meals=[{"recipe": "Ofen-Auflauf", "date": MONDAY}],
            )
            mon = next(m for m in plan["data"]["meals"] if m["date"] == MONDAY)
            tue = next(m for m in plan["data"]["meals"] if m["date"] == TUESDAY)
            assert mon["missing_equipment"] == ["Backofen"]
            assert any("Backofen" in w for w in plan["warnings"])
            assert tue["recipe"] == "Airfryer-Hähnchen"

    run(scenario())
