"""End-to-end scenarios over MCP: each test is a user story, played against the real server process."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import urllib.request
import urllib.error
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


def test_catalogue_of_tools_guides_the_agent(db):
    async def scenario():
        async with kitchen(db) as k:
            tools = (await k.client.list_tools()).tools
            names = {t.name for t in tools}
            assert names == INTENT_TOOLS
            for tool in tools:
                words = len((tool.description or "").split())
                assert 15 <= words <= 150, f"{tool.name}: {words} words"
                assert tool.annotations is not None
            read_only = {t.name for t in tools if t.annotations.read_only_hint}
            assert read_only == {"get_kitchen_status", "get_shopping_list", "get_pantry", "find_recipes", "find_offers", "get_insights", "get_proactive_digest"}
            assert "get_kitchen_status" in (k.client.instructions or "")
            prompts = {p.name for p in (await k.client.list_prompts()).prompts}
            assert {"woche_planen", "einkauf_erfassen"} <= prompts
    run(scenario())


def test_first_contact_asks_onboarding_once(db):
    async def scenario():
        async with kitchen(db) as k:
            status = await k.call("get_kitchen_status")
            assert status["ask_user"] and "Personen" in status["ask_user"][0]["question"]
            assert "guide" in status["data"]
            saved = await k.call("manage_household", members=[{"name": "Josh"}],
                                 restrictions=[{"kind": "intolerance", "value": "Laktose"}],
                                 stores=[{"name": "lidl"}, {"name": "Aldi Nord"}],
                                 nutrition_targets=[{"nutrient": "Protein", "daily_min": 140}])
            assert {s["name"] for s in saved["data"]["stores"]} == {"Lidl", "Aldi Nord"}
            assert saved["data"]["restrictions"][0]["value"] == "lactose"
            again = await k.call("get_kitchen_status")
            assert not any("Personen" in q["question"] for q in again["ask_user"])
    run(scenario())


def test_week_from_plan_to_leftovers(db):
    """Plan → revise → confirm → shop with a missing item → cook with leftovers → skip a day → insights."""
    async def monday():
        async with kitchen(db, MONDAY) as k:
            await k.call("manage_household", members=[{"name": "Josh"}], stores=[{"name": "Lidl"}, {"name": "Aldi Nord"}])
            await k.call("update_pantry", items=[{"name": "6 Eier"}, {"name": "500 g Spinat", "best_before": "2026-07-29"},
                                                 {"name": "Salz"}, {"name": "Olivenöl", "action": "level", "level": "voll"}])
            draft = await k.call("plan_meals", days=3, meals=[{"recipe": CURRY}, {"recipe": OMELETT}])
            proposal = draft["data"]
            assert [m["recipe"] for m in proposal["meals"]][:2] == ["Hähnchen-Curry", "Spinat-Omelett"]
            assert proposal["open_slots"] == [{"date": "2026-07-29", "meal_type": "dinner"}]
            assert draft["next_actions"][0]["tool"] == "revise_plan"  # agent must fill the gap before showing the plan
            shop = items(draft)
            assert "Spinat" not in shop and "Ei" not in shop, "pantry stock must not be bought again"
            assert shop["Paprika"]["buy"].endswith("Stück (lose)")
            revised = await k.call("revise_plan", proposal_id=proposal["proposal_id"],
                                   replace_meals=[{"date": "Mittwoch", "recipe": LACHS}])
            assert revised["data"]["open_slots"] == []
            assert revised["data"]["meals"][0]["recipe"] == "Hähnchen-Curry", "other days stay as they were"
            stale = await k.fails("confirm_plan", proposal_id=proposal["proposal_id"])
            assert stale.code == "stale_proposal"
            confirmed = await k.call("confirm_plan", proposal_id=revised["data"]["proposal_id"])
            assert confirmed["summary"].startswith("Plan bestätigt")
            again = await k.call("confirm_plan", proposal_id=revised["data"]["proposal_id"])
            assert "Gleicher Aufruf" in again["warnings"][0] or "bereits" in again["summary"]

            shopping = await k.call("get_shopping_list")
            on_list = items(shopping)
            assert {"Hähnchenbrust", "Lachs", "Paprika", "Kokosmilch"} <= set(on_list)
            assert on_list["Hähnchenbrust"]["for"], "items say which meal they are for"
            pantry = await k.call("get_pantry", query="Ei")
            assert pantry["data"]["items"][0]["reserved_for_meals"]

            bought = await k.call("record_purchase", missing=["Paprika"], total_eur=31.40)
            assert "Paprika" in bought["data"]["missing"]
            assert bought["ask_user"] and "Hähnchen-Curry" in bought["ask_user"][0]["question"]
            assert (await k.call("get_shopping_list"))["data"]["trips"] == []
            stock = {i["name"] for i in (await k.call("get_pantry"))["data"]["items"]}
            assert {"Hähnchenbrust", "Lachs", "Kokosmilch"} <= stock

    async def tuesday():
        async with kitchen(db, "2026-07-28", hour=19) as k:
            status = await k.call("get_kitchen_status")
            assert any("gestern" in q["question"] for q in status["ask_user"]), "asks about yesterday's planned meal"
            cooked = await k.call("record_cooking", recipe="Hähnchen-Curry", date="gestern", servings_cooked=2, servings_eaten=1)
            assert cooked["data"]["leftover_servings"] == 1
            assert any("Hähnchenbrust" in line for line in cooked["data"]["consumed"])
            pantry = await k.call("get_pantry")
            leftovers = [i for i in pantry["data"]["items"] if i["leftover"]]
            assert leftovers and leftovers[0]["name"] == "Hähnchen-Curry (Reste)"
            chicken = [i for i in pantry["data"]["items"] if i["name"] == "Hähnchenbrust"]
            assert not chicken or chicken[0]["qty"] != "400 g"
            skipped = await k.call("skip_meal", date="Mittwoch", reason="auswärts")
            assert "gestrichen" in skipped["summary"]
            omelett = await k.call("record_cooking")  # tonight's planned meal, no arguments needed
            assert omelett["data"]["recipe"] == "Spinat-Omelett"
            insights = await k.call("get_insights", topic="overview")
            assert insights["data"]["spending"]["total"] == "31,40 €"
            assert insights["data"]["cooking"]["meals"] == 2

    run(monday())
    run(tuesday())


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


def test_ambiguous_words_trigger_a_question_not_a_guess(db):
    async def scenario():
        async with kitchen(db) as k:
            failure = await k.fails("save_recipe", recipe={"name": "Käsebrot", "servings": 1, "ingredients": ["2 Scheiben Brot", "50 g Käse"]})
            assert failure.code == "needs_clarification"
            options = failure.payload["ask_user"][0]["options"]
            assert len(options) >= 3 and all("Brot" not in o for o in options), options
            ok = await k.call("save_recipe", recipe={"name": "Käsebrot", "servings": 1, "ingredients": ["100 g Vollkornbrot", "50 g Gouda"]})
            assert "gespeichert" in ok["summary"]
    run(scenario())


def test_duplicate_calls_and_undo(db):
    async def scenario():
        async with kitchen(db) as k:
            first = await k.call("update_pantry", items=[{"name": "6 Eier"}])
            repeat = await k.call("update_pantry", items=[{"name": "6 Eier"}])
            assert "Gleicher Aufruf" in repeat["warnings"][0]
            eggs = (await k.call("get_pantry", query="Ei"))["data"]["items"]
            assert eggs[0]["qty"] == "6 Stück"
            await k.call("update_pantry", items=[{"name": "Ei", "action": "use", "qty": 2}])
            assert (await k.call("get_pantry", query="Ei"))["data"]["items"][0]["qty"] == "4 Stück"
            undone = await k.call("undo_last_action")
            assert "Rückgängig" in undone["summary"]
            assert (await k.call("get_pantry", query="Ei"))["data"]["items"][0]["qty"] == "6 Stück"
            await k.call("undo_last_action")
            assert (await k.call("get_pantry", query="Ei"))["data"]["items"] == []
            assert first["summary"].startswith("Vorrat aktualisiert")
    run(scenario())


def test_undo_a_confirmed_plan_restores_everything(db):
    async def scenario():
        async with kitchen(db) as k:
            await k.call("manage_household", stores_answered=True)
            draft = await k.call("plan_meals", days=1, meals=[{"recipe": CURRY}])
            await k.call("confirm_plan", proposal_id=draft["data"]["proposal_id"])
            assert (await k.call("get_shopping_list"))["data"]["trips"]
            await k.call("undo_last_action")
            assert (await k.call("get_shopping_list"))["data"]["trips"] == []
            status = await k.call("get_kitchen_status")
            assert status["data"]["pending_proposal"] == draft["data"]["proposal_id"]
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


def test_manual_shopping_list_and_freezing(db):
    async def scenario():
        async with kitchen(db) as k:
            added = await k.call("update_shopping_list", add=["Milch", "2 Packungen Haferflocken"], store="Lidl")
            assert "Milch" in added["summary"]
            lst = items(await k.call("get_shopping_list"))
            assert lst["Haferflocken"]["buy"].startswith("2") and lst["Milch"]["store"] == "Lidl"
            await k.call("update_shopping_list", remove=["Milch"])
            assert "Milch" not in items(await k.call("get_shopping_list"))
            await k.call("record_purchase", bought=["1 kg Hähnchenbrust"], store="Lidl")
            fresh = (await k.call("get_pantry", query="Hähnchenbrust"))["data"]["items"][0]
            await k.call("update_pantry", items=[{"name": "Hähnchenbrust", "action": "move", "location": "Tiefkühler"}])
            frozen = (await k.call("get_pantry", query="Hähnchenbrust"))["data"]["items"][0]
            assert frozen["location"] == "Tiefkühler" and frozen["days_left"] > fresh["days_left"] + 30
            await k.call("update_pantry", items=[{"name": "Joghurt", "qty": 500, "unit": "g", "location": "Kühlschrank"},
                                                 {"name": "Butter", "qty": 250, "unit": "g"}],
                         stocktake_location="Kühlschrank")
            fridge = {i["name"] for i in (await k.call("get_pantry", location="Kühlschrank"))["data"]["items"]}
            assert fridge == {"Joghurt", "Butter"}, fridge
    run(scenario())


def test_move_meal_swaps_days(db):
    async def scenario():
        async with kitchen(db) as k:
            await k.call("manage_household", stores_answered=True)
            draft = await k.call("plan_meals", days=2, meals=[{"recipe": PASTA}, {"recipe": CURRY}])
            await k.call("confirm_plan", proposal_id=draft["data"]["proposal_id"])
            moved = await k.call("skip_meal", recipe="Pasta", move_to="morgen")
            assert "getauscht" in moved["summary"]
            status = await k.call("get_kitchen_status")
            assert status["data"]["upcoming_meals"][0]["recipe"] == "Hähnchen-Curry"
    run(scenario())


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


def test_legacy_command_line_still_starts_the_server(db):
    """The tunnel profile runs `python3 offer_mcp_server.py --offers …` with the system Python."""
    request = "\n".join(json.dumps(m) for m in [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                                       "clientInfo": {"name": "e2e", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]) + "\n"
    import os
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KITCHEN_", "VIRTUAL_ENV", "PYTHON"))}
    env.update({"KITCHEN_DB": str(db), "KITCHEN_NO_REFRESH": "1", "PATH": "/usr/bin:/bin:" + env.get("PATH", "")})
    proc = subprocess.Popen(["python3", str(ROOT / "offer_mcp_server.py"), "--offers", str(FIXTURE)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env, cwd="/")
    try:
        proc.stdin.write(request)
        proc.stdin.flush()  # keep stdin open like a real client until the answer arrives
        reply = None
        for line in proc.stdout:
            message = json.loads(line)
            if message.get("id") == 2:
                reply = message
                break
    finally:
        proc.kill()
        proc.wait(timeout=10)
    assert reply is not None
    assert {t["name"] for t in reply["result"]["tools"]} == INTENT_TOOLS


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


# --- regressions from the code review -------------------------------------------------------------------------------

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


def test_household_edge_cases_do_not_crash(db):
    async def scenario():
        async with kitchen(db) as k:
            await k.call("manage_household", stores=[{"name": "Lidl"}, {"name": "Rewe"}])
            draft = await k.call("plan_meals", days=1, meals=[{"recipe": PASTA}])
            await k.call("confirm_plan", proposal_id=draft["data"]["proposal_id"])
            removed = await k.call("manage_household", stores=[{"name": "Lidl", "remove": True}])
            assert "Lidl" in removed["summary"]
            ambiguous = await k.fails("manage_household", stores=[{"name": "Aldi"}])
            assert ambiguous.code == "needs_clarification"
            added = await k.call("update_pantry", items=[{"name": "200 g Zzyzxpaste", "details": {"storage": "Kühlschrank"}}])
            assert "Kühlschrank" in added["summary"]
            assert (await k.call("get_pantry"))["data"]["items"]
            bad = await k.fails("update_pantry", items=[{"name": "Milch", "best_before": "31.2."}])
            assert bad.code == "validation_error"
            lunch = await k.call("plan_meals", days=3, meals=[{"recipe": PASTA, "date": "Dienstag", "meal_type": "Mittagessen"}])
            types = [(m["date"], m["meal_type"]) for m in lunch["data"]["meals"]]
            assert types.count(("2026-07-28", "lunch")) == 1 and sum(1 for _, t in types if t == "lunch") == 1, types
    run(scenario())


def test_plant_based_products_are_not_mistaken_for_dairy(db):
    async def scenario():
        async with kitchen(db) as k:
            await k.call("manage_household", restrictions=[{"kind": "allergy", "value": "Nüsse"}], stores_answered=True)
            saved = await k.call("save_recipe", recipe={"name": "Porridge", "servings": 1,
                                                        "ingredients": ["60 g Haferflocken", "250 ml Haselnussmilch"]})
            assert any("Haselnussmilch" in w for w in saved["warnings"]), saved["warnings"]
            fixed = await k.call("save_recipe", recipe={"name": "Porridge", "servings": 1, "ingredients": [
                "60 g Haferflocken", {"name": "250 ml Haselnussmilch", "details": {"allergens": ["Nüsse"], "animal": None}}]})
            assert any("Haushaltsregeln" in w for w in fixed["warnings"]), fixed["warnings"]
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


def _household(status_or_pantry):
    return {h["name"]: h for h in status_or_pantry["data"]["household"]}


def _list_lines(shopping):
    return {line["name"]: line for trip in shopping["data"]["trips"] for lines in trip["sections"].values() for line in lines}


def test_household_supplies_restock_themselves(db):
    """Non-food: bought without questions, no best-before, learned rhythm, back on the list when due, 'still have it'."""
    async def day_one():
        async with kitchen(db, MONDAY) as k:
            await k.call("manage_household", members=[{"name": "Josh"}, {"name": "Sam"}], stores=[{"name": "Lidl"}],
                         restrictions=[{"kind": "intolerance", "value": "Laktose"}])
            bought = await k.call("record_purchase", store="Lidl", bought=[
                "Klopapier 8 Rollen", "Spülmittel", "Duschgel", {"name": "Spülmaschinentabs 40 Tabs", "price_eur": 4.99}])
            assert bought["ask_user"] == [] and not any("Menge" in w for w in bought["warnings"]), bought
            assert "1 Packung Toilettenpapier (nicht auf der Liste)" in bought["data"]["bought"]
            pantry = await k.call("get_pantry")
            assert pantry["data"]["items"] == []  # supplies are not food lots: nothing "expires"
            household = _household(pantry)
            assert set(household) == {"Toilettenpapier", "Spülmittel", "Duschgel", "Spülmaschinentabs"}
            assert household["Toilettenpapier"]["status"].startswith("reicht noch")
            assert set(_household(await k.call("get_pantry", query="Klopapier"))) == {"Toilettenpapier"}
            recipe = await k.call("save_recipe", recipe={"name": "Ofengemüse", "servings": 2,
                                                         "ingredients": ["500 g Kartoffeln", "1 Paprika", "Backpapier"]})
            assert any("kein Lebensmittel" in w for w in recipe["warnings"])
            assert (await k.call("get_kitchen_status"))["data"]["restock_due"] == []

    async def four_weeks_later():
        async with kitchen(db, "2026-08-22") as k:
            status = await k.call("get_kitchen_status")
            due = {r["name"] for r in status["data"]["restock_due"]}
            assert {"Toilettenpapier", "Spülmittel", "Duschgel"} <= due and "Spülmaschinentabs" not in due
            assert "nachkaufen" in status["summary"]
            draft = await k.call("plan_meals", days=2, meals=[{"recipe": CURRY}, {"recipe": "Ofengemüse"}])
            confirmed = await k.call("confirm_plan", proposal_id=draft["data"]["proposal_id"])
            assert {"Toilettenpapier (prüfen)", "Spülmittel (prüfen)", "Duschgel (prüfen)"} <= set(confirmed["data"]["restock_added"])
            emptied = await k.call("update_pantry", items=[{"name": "Zahnpasta", "action": "level", "level": "leer"}])
            assert emptied["data"]["added_to_shopping_list"] == ["Zahnpasta"]
            lines = _list_lines(await k.call("get_shopping_list"))
            assert lines["Toilettenpapier"]["check_at_home"] and lines["Toilettenpapier"]["in_total"] is False
            assert "zuletzt vor 4 Wochen" in lines["Toilettenpapier"]["why"]
            assert not lines["Zahnpasta"]["check_at_home"] and lines["Zahnpasta"]["buy"] == "1 Packung"
            await k.call("update_shopping_list", remove=["Duschgel"])  # "hab noch Duschgel"
            assert "Duschgel" not in _list_lines(await k.call("get_shopping_list"))
            purchase = await k.call("record_purchase", store="Lidl", rest_of_list_bought=True, bought=["Klopapier"])
            assert purchase["data"]["still_at_home"] == ["Spülmittel"]
            household = _household(await k.call("get_pantry"))
            assert household["Toilettenpapier"]["interval_source"] == "gelernt"
            assert household["Zahnpasta"]["status"].startswith("reicht noch")
            assert household["Spülmittel"]["status"].startswith("reicht noch")  # asked again later, not now
            assert household["Duschgel"]["status"].startswith("reicht noch")
            assert (await k.call("get_kitchen_status"))["data"]["restock_due"] == []

            await k.call("update_pantry", items=[{"name": "Klopapier", "lasts_days": 21}])
            await k.call("update_pantry", items=[{"name": "Spülmaschinentabs", "track": False}])
            household = _household(await k.call("get_pantry"))
            assert household["Toilettenpapier"]["pack_lasts_days"] == 21 and household["Toilettenpapier"]["interval_source"] == "von dir"
            assert household["Spülmaschinentabs"]["status"] == "wird nicht nachgekauft"
            await k.call("undo_last_action")
            assert _household(await k.call("get_pantry"))["Spülmaschinentabs"]["status"] != "wird nicht nachgekauft"

            unknown = await k.call("update_shopping_list", add=[{"name": "Vogelfutter", "details": {"non_food": True}}])
            assert unknown["ask_user"] == [] and "1 Packung Vogelfutter" in unknown["summary"]

    run(day_one())
    run(four_weeks_later())


def test_database_from_the_previous_version_is_upgraded(db, tmp_path):
    """A version-1 database (before supplies) keeps its data, gains supplies, and undo still covers changed tables."""
    import sqlite3
    sys.path.insert(0, str(ROOT))
    from kitchen.db import SCHEMA, _install_change_triggers
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for table in ("ingredient", "shopping_item", "lot"):
        _install_change_triggers(conn, table)
    conn.execute("INSERT INTO household (id, created_at, updated_at) VALUES (1, 'x', 'x')")
    conn.execute("INSERT INTO current_event (k, event_id) VALUES (1, NULL)")
    conn.execute("INSERT INTO ingredient (id, name, base_unit, allergens, details_known, created_at, updated_at) "
                 "VALUES ('ing_old', 'Klopapier', 'g', '[]', 0, 'x', 'x')")  # an earlier agent created it as 'food'
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()

    async def scenario():
        async with kitchen(db) as k:
            await k.call("update_pantry", items=[{"name": "Klopapier", "action": "level", "level": "leer"}])
            lines = _list_lines(await k.call("get_shopping_list"))
            line = lines.get("Klopapier") or lines.get("Toilettenpapier")
            assert line and line["buy"] == "1 Packung" and line["restock"], lines
            await k.call("undo_last_action")
            assert (await k.call("get_shopping_list"))["data"]["trips"] == []
            assert (await k.call("get_pantry"))["data"]["household"] == []
    run(scenario())
    check = sqlite3.connect(db)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 3
    assert check.execute("SELECT is_supply FROM ingredient WHERE id = 'ing_old'").fetchone()[0] == 1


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


def test_storage_pruning_clears_expired_results_while_keeping_undo(tmp_path):
    """Expired event.result blobs are pruned to save space without breaking undo_last_action."""
    import time
    sys.path.insert(0, str(ROOT))
    from kitchen.db import prune_history
    from kitchen.status import Kitchen

    k = Kitchen(tmp_path / "kitchen.sqlite3", offers_file=FIXTURE, auto_refresh=False)
    try:
        k.update_pantry([{"name": "6 Eier"}])
        # Backdate event timestamp past DEDUP_SECONDS
        k.conn.execute("UPDATE event SET occurred_ts = ?", (time.time() - 600,))
        prune_history(k.conn, dedup_cutoff=time.time() - 120)
        assert k.conn.execute("SELECT result FROM event").fetchone()[0] is None
        undone = k.undo_last_action()
        assert "Rückgängig" in undone["summary"]
        assert k.get_pantry()["data"]["items"] == []
    finally:
        k.close()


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


def test_culinary_substitutes_and_leftover_next_action(db):
    """Missing items get real culinary, restriction-safe substitutes; leftovers suggest a concrete upcoming slot."""
    async def scenario():
        async with kitchen(db, MONDAY, hour=18) as k:
            await k.call("manage_household",
                         restrictions=[{"kind": "intolerance", "value": "Laktose"}],
                         stores=[{"name": "Lidl"}])
            # Add Avocado & Brokkoli to pantry to prove they are NOT suggested for missing Zwiebel
            await k.call("update_pantry", items=[{"name": "2 Avocados"}, {"name": "400 g Brokkoli"}])
            draft = await k.call("plan_meals", days=2, meals=[{"recipe": CURRY}, {"recipe": OMELETT}])
            await k.call("confirm_plan", proposal_id=draft["data"]["proposal_id"])
            bought = await k.call("record_purchase", missing=["Zwiebel"], rest_of_list_bought=True)
            subs = bought["ask_user"][0]["substitutes"]
            assert subs and all("Avocado" not in s and "Brokkoli" not in s for s in subs), subs
            assert any("Zwiebel" in s or "Lauch" in s or "Knoblauch" in s for s in subs), subs

            # Cooking with leftovers suggests replacing the next planned slot concretely
            cooked = await k.call("record_cooking", recipe="Hähnchen-Curry", servings_cooked=2, leftover_servings=1)
            rev_action = next(a for a in cooked["next_actions"] if a["tool"] == "revise_plan")
            assert rev_action.get("args", {}).get("replace_meals")[0]["recipe"] == "Reste"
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
