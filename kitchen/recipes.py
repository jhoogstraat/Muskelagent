"""Recipes: save with normalized ingredients, look up, score against pantry, offers and rules."""

from __future__ import annotations

from typing import Any

from .catalog import norm, unknown_details, violations
from .core import KitchenBase, action, envelope
from .db import KitchenError, jdumps, jloads, new_id, utc_now
from .equipment import infer_equipment, normalize_equipment_list
from .pantry import PantryService
from .units import fmt_qty, parse_item, to_base


class RecipeService:
    def __init__(self, core: KitchenBase, pantry: PantryService) -> None:
        self.core = core
        self.pantry = pantry

    def recipe(self, recipe_id: str) -> dict[str, Any]:
        row = self.core.conn.execute("SELECT * FROM recipe WHERE id = ?", (recipe_id,)).fetchone()
        if row is None:
            raise KitchenError("not_found", "Rezept nicht gefunden.")
        recipe = dict(row)
        recipe["tags"] = jloads(recipe["tags"], [])
        recipe["equipment"] = jloads(recipe.get("equipment"), [])
        recipe["ingredients"] = []
        for ri in self.core.conn.execute("SELECT * FROM recipe_ingredient WHERE recipe_id = ? ORDER BY position", (recipe_id,)):
            ing = self.core.catalog.get(ri["ingredient_id"])
            recipe["ingredients"].append({"ingredient": ing, "qty_per_serving": ri["qty_per_serving"],
                                          "is_optional": bool(ri["is_optional"]), "note": ri["note"]})
        rating = self.core.conn.execute("SELECT avg(rating), count(*) FROM recipe_rating WHERE recipe_id = ?", (recipe_id,)).fetchone()
        recipe["rating"] = round(rating[0], 1) if rating[0] else None
        return recipe

    def recipe_by_name(self, name: str) -> dict[str, Any] | None:
        row = self.core.conn.execute("SELECT id FROM recipe WHERE name = ?", (name.strip(),)).fetchone()
        if row:
            return self.recipe(row["id"])
        key = norm(name)
        matches = [r["id"] for r in self.core.conn.execute("SELECT id, name FROM recipe") if key in norm(r["name"]) or norm(r["name"]) in key]
        if len(matches) == 1:
            return self.recipe(matches[0])
        if len(matches) > 1:
            names = [self.recipe(m)["name"] for m in matches[:6]]
            raise KitchenError("needs_clarification", f"Mehrere Rezepte passen zu „{name}“.", {"candidates": names},
                               ask_user=[{"question": "Welches Rezept ist gemeint?", "options": names}])
        return None

    def recipe_summary(
        self,
        recipe: dict[str, Any],
        servings: float = 1.0,
        offer_nutrition: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        nutrition = {"kcal": 0.0, "protein_g": 0.0, "carbs_g": 0.0, "fat_g": 0.0}
        complete = True
        used_offer_nutrition = False
        for item in recipe["ingredients"]:
            if item["is_optional"]:
                continue
            ing = item["ingredient"]
            o_nutr = offer_nutrition.get(ing["id"]) if offer_nutrition else None
            if o_nutr and o_nutr.get("kcal") is not None:
                used_offer_nutrition = True
            values = self.core.nutrients_for(ing, item["qty_per_serving"], offer_nutrition=o_nutr)
            if values is None:
                complete = False
                continue
            for k in nutrition:
                nutrition[k] += values[k]
        return {
            "name": recipe["name"], "time_min": (recipe["prep_min"] or 0) + (recipe["cook_min"] or 0) or None,
            "tags": recipe["tags"], "equipment": recipe.get("equipment") or [], "rating": recipe["rating"],
            "per_serving": {k: round(v, 1) for k, v in nutrition.items()}, "nutrition_complete": complete,
            "used_offer_nutrition": used_offer_nutrition,
            "ingredients": [f"{fmt_qty(i['qty_per_serving'] * servings, i['ingredient']['base_unit'])} {i['ingredient']['name']}"
                            + (" (optional)" if i["is_optional"] else "") for i in recipe["ingredients"]],
        }

    def recipe_violations(self, recipe: dict[str, Any], restrictions: list[dict[str, Any]] | None = None) -> list[str]:
        restrictions = self.core.restrictions() if restrictions is None else restrictions
        reasons: list[str] = []
        for item in recipe["ingredients"]:
            if not item["is_optional"]:
                reasons += violations(item["ingredient"], restrictions)
        return reasons

    def recipe_unknowns(self, recipe: dict[str, Any], restrictions: list[dict[str, Any]]) -> list[str]:
        return [i["ingredient"]["name"] for i in recipe["ingredients"] if unknown_details(i["ingredient"], restrictions)]

    def recipe_missing_equipment(self, recipe: dict[str, Any], missing_keys: set[str] | None = None) -> list[str]:
        missing = self.core.missing_equipment_keys() if missing_keys is None else missing_keys
        if not missing:
            return []
        return [eq for eq in recipe.get("equipment") or [] if norm(eq) in missing]

    def store_recipe(self, data: dict[str, Any], *, source: str = "agent") -> tuple[dict[str, Any], list[str]]:
        """Create or replace a recipe. `ingredients` are amounts for `servings` portions."""
        name = (data.get("name") or "").strip()
        if not name:
            raise KitchenError("validation_error", "Rezept braucht einen Namen.")
        servings = float(data.get("servings") or 1)
        if servings <= 0:
            raise KitchenError("validation_error", "servings muss größer als 0 sein.")
        ingredients = data.get("ingredients") or []
        if not ingredients:
            raise KitchenError("validation_error", f"Rezept „{name}“ braucht Zutaten mit Mengen.",
                               ask_user=[{"question": f"Welche Zutaten (mit Mengen) braucht „{name}“?"}])
        warnings: list[str] = []
        rows = []
        clarify: list[dict[str, Any]] = []
        for raw in ingredients:
            raw = {"name": raw} if isinstance(raw, str) else dict(raw)
            amount = parse_item(raw["name"], raw.get("qty"), raw.get("unit"))
            try:
                ing = self.core.catalog.resolve(amount.name, kind_hint=amount.kind, details=raw.get("details"))
            except KitchenError as err:
                if err.code == "needs_clarification":
                    clarify.append({"input": raw["name"], "candidates": err.details["candidates"]})
                    continue
                raise
            if ing.get("is_supply"):
                warnings.append(f"{ing['name']} ist kein Lebensmittel und wird nicht als Zutat gespeichert.")
                continue
            if amount.value is None:
                if ing["is_staple"]:
                    qty = 0.0
                else:
                    raise KitchenError("validation_error", f"Menge für „{raw['name']}“ fehlt.",
                                       ask_user=[{"question": f"Wie viel {ing['name']} braucht das Rezept?"}])
            else:
                qty, _ = to_base(amount.value, amount.kind or ing["base_unit"], ing)
            rows.append((ing, qty / servings, bool(raw.get("optional")), raw.get("note")))
        if clarify:
            raise KitchenError("needs_clarification", "Einige Zutaten sind mehrdeutig.", {"ingredients": clarify},
                               ask_user=[{"question": f"Mit „{c['input']}“ gemeint?", "options": c["candidates"]} for c in clarify],
                               next_actions=[action("save_recipe", "Erneut mit eindeutigen Zutatennamen aufrufen")])
        now = utc_now()
        existing = self.core.conn.execute("SELECT id FROM recipe WHERE name = ?", (name,)).fetchone()
        recipe_id = existing["id"] if existing else new_id("rec")
        tags_raw = data.get("tags") or []
        raw_eq = data.get("equipment")
        eq_list = (
            normalize_equipment_list(raw_eq)
            if raw_eq is not None
            else infer_equipment(data.get("instructions"), tags_raw)
        )
        values = (name, data.get("prep_min"), data.get("cook_min"), jdumps([norm(t) for t in tags_raw]),
                  data.get("instructions"), jdumps(eq_list), int(bool(data.get("is_meal_prep"))),
                  float(data.get("cooked_shelf_life_days") or 3), source)
        if existing:
            self.core.conn.execute("UPDATE recipe SET name=?, prep_min=?, cook_min=?, tags=?, instructions=?, equipment=?, is_meal_prep=?, "
                                   "cooked_shelf_life_days=?, source=?, updated_at=? WHERE id=?", values + (now, recipe_id))
            self.core.conn.execute("DELETE FROM recipe_ingredient WHERE recipe_id = ?", (recipe_id,))
        else:
            self.core.conn.execute("INSERT INTO recipe (name, prep_min, cook_min, tags, instructions, equipment, is_meal_prep, cooked_shelf_life_days, "
                                   "source, id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", values + (recipe_id, now, now))
        merged: dict[str, list] = {}
        for ing, qty, optional, note in rows:
            if ing["id"] in merged:
                merged[ing["id"]][1] += qty
            else:
                merged[ing["id"]] = [ing, qty, optional, note]
        for position, (ing, qty, optional, note) in enumerate(merged.values()):
            self.core.conn.execute("INSERT INTO recipe_ingredient (id, recipe_id, ingredient_id, qty_per_serving, is_optional, note, position) "
                                   "VALUES (?,?,?,?,?,?,?)", (new_id("ri"), recipe_id, ing["id"], qty, int(optional), note, position))
        recipe = self.recipe(recipe_id)
        restrictions = self.core.restrictions()
        unknown = self.recipe_unknowns(recipe, restrictions)
        if unknown:
            warnings.append(f"Allergene/Tierprodukt unbekannt für: {', '.join(unknown)}. Bitte mit details.allergens angeben.")
        reasons = self.recipe_violations(recipe, restrictions)
        if reasons:
            warnings.append("Verstößt gegen Haushaltsregeln: " + "; ".join(reasons))
        missing_eq = self.recipe_missing_equipment(recipe)
        if missing_eq:
            warnings.append("Benötigt fehlende Küchenausstattung: " + ", ".join(missing_eq))
        return recipe, warnings

    def save_recipe(self, data: dict[str, Any]) -> dict[str, Any]:
        def run() -> dict[str, Any]:
            recipe, warnings = self.store_recipe(data, source=data.get("source") or "agent")
            info = self.recipe_summary(recipe, float(data.get("servings") or 1))
            info.pop("used_offer_nutrition", None)
            return envelope(f"Rezept „{recipe['name']}“ gespeichert ({len(recipe['ingredients'])} Zutaten).", info,
                            warnings=warnings,
                            next_actions=[action("plan_meals", "Wenn der Nutzer das Gericht einplanen will",
                                                 {"meals": [{"recipe": recipe["name"]}]})])
        return self.core.command("save_recipe", data, run)

    # --- scoring ---------------------------------------------------------------------------------
    def find_recipes(self, query: str | None = None, ingredients: list[str] | None = None, use_expiring: bool = False,
                     max_minutes: int | None = None, limit: int = 8, equipment: list[str] | None = None) -> dict[str, Any]:
        def run() -> dict[str, Any]:
            today = self.core.today()
            stock = self.pantry.stock_map(today)
            restrictions = self.core.restrictions()
            missing_eq_keys = self.core.missing_equipment_keys()
            owned_eq_keys = self.core.owned_equipment_keys()
            wanted_eq = {norm(e) for e in normalize_equipment_list(equipment)}
            wanted = []
            for name in ingredients or []:
                found, _ = self.core.catalog.candidates(name)
                if found:
                    wanted.append(found)
            expiring = {i for i, s in stock.items() if s["bb"] and (s["bb"] - today).days <= 3 and s["qty"] > 0}
            allowed, _ = self.core.allowed_stores()
            offers = {o["ingredient_id"] for o in self.core.offers.active_offers(on=today)
                      if o["ingredient_id"] and (not allowed or o["store"] in allowed)}
            results = []
            for row in self.core.conn.execute("SELECT id FROM recipe"):
                recipe = self.recipe(row["id"])
                rec_eq_keys = {norm(e) for e in recipe.get("equipment") or []}
                if query and norm(query) not in norm(recipe["name"]) and not any(norm(query) in t for t in recipe["tags"]) \
                        and not any(norm(query) in norm(i["ingredient"]["name"]) for i in recipe["ingredients"]) \
                        and not any(norm(query) in e for e in rec_eq_keys):
                    continue
                if wanted_eq and not (wanted_eq & rec_eq_keys):
                    continue
                if self.recipe_missing_equipment(recipe, missing_eq_keys):
                    continue
                total = (recipe["prep_min"] or 0) + (recipe["cook_min"] or 0)
                if max_minutes and total and total > max_minutes:
                    continue
                ids = {i["ingredient"]["id"] for i in recipe["ingredients"] if not i["is_optional"]}
                if wanted and not set(wanted) & ids:
                    continue
                if self.recipe_violations(recipe, restrictions):
                    continue
                have = [i["ingredient"]["name"] for i in recipe["ingredients"]
                        if not i["is_optional"] and (stock.get(i["ingredient"]["id"], {}).get("qty", 0) > 0 or stock.get(i["ingredient"]["id"], {}).get("staple"))]
                uses_expiring = [i["ingredient"]["name"] for i in recipe["ingredients"] if i["ingredient"]["id"] in expiring]
                if use_expiring and not uses_expiring:
                    continue
                score = 3 * len(uses_expiring) + 2 * len(set(wanted) & ids) + len(have) / max(1, len(ids)) + (recipe["rating"] or 3) / 5 \
                    + 0.5 * len(ids & offers) + (0.4 if rec_eq_keys & owned_eq_keys else 0.0)
                info = self.recipe_summary(recipe, self.core.servings_default())
                info.pop("used_offer_nutrition", None)
                info.update({"have_at_home": have, "missing": [i["ingredient"]["name"] for i in recipe["ingredients"]
                                                              if not i["is_optional"] and i["ingredient"]["name"] not in have],
                             "uses_expiring": uses_expiring, "on_offer": [i["ingredient"]["name"] for i in recipe["ingredients"] if i["ingredient"]["id"] in offers]})
                results.append((score, recipe["name"], info))
            results.sort(key=lambda r: (-r[0], r[1]))
            found_recipes = [r[2] for r in results[:limit]]
            expiring_names = sorted(self.core.catalog.get(i)["name"] for i in expiring)
            available_names = sorted(
                f"{fmt_qty(s['qty'], self.core.catalog.get(i)['base_unit'])} {self.core.catalog.get(i)['name']}"
                for i, s in stock.items() if s["qty"] > 0 and i not in expiring
            )[:12]
            hints = {
                "expiring_soon": expiring_names,
                "pantry_available": available_names,
                "top_offers": self.core.offer_highlights(today, limit=8),
                "restrictions": [f"{r['kind']}: {r['value']}" for r in restrictions],
                "dislikes": [p["value"] for p in self.core.preferences() if p["weight"] < 0],
                "equipment": self.core.equipment_summary(),
            }
            if found_recipes:
                summary = f"{len(found_recipes)} passende gespeicherte Rezepte"
                next_actions = [action("plan_meals", "Gewähltes Rezept einplanen", {"meals": [{"recipe": found_recipes[0]["name"]}]}),
                                action("save_recipe", "Wenn du ein neues Rezept vorschlägst und der Nutzer es behalten will")]
            else:
                summary = "Keine gespeicherten Rezepte passen. Schlag selbst 2–3 Gerichte vor (Regeln in data.hints beachten)."
                next_actions = [action("save_recipe", "Gefällt dem Nutzer ein Vorschlag: mit Zutaten und Mengen speichern"),
                                action("plan_meals", "Oder direkt einplanen: meals=[{recipe:{name, servings, ingredients}}]")]
            return envelope(summary, {"recipes": found_recipes, "hints": hints}, next_actions=next_actions,
                            display_hint="Kurz: Name, Zeit, was fehlt; bald Ablaufendes betonen")
        return self.core.read(run)
