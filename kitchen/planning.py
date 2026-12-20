"""Meal planning: draft proposals, net requirements per shopping date, joint plan+basket optimization, confirmation."""

from __future__ import annotations

import copy
import datetime as dt
from collections import defaultdict
from typing import Any, Mapping

from .catalog import norm
from .core import KitchenBase, MEAL_LABEL, MEAL_SHARE, action, envelope
from .db import KitchenError, jdumps, jloads, new_id, utc_now
from .optimizer import ANY, Need, optimize
from .pantry import PantryService
from .recipes import RecipeService
from .shopping import ShoppingService
from .units import eur, fmt_qty

MEAL_ORDER = {"breakfast": 0, "lunch": 1, "snack": 2, "dinner": 3}
SKIP_WORDS = {"none", "nichts", "auswärts", "auswaerts", "frei", "skip", "kein", "keins", "-"}
LEFTOVER_WORDS = {"reste", "rest", "leftovers", "leftover", "resteessen"}
AUTO_WORDS = {"auto", "automatisch", "egal", "vorschlag", "irgendwas"}


def _d(value: str | dt.date) -> dt.date:
    return value if isinstance(value, dt.date) else dt.date.fromisoformat(value)


class PlanningService:
    def __init__(self, core: KitchenBase, pantry: PantryService, recipes: RecipeService, shopping: ShoppingService) -> None:
        self.core = core
        self.pantry = pantry
        self.recipes = recipes
        self.shopping = shopping

    # --- request handling -------------------------------------------------------------------
    def _slot_keys(self, req: dict[str, Any]) -> list[tuple[str, str, str]]:
        start = _d(req["start_on"])
        keys = []
        for offset in range(req["days"]):
            day = (start + dt.timedelta(days=offset)).isoformat()
            types = set(req["meal_types"]) | {k.split(":")[1] for k in req.get("extra_slots", []) if k.startswith(day)}
            for mt in sorted(types, key=lambda m: MEAL_ORDER[m]):
                keys.append((f"{day}:{mt}", day, mt))
        return keys

    def _apply_meals(self, req: dict[str, Any], meals: list[dict[str, Any]], warnings: list[str]) -> None:
        """Turn the agent's meal wishes into fixed slot assignments."""
        keys = self._slot_keys(req)
        start = _d(req["start_on"])
        undated = []
        for meal in meals or []:
            spec = self._meal_spec(meal, warnings)
            if meal.get("date"):
                day = self.core.parse_day(meal["date"], ref=start)
                assert day is not None
                mt = self.core.meal_type(meal.get("meal_type"), req["meal_types"][0])
                key = f"{day.isoformat()}:{mt}"
                if key not in {k for k, _, _ in keys}:
                    end = start + dt.timedelta(days=req["days"] - 1)
                    if day > end:
                        req["days"] = (day - start).days + 1
                    if mt not in req["meal_types"]:
                        req.setdefault("extra_slots", []).append(key)
                    if day < start:
                        raise KitchenError("validation_error", f"{self.core.day_label(day)} liegt vor dem Planstart.")
                req["assignments"][key] = spec
            else:
                undated.append((spec, meal.get("meal_type")))
        for spec, mt in undated:
            wanted = self.core.meal_type(mt, req["meal_types"][0]) if mt else None
            free = [k for k, _, m in self._slot_keys(req)
                    if (wanted is None or m == wanted) and (k not in req["assignments"] or req["assignments"][k].get("source") == "auto")]
            if not free:
                warnings.append(f"Kein freier Termin mehr für {spec.get('label')}.")
                continue
            req["assignments"][free[0]] = spec

    def _meal_spec(self, meal: dict[str, Any], warnings: list[str]) -> dict[str, Any]:
        recipe = meal.get("recipe")
        servings = meal.get("servings")
        if isinstance(recipe, dict):
            stored, more = self.recipes.store_recipe(recipe, source="agent")
            warnings += more
            return {"recipe_id": stored["id"], "label": stored["name"], "source": "requested", "servings": servings}
        text = norm(str(recipe or ""))
        if text in SKIP_WORDS:
            return {"skip": True, "label": "—", "source": "requested"}
        if text in AUTO_WORDS or not text:
            return {"source": "auto_request", "label": "auto", "servings": servings}
        if text in LEFTOVER_WORDS or text.startswith("reste"):
            lot = self._find_leftover(text.replace("reste", "").strip())
            if lot is None:
                raise KitchenError("not_found", "Keine passenden Reste im Vorrat.", next_actions=[action("get_pantry", "Reste prüfen")])
            return {"lot_id": lot["id"], "label": lot["label"], "source": "requested", "servings": servings}
        found = self.recipes.recipe_by_name(str(recipe))
        if found is None:
            raise KitchenError(
                "not_found", f"Rezept „{recipe}“ kenne ich noch nicht.", {"recipe": recipe},
                next_actions=[action("plan_meals", "Rezept als Objekt mit Zutaten übergeben: recipe={name, servings, ingredients:[\"200 g …\"]}")])
        return {"recipe_id": found["id"], "label": found["name"], "source": "requested", "servings": servings}

    def _find_leftover(self, hint: str) -> dict[str, Any] | None:
        lots = [l for l in self.pantry.lots() if l["kind"] == "prepared" and l["qty"] - l["reserved"] > 0]
        if hint:
            lots = [l for l in lots if hint in norm(l["label"] or "")] or lots
        lots.sort(key=lambda l: l["best_before_on"] or "9999")
        return lots[0] if lots else None

    def _apply_batch_cooking(self, req: dict[str, Any], batches: list[dict[str, Any]], warnings: list[str]) -> None:
        """Expand meal-prep / batch-cooking specs into linked cook + eat slots."""
        if not batches:
            return
        start = _d(req["start_on"])
        servings_default = req.get("servings") or self.core.servings_default()
        for batch in batches:
            raw_recipe = batch.get("recipe")
            if isinstance(raw_recipe, dict):
                raw_recipe = dict(raw_recipe)
                raw_recipe.setdefault("is_meal_prep", True)
            spec = self._meal_spec({"recipe": raw_recipe}, warnings)
            if not spec.get("recipe_id"):
                raise KitchenError("validation_error", "batch_cooking braucht ein konkretes Rezept.")
            recipe = self.recipes.recipe(spec["recipe_id"])

            cook_day = self.core.parse_day(batch.get("cook_date"), ref=start)
            if cook_day is None:
                raise KitchenError("validation_error", "batch_cooking braucht cook_date (z. B. 'Sonntag').")

            raw_eat_dates = batch.get("eat_dates") or []
            if not raw_eat_dates:
                raise KitchenError("validation_error", "batch_cooking braucht mindestens einen Tag in eat_dates.")
            eat_days: list[dt.date] = []
            for raw_d in raw_eat_dates:
                d = self.core.parse_day(raw_d, ref=cook_day)
                if d is None:
                    raise KitchenError("validation_error", f"Ungültiges Datum in eat_dates: {raw_d!r}")
                if d < cook_day:
                    raise KitchenError("validation_error", f"Esstag {self.core.day_label(d)} liegt vor dem Kochtag {self.core.day_label(cook_day)}.")
                if d not in eat_days:
                    eat_days.append(d)
            eat_days.sort()

            # Expand plan window if cook_day is earlier or eat_days are later
            if cook_day < start:
                shift = (start - cook_day).days
                req["start_on"] = cook_day.isoformat()
                req["days"] = min(14, req["days"] + shift)
                start = cook_day
            end = start + dt.timedelta(days=req["days"] - 1)
            latest = max([cook_day, *eat_days])
            if latest > end:
                new_days = (latest - start).days + 1
                if new_days > 14:
                    raise KitchenError("validation_error", "Batch-Cooking überschreitet die maximale Planlänge von 14 Tagen.")
                req["days"] = new_days

            eat_mt = self.core.meal_type(batch.get("eat_meal_type"), req["meal_types"][0])
            per_meal = float(batch.get("servings_per_meal") or servings_default)
            if per_meal <= 0:
                raise KitchenError("validation_error", "servings_per_meal muss größer als 0 sein.")
            total_servings = round(per_meal * len(eat_days), 2)
            batch_id = new_id("bat")
            eat_on_cook_day = cook_day in eat_days

            if eat_on_cook_day:
                cook_mt = eat_mt
            elif batch.get("cook_meal_type"):
                cook_mt = self.core.meal_type(batch["cook_meal_type"])
            else:
                # Pick a free slot on cook_day (prefer eat_mt, then dinner, then snack)
                cook_mt = eat_mt
                for cand in (eat_mt, "dinner", "lunch", "snack"):
                    if f"{cook_day.isoformat()}:{cand}" not in req["assignments"]:
                        cook_mt = cand
                        break

            cook_key = f"{cook_day.isoformat()}:{cook_mt}"
            if cook_mt not in req["meal_types"] and cook_key not in req.get("extra_slots", []):
                req.setdefault("extra_slots", []).append(cook_key)
            req["assignments"][cook_key] = {
                "recipe_id": recipe["id"],
                "label": recipe["name"],
                "source": "requested",
                "servings": per_meal if eat_on_cook_day else total_servings,
                "batch_id": batch_id,
                "batch_role": "cook",
                "batch_total_servings": total_servings,
                "eat_on_cook_day": eat_on_cook_day,
                "reason": f"Meal-Prep ({total_servings:g} Portionen für {len(eat_days)} Tage)",
            }

            shelf_days = float(recipe.get("cooked_shelf_life_days") or 3)
            for ed in eat_days:
                if ed == cook_day:
                    continue
                eat_key = f"{ed.isoformat()}:{eat_mt}"
                if eat_mt not in req["meal_types"] and eat_key not in req.get("extra_slots", []):
                    req.setdefault("extra_slots", []).append(eat_key)
                req["assignments"][eat_key] = {
                    "recipe_id": recipe["id"],
                    "label": recipe["name"],
                    "source": "requested",
                    "servings": per_meal,
                    "batch_id": batch_id,
                    "batch_role": "eat",
                    "cooked_on": cook_day.isoformat(),
                    "reason": f"Meal-Prep vom {self.core.day_label(cook_day)}",
                }
                if (ed - cook_day).days > shelf_days:
                    warnings.append(
                        f"Meal-Prep „{recipe['name']}“ am {self.core.day_label(ed)} liegt {(ed - cook_day).days} Tage nach dem Kochen "
                        f"(Haltbarkeit ca. {shelf_days:g} Tage) – spätere Portionen am besten einfrieren."
                    )

    def _normalize_meal_budgets(self, raw: dict[str, Any] | None) -> dict[str, dict[str, float]]:
        if not raw:
            return {}
        allowed_keys = ("min_kcal", "max_kcal", "min_protein_g", "max_protein_g",
                        "min_carbs_g", "max_carbs_g", "min_fat_g", "max_fat_g")
        out: dict[str, dict[str, float]] = {}
        for meal_name, limits in raw.items():
            if not isinstance(limits, dict):
                continue
            mt = self.core.meal_type(meal_name)
            clean: dict[str, float] = {}
            for k in allowed_keys:
                if limits.get(k) is not None:
                    clean[k] = float(limits[k])
            if clean:
                out[mt] = clean
        return out

    @staticmethod
    def _eval_meal_budget(per_serving: dict[str, float], budget: dict[str, float]) -> list[str]:
        issues: list[str] = []
        checks = [
            ("min_kcal", "kcal", "min", "kcal"),
            ("max_kcal", "kcal", "max", "kcal"),
            ("min_protein_g", "protein_g", "min", "g Protein"),
            ("max_protein_g", "protein_g", "max", "g Protein"),
            ("min_carbs_g", "carbs_g", "min", "g Kohlenhydrate"),
            ("max_carbs_g", "carbs_g", "max", "g Kohlenhydrate"),
            ("min_fat_g", "fat_g", "min", "g Fett"),
            ("max_fat_g", "fat_g", "max", "g Fett"),
        ]
        for bkey, nkey, mode, unit in checks:
            limit = budget.get(bkey)
            if limit is None:
                continue
            val = per_serving.get(nkey, 0.0)
            if mode == "min" and val < limit:
                issues.append(f"{val:.0f} < min {limit:.0f} {unit}")
            elif mode == "max" and val > limit:
                issues.append(f"{val:.0f} > max {limit:.0f} {unit}")
        return issues

    def _new_request(self, args: dict[str, Any], warnings: list[str]) -> dict[str, Any]:
        hh = self.core.household()
        now = self.core.clock.now()
        start = self.core.parse_day(args.get("start")) or (now.date() if now.hour < 15 else now.date() + dt.timedelta(days=1))
        days = int(args.get("days") or 7)
        if not 1 <= days <= 14:
            raise KitchenError("validation_error", "Ein Plan umfasst 1 bis 14 Tage.")
        meal_types = [self.core.meal_type(m) for m in args.get("meal_types") or []] or list(hh["default_meal_types"])
        budget = args.get("budget_eur")
        if budget is None and hh["weekly_budget_cents"]:
            budget_cents = int(round(hh["weekly_budget_cents"] * days / 7))
        else:
            budget_cents = int(round(float(budget) * 100)) if budget is not None else None
        req = {
            "start_on": start.isoformat(), "days": days, "meal_types": list(dict.fromkeys(meal_types)),
            "servings": float(args["servings"]) if args.get("servings") else None, "budget_cents": budget_cents,
            "max_stores": int(args.get("max_stores") or hh["max_stores_per_trip"]),
            "shopping_days": [d.isoformat() for raw_d in args.get("shopping_days") or []
                              if (d := self.core.parse_day(raw_d, ref=start)) is not None] or None,
            "stores_only": args.get("stores") or None,
            "meal_macro_budgets": self._normalize_meal_budgets(args.get("meal_macro_budgets")),
            "assignments": {}, "avoid": {}, "pending": True,
        }
        self._apply_meals(req, args.get("meals") or [], warnings)
        self._apply_batch_cooking(req, args.get("batch_cooking") or [], warnings)
        return req

    def get_current_plan(self) -> dict[str, Any]:
        """Return a standardized JSON snapshot of the current confirmed (or latest draft) meal plan."""
        def run() -> dict[str, Any]:
            today = self.core.today()
            plan = self.core.conn.execute(
                "SELECT * FROM meal_plan WHERE status = 'confirmed' AND end_on >= ? ORDER BY start_on LIMIT 1",
                (today.isoformat(),),
            ).fetchone()
            if plan is None:
                plan = self.core.conn.execute(
                    "SELECT * FROM meal_plan WHERE status IN ('confirmed','draft') ORDER BY updated_at DESC LIMIT 1"
                ).fetchone()
            if plan is None:
                return envelope("Aktuell kein Mahlzeitenplan vorhanden.", {"plan": None, "meals": []})
            rows = self.core.conn.execute(
                "SELECT s.*, coalesce(rc.name, l.label) AS label FROM meal_slot s "
                "LEFT JOIN recipe rc ON rc.id = s.recipe_id LEFT JOIN lot l ON l.id = s.lot_id "
                "WHERE s.plan_id = ? AND s.status != 'cancelled' ORDER BY s.date_on, s.meal_type",
                (plan["id"],),
            ).fetchall()
            meals = [
                {
                    "date": r["date_on"],
                    "day": self.core.day_label(r["date_on"]),
                    "meal_type": r["meal_type"],
                    "meal": MEAL_LABEL.get(r["meal_type"], r["meal_type"]),
                    "recipe": r["label"],
                    "servings": r["servings"],
                    "status": r["status"],
                    "batch_id": r["batch_id"],
                    "batch_role": r["batch_role"],
                    "note": r["note"],
                }
                for r in rows
            ]
            return envelope(
                f"Aktueller Plan ({plan['status']}): {self.core.day_label(plan['start_on'])}–{self.core.day_label(plan['end_on'])}, {len(meals)} Mahlzeiten.",
                {
                    "plan": {
                        "id": plan["id"],
                        "status": plan["status"],
                        "revision": plan["revision"],
                        "proposal_id": f"{plan['id']}.r{plan['revision']}",
                        "start_on": plan["start_on"],
                        "end_on": plan["end_on"],
                    },
                    "meals": meals,
                },
            )
        return self.core.read(run)

    # --- tools -------------------------------------------------------------------------------
    def plan_meals(self, args: dict[str, Any]) -> dict[str, Any]:
        def run() -> dict[str, Any]:
            warnings: list[str] = []
            req = self._new_request(args, warnings)
            plan_id = new_id("plan")
            proposal = self._compute(req, plan_id, 1, warnings)
            now = utc_now()
            self.core.conn.execute(
                "INSERT INTO meal_plan (id, start_on, end_on, status, revision, request, proposal, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (plan_id, proposal["period"]["start"], proposal["period"]["end"], "draft", 1, jdumps(req), "{}", now, now))
            return self._proposal_envelope(proposal)
        return self.core.command("plan_meals", args, run)

    def revise_plan(self, args: dict[str, Any]) -> dict[str, Any]:
        def run() -> dict[str, Any]:
            plan = self._plan_for_proposal(args.get("proposal_id"), allow_stale=True)
            warnings: list[str] = []
            req = jloads(plan["request"])
            if args.get("start") or args.get("days"):
                if args.get("start"):
                    parsed_start = self.core.parse_day(args["start"])
                    assert parsed_start is not None
                    req["start_on"] = parsed_start.isoformat()
                if args.get("days"):
                    if not 1 <= int(args["days"]) <= 14:
                        raise KitchenError("validation_error", "Ein Plan umfasst 1 bis 14 Tage.")
                    req["days"] = int(args["days"])
                valid = {k for k, _, _ in self._slot_keys(req)}
                req["assignments"] = {k: v for k, v in req["assignments"].items() if k in valid}
            if args.get("meal_types"):
                req["meal_types"] = [self.core.meal_type(m) for m in args["meal_types"]]
            if args.get("max_stores") is not None:
                req["max_stores"] = int(args["max_stores"])
            if args.get("budget_eur") is not None:
                req["budget_cents"] = int(round(float(args["budget_eur"]) * 100)) or None
            if args.get("servings") is not None:
                req["servings"] = float(args["servings"])
            if args.get("stores") is not None:
                req["stores_only"] = args["stores"] or None
            if args.get("shopping_days") is not None:
                req["shopping_days"] = [d.isoformat() for raw_d in args["shopping_days"]
                                        if (d := self.core.parse_day(raw_d, ref=_d(req["start_on"]))) is not None] or None
            for meal in args.get("replace_meals") or []:
                if meal.get("date") is None:
                    raise KitchenError("validation_error", "replace_meals braucht date (z. B. „Dienstag“).")
                day = self.core.parse_day(meal["date"], ref=_d(req["start_on"]))
                assert day is not None
                mt = self.core.meal_type(meal.get("meal_type"), req["meal_types"][0])
                key = f"{day.isoformat()}:{mt}"
                old = req["assignments"].get(key)
                if old and old.get("recipe_id") and norm(str(meal.get("recipe") or "")) in AUTO_WORDS | {""}:
                    req["avoid"].setdefault(key, []).append(old["recipe_id"])
                req["assignments"].pop(key, None)
                self._apply_meals(req, [meal | {"date": day.isoformat(), "meal_type": mt}], warnings)
            if args.get("meals"):
                self._apply_meals(req, args["meals"], warnings)
            if args.get("batch_cooking"):
                self._apply_batch_cooking(req, args["batch_cooking"], warnings)
            if args.get("meal_macro_budgets") is not None:
                req["meal_macro_budgets"] = self._normalize_meal_budgets(args["meal_macro_budgets"])
            req["pending"] = True
            revision = plan["revision"] + 1
            proposal = self._compute(req, plan["id"], revision, warnings)
            self.core.conn.execute("UPDATE meal_plan SET revision = ?, request = ?, proposal = '{}', start_on = ?, end_on = ?, updated_at = ? WHERE id = ?",
                                   (revision, jdumps(req), proposal["period"]["start"], proposal["period"]["end"], utc_now(), plan["id"]))
            return self._proposal_envelope(proposal, revised=True)
        return self.core.command("revise_plan", args, run)

    def confirm_plan(self, proposal_id: str) -> dict[str, Any]:
        def run() -> dict[str, Any]:
            plan = self._plan_for_proposal(proposal_id)
            req = jloads(plan["request"])
            if plan["status"] == "confirmed" and not req.get("pending"):
                return envelope("Der Plan ist bereits bestätigt.", {"plan_id": plan["id"]},
                                next_actions=[action("get_shopping_list", "Einkaufsliste zeigen")])
            today = self.core.today()
            replaced = self._release_future(plan["id"], today, own=True)
            others = [r["id"] for r in self.core.conn.execute(
                "SELECT id FROM meal_plan WHERE status = 'confirmed' AND id != ? AND end_on >= ? AND start_on <= ?",
                (plan["id"], plan["start_on"], plan["end_on"]))]
            for other in others:
                self._release_future(other, _d(plan["start_on"]))
            warnings: list[str] = []
            if others:
                warnings.append("Ein früher bestätigter Plan überschnitt sich; seine offenen Mahlzeiten ab Planstart wurden ersetzt.")
            proposal = self._compute(req, plan["id"], plan["revision"], warnings, keep_internal=True)
            internal = proposal.pop("_internal")
            blocked = [m for m in proposal["meals"] if m.get("violations")]
            if blocked:
                raise KitchenError("rule_violation", "Der Plan verstößt gegen Haushaltsregeln und wurde nicht bestätigt.",
                                   {"meals": [{"date": m["date"], "recipe": m["recipe"], "violations": m["violations"]} for m in blocked]},
                                   next_actions=[action("revise_plan", "Betroffene Mahlzeiten ersetzen", {"proposal_id": proposal_id})])
            self._materialize(plan["id"], proposal, internal, today)
            req["pending"] = False
            self.core.conn.execute("UPDATE meal_plan SET status = 'confirmed', request = ?, proposal = '{}', confirmed_at = ?, updated_at = ? WHERE id = ?",
                                   (jdumps(req), utc_now(), utc_now(), plan["id"]))
            trips = proposal["shopping"]
            first = trips[0] if trips else None
            summary = f"Plan bestätigt: {len([m for m in proposal['meals'] if m.get('recipe')])} Mahlzeiten"
            if first:
                summary += f", Einkauf {self.core.day_label(first['date'])} bei {', '.join(t['store'] for t in trips if t['date'] == first['date'])}"
            if replaced:
                summary += " (Änderungen übernommen)"
            restocked = self.shopping.sync_restock()
            if restocked:
                summary += f". Dazu auf die Liste, weil bald nötig: {', '.join(restocked)}"
            return envelope(summary + ".", {"plan_id": plan["id"], "period": proposal["period"], "restock_added": restocked, "shopping_trips": [
                {"date": t["date"], "store": t["store"], "items": len(t["items"]), "total": t["total"]} for t in trips]},
                warnings=warnings + proposal.get("warnings", []),
                next_actions=[action("get_shopping_list", "Wenn der Nutzer die Einkaufsliste sehen will"),
                              action("record_purchase", "Nach dem Einkauf: was gekauft wurde und was fehlte")])
        return self.core.command("confirm_plan", {"proposal_id": proposal_id}, run)

    def _plan_for_proposal(self, proposal_id: str | None, allow_stale: bool = False) -> dict[str, Any]:
        if not proposal_id:
            row = self.core.conn.execute("SELECT * FROM meal_plan WHERE status IN ('draft','confirmed') ORDER BY updated_at DESC LIMIT 1").fetchone()
            if row is None:
                raise KitchenError("not_found", "Es gibt keinen Plan.", next_actions=[action("plan_meals", "Neuen Plan erstellen")])
            return dict(row)
        plan_id, _, rev = proposal_id.partition(".r")
        row = self.core.conn.execute("SELECT * FROM meal_plan WHERE id = ?", (plan_id,)).fetchone()
        if row is None:
            raise KitchenError("not_found", "Diesen Vorschlag gibt es nicht.", {"proposal_id": proposal_id})
        plan = dict(row)
        if plan["status"] in ("cancelled", "completed"):
            raise KitchenError("invalid_transition", f"Der Plan ist bereits {plan['status']}.")
        if not allow_stale and rev and int(rev) != plan["revision"]:
            raise KitchenError("stale_proposal", "Dieser Vorschlag ist veraltet; es gibt eine neuere Fassung.",
                               {"current_proposal_id": f"{plan['id']}.r{plan['revision']}"},
                               next_actions=[action("confirm_plan", "Aktuelle Fassung bestätigen, wenn der Nutzer sie gesehen hat",
                                                    {"proposal_id": f"{plan['id']}.r{plan['revision']}"}, consent=True)])
        return plan

    def _release_future(self, plan_id: str, from_day: dt.date, own: bool = False) -> bool:
        """Cancel a confirmed plan's planned meals from `from_day` on, free their reservations and drop unneeded items."""
        slots = [r["id"] for r in self.core.conn.execute(
            "SELECT id FROM meal_slot WHERE plan_id = ? AND status = 'planned' AND date_on >= ?", (plan_id, from_day.isoformat()))]
        for slot in slots:
            self.core.conn.execute("UPDATE reservation SET status = 'released' WHERE slot_id = ? AND status = 'active'", (slot,))
            self.core.conn.execute("UPDATE meal_slot SET status = 'cancelled', updated_at = ? WHERE id = ?", (utc_now(), slot))
        remaining = self.core.conn.execute("SELECT count(*) FROM meal_slot WHERE plan_id = ? AND status = 'planned'", (plan_id,)).fetchone()[0]
        changed = bool(slots)
        for trip in [r["id"] for r in self.core.conn.execute("SELECT id FROM shopping_trip WHERE plan_id = ? AND status = 'planned'", (plan_id,))]:
            for item in self.core.conn.execute("SELECT * FROM shopping_item WHERE trip_id = ? AND status = 'open' AND is_manual = 0 AND restock = 0", (trip,)).fetchall():
                needed = self.core.conn.execute("SELECT count(*) FROM reservation WHERE shopping_item_id = ? AND status = 'active'",
                                                (item["id"],)).fetchone()[0]
                if needed or (item["check_at_home"] and remaining and not own):
                    continue
                self.core.conn.execute("UPDATE shopping_item SET status = 'removed' WHERE id = ?", (item["id"],))
                changed = True
            if not self.core.conn.execute("SELECT count(*) FROM shopping_item WHERE trip_id = ? AND status = 'open'", (trip,)).fetchone()[0]:
                self.core.conn.execute("UPDATE shopping_trip SET status = 'cancelled', updated_at = ? WHERE id = ?", (utc_now(), trip))
        status = self.core.conn.execute("SELECT status FROM meal_plan WHERE id = ?", (plan_id,)).fetchone()[0]
        if status == "confirmed" and not remaining and slots and not own:
            cooked = self.core.conn.execute("SELECT count(*) FROM meal_slot WHERE plan_id = ? AND status = 'cooked'", (plan_id,)).fetchone()[0]
            self.core.conn.execute("UPDATE meal_plan SET status = ?, updated_at = ? WHERE id = ?",
                                   ("completed" if cooked else "cancelled", utc_now(), plan_id))
        return changed

    # --- joint plan + basket computation -----------------------------------------------------
    @staticmethod
    def _joint_objective(proposal: dict[str, Any]) -> float:
        """Joint multi-day objective: total basket + visit + waste + budget penalty + protein shortfall penalty."""
        totals = proposal["totals"]
        internal = proposal.get("_internal") or {}
        trips = internal.get("trip_results") or []
        visit_cents = sum(t.get("visit_cents", 0) for t in trips)
        waste_cents = sum(t.get("waste_cents", 0) for t in trips)
        over_budget = totals.get("over_budget_cents", 0)
        protein_penalty = 0.0
        for check in (proposal.get("nutrition") or {}).get("targets") or []:
            if check["nutrient"] == "protein_g" and check["status"] == "zu niedrig":
                protein_penalty += max(0.0, check["target_share"] - check["planned_per_day"]) * 15
        # Penalize per-meal macro budget mismatches so joint search doesn't swap away a compliant meal just to save cents.
        meal_budget_penalty = sum(
            2000 * len((m.get("macro_budget") or {}).get("issues") or [])
            for m in proposal.get("meals") or []
            if (m.get("macro_budget") or {}).get("status") == "mismatch"
        )
        # Open slots are strongly penalized so we never drop a filled meal just to save money.
        open_penalty = len(proposal.get("open_slots") or []) * 100_000
        return totals["food_cents"] + visit_cents + waste_cents + 5 * over_budget + protein_penalty + meal_budget_penalty + open_penalty

    def _compute(self, req: dict[str, Any], plan_id: str, revision: int, warnings: list[str],
                 keep_internal: bool = False) -> dict[str, Any]:
        """Compute a proposal using joint multi-day plan+basket local search over auto-chosen meals.
        The request is updated in place to the kept attempt so confirm_plan reproduces what was shown."""
        initial_req = copy.deepcopy(req)
        best = self._compute_once(initial_req, plan_id, revision, list(warnings))
        best_req = initial_req
        best_score = self._joint_objective(best)

        if not keep_internal:
            # Bounded deterministic local search: try swapping high-cost auto-filled slots to reduce joint cost/waste/budget.
            working = copy.deepcopy(best_req)
            max_swaps = 5
            for _ in range(max_swaps):
                auto = [m for m in best["meals"] if m.get("source") == "auto" and m.get("recipe_id")]
                if not auto:
                    break
                # Stop early when already under budget and there are no multi-recipe alternatives left.
                worst = max(auto, key=lambda m: (m.get("est_cost_cents") or 0, m["date"]))
                key = f"{worst['date']}:{worst['meal_type']}"
                cand_req = copy.deepcopy(working)
                cand_req.setdefault("avoid", {}).setdefault(key, []).append(worst["recipe_id"])
                cand_req["assignments"].pop(key, None)
                cand = self._compute_once(cand_req, plan_id, revision, list(warnings))
                # Never accept a swap that leaves previously filled slots empty.
                if len(cand["open_slots"]) > len(best["open_slots"]):
                    break
                cand_score = self._joint_objective(cand)
                if cand_score < best_score - 1e-6:
                    best, best_req, best_score = cand, cand_req, cand_score
                    working = copy.deepcopy(cand_req)
                elif best["totals"].get("over_budget_cents"):
                    working = cand_req
                else:
                    break

        req.clear()
        req.update(best_req)
        if best["totals"].get("over_budget_cents"):
            best["ask_user"].append({"question": f"Der Plan liegt {eur(best['totals']['over_budget_cents'])} über dem Budget. "
                                                 "Günstigere Gerichte wählen, Budget anpassen oder so lassen?",
                                     "options": ["günstiger", "Budget anpassen", "so lassen"]})
        if not keep_internal:
            best.pop("_internal", None)
        return best

    def _compute_once(self, req: dict[str, Any], plan_id: str, revision: int, warnings: list[str]) -> dict[str, Any]:
        today = self.core.today()
        restrictions = self.core.restrictions()
        servings_default = req.get("servings") or self.core.servings_default()
        done = {f"{r['date_on']}:{r['meal_type']}": r for r in self.core.conn.execute(
            "SELECT s.date_on, s.meal_type, s.status, coalesce(rc.name, l.label, 'Mahlzeit') AS label FROM meal_slot s "
            "LEFT JOIN recipe rc ON rc.id = s.recipe_id LEFT JOIN lot l ON l.id = s.lot_id "
            "WHERE s.plan_id = ? AND s.status IN ('cooked','skipped')", (plan_id,))}
        slots: list[dict[str, Any]] = []
        for key, day, mt in self._slot_keys(req):
            spec = req["assignments"].get(key)
            slot = {"key": key, "date": day, "meal_type": mt, "servings": servings_default, "recipe_id": None, "lot_id": None,
                    "source": None, "reason": None, "batch_id": None, "batch_role": None,
                    "batch_total_servings": None, "eat_on_cook_day": True, "cooked_on": None}
            if key in done:
                slot.update(source="done", reason=done[key]["status"], label=done[key]["label"])
            elif spec:
                if spec.get("skip"):
                    slot["source"] = "skip"
                elif spec.get("lot_id"):
                    slot.update(lot_id=spec["lot_id"], source="leftover", reason="Reste verwerten")
                elif spec.get("recipe_id"):
                    slot.update(
                        recipe_id=spec["recipe_id"],
                        source=spec.get("source") or "requested",
                        reason=spec.get("reason"),
                        batch_id=spec.get("batch_id"),
                        batch_role=spec.get("batch_role"),
                        batch_total_servings=spec.get("batch_total_servings"),
                        eat_on_cook_day=spec.get("eat_on_cook_day", True),
                        cooked_on=spec.get("cooked_on"),
                    )
                if spec.get("servings"):
                    slot["servings"] = float(spec["servings"])
            slots.append(slot)
        self._auto_fill(req, slots, restrictions, today)

        first_day = slots[0]["date"] if slots else req["start_on"]
        trip_dates = sorted(set(req.get("shopping_days") or [first_day]))
        recipes = {s["recipe_id"]: self.recipes.recipe(s["recipe_id"]) for s in slots if s["recipe_id"]}
        exclude_plan = self.core.conn.execute("SELECT id FROM meal_plan WHERE id = ?", (plan_id,)).fetchone()
        pool = self._pool(plan_id if exclude_plan else None)
        stock_staples = {l["ingredient_id"] for l in self.pantry.lots() if l["staple_level"] in ("full", "low")}
        if not req.get("shopping_days"):
            for _ in range(2):
                sim = self._simulate(slots, recipes, pool, trip_dates, stock_staples)
                late = sorted({p["date"] for p in sim["freshness"]})
                if not late or len(trip_dates) >= 3:
                    break
                trip_dates = sorted(set(trip_dates) | {late[0]})
        stores, preferred = self.core.allowed_stores(req.get("stores_only"))
        virtual: list[dict[str, Any]] = []
        trip_results = []
        for index, trip_day in enumerate(trip_dates):
            sim = self._simulate(slots, recipes, pool + virtual, trip_dates, stock_staples)
            needs = sim["trip_needs"].get(index, {})
            staples = sim["staples_missing"] if index == 0 else set()
            result = self._optimize_trip(_d(trip_day), needs, staples, stores, preferred, req["max_stores"])
            trip_results.append(result)
            for choice in result["choices"]:
                if choice["check_at_home"]:
                    continue
                ing = self.core.catalog.get(choice["ingredient_id"])
                virtual.append({"id": f"trip{index}:{ing['id']}", "ing": ing["id"], "qty": choice["purchase_qty"],
                                "from": _d(trip_day), "bb": self.pantry.estimated_best_before(ing, ing.get("storage") or "pantry", _d(trip_day)),
                                "kind": "raw"})
        final = self._simulate(slots, recipes, pool + virtual, trip_dates, stock_staples)
        return self._proposal(req, plan_id, revision, slots, recipes, trip_dates, trip_results, final, warnings, restrictions)

    def _auto_fill(self, req: dict[str, Any], slots: list[dict[str, Any]], restrictions: list[dict[str, Any]], today: dt.date) -> None:
        open_slots = [s for s in slots if s["source"] is None or s["source"] == "auto_request"]
        if not open_slots:
            return
        leftovers = [l for l in self.pantry.lots() if l["kind"] == "prepared" and l["qty"] - l["reserved"] > 0]
        used_lots = {s["lot_id"] for s in slots if s["lot_id"]}
        for lot in sorted(leftovers, key=lambda l: l["best_before_on"] or "9999"):
            if lot["id"] in used_lots:
                continue
            free = lot["qty"] - lot["reserved"]
            for slot in open_slots:
                if slot["source"] in (None, "auto_request") and slot["meal_type"] in ("lunch", "dinner") \
                        and free + 1e-6 >= slot["servings"] and (not lot["best_before_on"] or slot["date"] <= lot["best_before_on"]):
                    slot.update(lot_id=lot["id"], source="auto", reason=f"Reste: {lot['label']}")
                    req["assignments"][slot["key"]] = {"lot_id": lot["id"], "label": lot["label"], "source": "auto",
                                                       "reason": slot["reason"]}
                    free -= slot["servings"]
        candidates = []
        for row in self.core.conn.execute("SELECT id FROM recipe ORDER BY name"):
            recipe = self.recipes.recipe(row["id"])
            if not self.recipes.recipe_violations(recipe, restrictions):
                candidates.append(recipe)
        if not candidates:
            return
        stock = self.pantry.stock_map(today)
        allowed, _ = self.core.allowed_stores(req.get("stores_only"))
        on_offer = {o["ingredient_id"] for o in self.core.offers.active_offers(on=_d(req["start_on"]))
                    if o["ingredient_id"] and (not allowed or o["store"] in allowed)}
        recent = {r["recipe_id"]: r["cooked_on"] for r in self.core.conn.execute(
            "SELECT recipe_id, max(cooked_on) AS cooked_on FROM cook_log WHERE recipe_id IS NOT NULL GROUP BY recipe_id")}
        prefs = self.core.preferences()
        likes = {p["value"] for p in prefs if p["weight"] > 0}
        dislikes = {p["value"] for p in prefs if p["weight"] < 0}
        protein_goal = self.core.conn.execute("SELECT 1 FROM nutrition_target WHERE nutrient = 'protein_g' AND daily_min IS NOT NULL").fetchone()
        meal_budgets = req.get("meal_macro_budgets") or {}
        candidate_meta = [
            (
                recipe,
                [norm(i["ingredient"]["name"]) for i in recipe["ingredients"]],
                set(recipe["tags"]),
                self.recipes.recipe_summary(recipe)["per_serving"],
            )
            for recipe in candidates
        ]
        in_plan = [s["recipe_id"] for s in slots if s["recipe_id"]]
        planned_ings: set[str] = set()
        for rid in in_plan:
            rec = self.recipes.recipe(rid)
            planned_ings.update(i["ingredient"]["id"] for i in rec["ingredients"]
                                if not i["is_optional"] and not i["ingredient"]["is_staple"])
        for s in slots:
            if s["lot_id"]:
                row = self.core.conn.execute("SELECT recipe_id FROM lot WHERE id = ?", (s["lot_id"],)).fetchone()
                if row and row["recipe_id"]:
                    in_plan.append(row["recipe_id"])
        for slot in open_slots:
            if slot["source"] not in (None, "auto_request"):
                continue
            day = _d(slot["date"])
            avoid = set(req.get("avoid", {}).get(slot["key"], []))
            best = None
            slot_budget = meal_budgets.get(slot["meal_type"])
            for recipe, names, tags, per_serving in candidate_meta:
                if recipe["id"] in avoid or (recipe["id"] in in_plan and not recipe["is_meal_prep"]):
                    continue
                prot_bonus = 3 * per_serving["protein_g"] if protein_goal else 0.0
                score, reasons = prot_bonus, []
                if slot_budget:
                    budget_issues = self._eval_meal_budget(per_serving, slot_budget)
                    if not budget_issues:
                        score += 250
                    else:
                        score -= 400 * len(budget_issues)
                breakfast_like = bool(tags & {"frühstück", "breakfast", "fruehstueck"})
                if (slot["meal_type"] == "breakfast") != breakfast_like:
                    score -= 1500
                for item in recipe["ingredients"]:
                    ing = item["ingredient"]
                    if item["is_optional"] or ing["is_staple"]:
                        continue
                    s = stock.get(ing["id"])
                    if s and s["qty"] > 0:
                        score += 150
                        if s["bb"] and (s["bb"] - day).days <= 3 and s["bb"] >= day:
                            score += 300
                            reasons.append(f"verwertet {ing['name']}")
                    if ing["id"] in on_offer:
                        score += 120
                        reasons.append(f"{ing['name']} im Angebot")
                    if ing["id"] in planned_ings:
                        score += 80
                if recipe["rating"]:
                    score += 60 * (recipe["rating"] - 3)
                last = recent.get(recipe["id"])
                if last and (day - _d(last)).days <= 2:
                    continue
                if last and (day - _d(last)).days < 7:
                    score -= 800
                score -= 2000 * in_plan.count(recipe["id"])
                if any(any(d in n or n.endswith(d) for n in names) for d in dislikes) or tags & dislikes:
                    score -= 600
                if any(any(l in n for n in names) for l in likes) or tags & likes:
                    score += 100
                key = (score, recipe["name"])
                if best is None or (key[0] > best[0][0]) or (key[0] == best[0][0] and key[1] < best[0][1]):
                    best = (key, recipe, reasons)
            if best is None:
                continue
            _, recipe, reasons = best
            slot.update(recipe_id=recipe["id"], source="auto", reason=", ".join(dict.fromkeys(reasons)) or None)
            in_plan.append(recipe["id"])
            planned_ings.update(i["ingredient"]["id"] for i in recipe["ingredients"]
                                if not i["is_optional"] and not i["ingredient"]["is_staple"])
            req["assignments"][slot["key"]] = {"recipe_id": recipe["id"], "label": recipe["name"], "source": "auto",
                                               "reason": slot["reason"], "servings": None}

    def _pool(self, exclude_plan: str | None) -> list[dict[str, Any]]:
        """Usable stock: lots minus reservations held by other plans."""
        pool = []
        for lot in self.core.conn.execute("SELECT * FROM lot WHERE status IN ('sealed','opened') AND qty > 0"):
            lot = dict(lot)
            reserved = self.core.conn.execute(
                "SELECT coalesce(sum(r.qty), 0) FROM reservation r JOIN meal_slot s ON s.id = r.slot_id "
                "WHERE r.lot_id = ? AND r.status = 'active' AND (s.plan_id IS NOT ? OR ? IS NULL) AND s.date_on >= ?",
                (lot["id"], exclude_plan, exclude_plan, (self.core.today() - dt.timedelta(days=1)).isoformat())).fetchone()[0]
            free = lot["qty"] - reserved
            if free <= 1e-9:
                continue
            ing = self.core.catalog.get(lot["ingredient_id"]) if lot["ingredient_id"] else None
            pool.append({"id": lot["id"], "ing": lot["ingredient_id"], "qty": free, "from": dt.date.min,
                         "bb": self.pantry.effective_bb(lot, ing), "kind": lot["kind"]})
        return pool

    def _shelf_days(self, ing: Mapping[str, Any]) -> int:
        return int(ing.get("shelf_life_days") or 7)

    def _simulate(self, slots: list[dict[str, Any]], recipes: dict[str, dict[str, Any]], pool: list[dict[str, Any]],
                  trip_dates: list[str], stock_staples: set[str] | None = None) -> dict[str, Any]:
        pool_copies = [dict(p) for p in pool]
        by_ing: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
        by_id: dict[str, dict[str, Any]] = {}
        for p in pool_copies:
            by_ing[p["ing"]].append(p)
            by_id[p["id"]] = p
        if stock_staples is None:
            stock_staples = {l["ingredient_id"] for l in self.pantry.lots() if l["staple_level"] in ("full", "low")}
        allocations: dict[str, list[dict[str, Any]]] = defaultdict(list)
        trip_needs: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        staples_missing: set[str] = set()
        freshness, early = [], []
        trips = [_d(t) for t in trip_dates]
        for slot in sorted(slots, key=lambda s: (s["date"], MEAL_ORDER[s["meal_type"]])):
            day = _d(slot["date"])
            if slot["lot_id"]:
                p = by_id.get(slot["lot_id"])
                if p:
                    take = min(p["qty"], slot["servings"])
                    p["qty"] -= take
                    allocations[slot["key"]].append({"ing": None, "source": p["id"], "qty": take})
                continue
            recipe = recipes.get(slot["recipe_id"]) if slot["recipe_id"] else None
            if recipe is None:
                continue
            if slot.get("batch_role") == "eat":
                # Ingredients are already accounted for on the linked batch cook slot.
                continue
            cook_servings = float(slot["batch_total_servings"]) if slot.get("batch_role") == "cook" and slot.get("batch_total_servings") else slot["servings"]
            for item in recipe["ingredients"]:
                ing = item["ingredient"]
                if item["is_optional"]:
                    continue
                if ing["is_staple"]:
                    if ing["id"] not in stock_staples:
                        staples_missing.add(ing["id"])
                    continue
                need = item["qty_per_serving"] * cook_servings
                if need <= 1e-9:
                    continue
                usable = sorted((p for p in by_ing.get(ing["id"], ()) if p["qty"] > 1e-9 and p["from"] <= day
                                 and (p["bb"] is None or p["bb"] >= day)),
                                key=lambda p: (p["bb"] or dt.date.max, p["id"]))
                for p in usable:
                    if need <= 1e-9:
                        break
                    take = min(p["qty"], need)
                    p["qty"] -= take
                    need -= take
                    alloc = {"ing": ing["id"], "source": p["id"], "qty": take}
                    if p["id"].startswith("trip"):
                        alloc["trip"] = int(p["id"][4:].split(":")[0])
                    allocations[slot["key"]].append(alloc)
                if need <= 1e-6:
                    continue
                before = [i for i, t in enumerate(trips) if t <= day]
                if not before:
                    early.append({"date": slot["date"], "ingredient": ing["name"]})
                    before = [0]
                shelf = self._shelf_days(ing)
                fresh = [i for i in before if (day - trips[i]).days <= shelf]
                index = max(fresh) if fresh else max(before)
                if not fresh:
                    freshness.append({"date": slot["date"], "ingredient": ing["name"], "ingredient_id": ing["id"]})
                trip_needs[index][ing["id"]] += need
                allocations[slot["key"]].append({"ing": ing["id"], "source": f"trip{index}:{ing['id']}", "qty": need, "trip": index})
        return {"allocations": allocations, "trip_needs": trip_needs, "staples_missing": staples_missing,
                "freshness": freshness, "early": early}

    def _optimize_trip(self, day: dt.date, needs: dict[str, float], staples: set[str], stores: dict[str, int],
                       preferred: list[str], max_stores: int) -> dict[str, Any]:
        items: list[Need] = []
        for ing_id, qty in sorted(needs.items()):
            ing = self.core.catalog.get(ing_id)
            shelf = self._shelf_days(ing)
            risk = 0.02 if shelf >= 60 else 0.7 if shelf <= 5 else 0.35 if shelf <= 14 else 0.1
            if ing.get("freezer_days"):
                risk *= 0.5
            unit_value = (ing.get("price_cents") or 0) / (1 if ing["base_unit"] == "pc" else 1000)
            items.append(Need(ing_id, ing["name"], qty, ing["base_unit"], risk, unit_value,
                              self.shopping.price_options(ing, day, stores)))
        result = optimize(items, stores, max_stores=max_stores, preferred=preferred) if items else \
            {"stores": [], "choices": [], "total_cents": 0, "visit_cents": 0, "waste_cents": 0, "unpriced": [], "alternatives": [], "input_hash": None}
        choices: list[dict[str, Any]] = []
        for choice in result["choices"]:
            ing = self.core.catalog.get(choice.key)
            need = next(n for n in items if n.key == choice.key)
            packs = [{"label": o.label, "count": c if o.pack_qty else None, "pack_qty": o.pack_qty, "source": o.source,
                      "offer_id": o.offer_id, "price_cents": o.price_cents, "regular_price_cents": o.regular_price_cents}
                     for o, c in choice.packs]
            offer_savings = sum(
                max(0, (o.regular_price_cents - o.price_cents) * (c if o.pack_qty else 1))
                for o, c in choice.packs if o.source == "offer" and o.regular_price_cents
            )
            source = choice.packs[0][0].source if choice.packs else "none"
            confidence = choice.packs[0][0].confidence if choice.packs else "none"
            choices.append({
                "ingredient_id": ing["id"], "name": ing["name"], "section": ing.get("section") or "Drogerie & Sonstiges",
                "store": choice.store, "need_qty": need.need_qty, "purchase_qty": choice.purchase_qty,
                "surplus_qty": max(0.0, choice.purchase_qty - need.need_qty), "base_unit": ing["base_unit"],
                "pack_count": sum(p["count"] or 0 for p in packs) or None,
                "pack_qty": packs[0]["pack_qty"] if len(packs) == 1 else None, "price_cents": round(choice.price_cents) if not choice.unpriced else None,
                "price_source": source, "price_confidence": confidence, "packs": packs, "check_at_home": False,
                "offer_savings_cents": round(offer_savings),
                "offer": next(({"name": p["label"], "offer_id": p["offer_id"], "price": eur(p["price_cents"])} for p in packs if p["source"] == "offer"), None),
            })
        for ing_id in sorted(staples):
            ing = self.core.catalog.get(ing_id)
            price = None
            if ing.get("price_cents") and ing.get("pack_qty"):
                price = round(ing["price_cents"] / (1 if ing["base_unit"] == "pc" else 1000) * ing["pack_qty"])
            main = result["stores"][0] if result["stores"] else (preferred[0] if preferred else ANY)
            choices.append({"ingredient_id": ing_id, "name": ing["name"], "section": ing.get("section") or "Gewürze & Öle",
                            "store": main, "need_qty": 0, "purchase_qty": ing.get("pack_qty") or 1, "surplus_qty": 0,
                            "base_unit": ing["base_unit"], "pack_count": 1, "pack_qty": ing.get("pack_qty"), "price_cents": price,
                            "price_source": "estimate", "price_confidence": "low", "packs": [], "check_at_home": True, "offer": None})
        return {"date": day.isoformat(), "stores": result["stores"], "choices": choices,
                "total_cents": sum(int(c["price_cents"] or 0) for c in choices if not c["check_at_home"]),
                "visit_cents": result["visit_cents"], "waste_cents": result.get("waste_cents", 0),
                "unpriced": [self.core.catalog.get(k)["name"] for k in result["unpriced"]],
                "alternatives": result.get("alternatives", []), "input_hash": result.get("input_hash")}

    def _offer_nutrition_map(self, trip_results: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Map ingredient_id -> product nutrition per 100g from matched supermarket offers."""
        offer_ids = {c["offer"]["offer_id"] for t in trip_results for c in t["choices"]
                     if c.get("offer") and c["offer"].get("offer_id")}
        if not offer_ids:
            return {}
        _, all_offers = self.core.offers.store.all_offers()
        by_oid = {o["id"]: o["nutrition"] for o in all_offers if o["id"] in offer_ids and o.get("nutrition")}
        nutr_by_ing: dict[str, dict[str, Any]] = {}
        for t in trip_results:
            for c in t["choices"]:
                oid = (c.get("offer") or {}).get("offer_id")
                if oid and oid in by_oid and c["ingredient_id"] not in nutr_by_ing:
                    nutr_by_ing[c["ingredient_id"]] = by_oid[oid]
        return nutr_by_ing

    def _proposal(self, req, plan_id, revision, slots, recipes, trip_dates, trip_results, final, warnings, restrictions) -> dict[str, Any]:
        unit_cost: dict[tuple[int, str], float] = {}
        for index, trip in enumerate(trip_results):
            for c in trip["choices"]:
                if c["price_cents"] and c["purchase_qty"]:
                    unit_cost[(index, c["ingredient_id"])] = c["price_cents"] / c["purchase_qty"]
        offer_nutrition = self._offer_nutrition_map(trip_results)
        used_offer_nutrition = False
        meals = []
        open_slots = []
        nutrition_by_day: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        for slot in slots:
            entry = {"date": slot["date"], "day": self.core.day_label(slot["date"]), "meal_type": slot["meal_type"],
                     "meal": MEAL_LABEL[slot["meal_type"]], "servings": slot["servings"], "source": slot["source"]}
            if slot["source"] == "skip":
                entry["recipe"] = None
                entry["note"] = "nichts geplant"
                meals.append(entry)
                continue
            if slot["source"] == "done":
                entry.update(recipe=slot["label"], note="gekocht" if slot["reason"] == "cooked" else "ausgelassen")
                meals.append(entry)
                continue
            if slot["lot_id"]:
                lot = self.core.conn.execute("SELECT label FROM lot WHERE id = ?", (slot["lot_id"],)).fetchone()
                entry.update(recipe=lot["label"] if lot else "Reste", leftover=True, reason=slot["reason"])
                meals.append(entry)
                continue
            if not slot["recipe_id"]:
                entry["recipe"] = None
                open_slots.append({"date": slot["date"], "meal_type": slot["meal_type"]})
                meals.append(entry)
                continue
            recipe = recipes[slot["recipe_id"]]
            is_prep_only = slot.get("batch_role") == "cook" and not slot.get("eat_on_cook_day", True)
            summary_servings = float(slot["batch_total_servings"]) if slot.get("batch_role") == "cook" and slot.get("batch_total_servings") else slot["servings"]
            summary = self.recipes.recipe_summary(recipe, summary_servings, offer_nutrition=offer_nutrition)
            if summary.get("used_offer_nutrition"):
                used_offer_nutrition = True
            cost = sum(a["qty"] * unit_cost.get((a.get("trip", -1), a["ing"]), 0) for a in final["allocations"][slot["key"]] if a.get("trip") is not None)
            from_pantry = [a for a in final["allocations"][slot["key"]] if a.get("trip") is None and a["ing"]]
            entry.update(recipe=recipe["name"], recipe_id=recipe["id"], reason=slot["reason"], time_min=summary["time_min"],
                         per_serving=summary["per_serving"], est_cost_cents=round(cost),
                         uses_pantry=sorted({self.core.catalog.get(a["ing"])["name"] for a in from_pantry}))
            if slot.get("batch_id"):
                entry["batch_id"] = slot["batch_id"]
                entry["batch_role"] = slot["batch_role"]
                if slot.get("batch_role") == "cook":
                    entry["batch_servings"] = summary_servings
                    if is_prep_only:
                        entry["prep_only"] = True
                elif slot.get("cooked_on"):
                    entry["cooked_on"] = slot["cooked_on"]
            reasons = self.recipes.recipe_violations(recipe, restrictions)
            if reasons:
                entry["violations"] = reasons
            unknown = self.recipes.recipe_unknowns(recipe, restrictions)
            if unknown:
                entry["unchecked_ingredients"] = unknown
            if not is_prep_only:
                for k, v in summary["per_serving"].items():
                    nutrition_by_day[slot["date"]][k] += v
                slot_budget = (req.get("meal_macro_budgets") or {}).get(slot["meal_type"])
                if slot_budget:
                    b_issues = self._eval_meal_budget(summary["per_serving"], slot_budget)
                    entry["macro_budget"] = {"status": "ok" if not b_issues else "mismatch", "issues": b_issues}
                    if b_issues:
                        warnings.append(
                            f"{self.core.day_label(slot['date'])} {MEAL_LABEL[slot['meal_type']]} ({recipe['name']}): "
                            f"Makro-Budget verfehlt ({', '.join(b_issues)})."
                        )
            meals.append(entry)

        shopping: list[dict[str, Any]] = []
        for index, trip in enumerate(trip_results):
            by_store: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for c in trip["choices"]:
                by_store[c["store"]].append(c)
            for store, items in sorted(by_store.items()):
                label = store or "Supermarkt deiner Wahl"
                shopping.append({
                    "trip_index": index, "date": trip["date"], "day": self.core.day_label(trip["date"]), "store": label,
                    "total": eur(sum(i["price_cents"] or 0 for i in items if not i["check_at_home"])),
                    "total_note": "ohne Posten 'zu Hause prüfen'" if any(i["check_at_home"] for i in items) else None,
                    "total_cents": sum(i["price_cents"] or 0 for i in items if not i["check_at_home"]),
                    "items": [self._item_view(i) for i in sorted(items, key=lambda i: (i["check_at_home"], i["section"], i["name"]))],
                })
        food = sum(t["total_cents"] for t in trip_results)
        offers_used = sum(1 for t in trip_results for c in t["choices"] if not c["check_at_home"] and c["price_source"] == "offer")
        offer_savings_cents = sum(c.get("offer_savings_cents", 0) for t in trip_results for c in t["choices"] if not c["check_at_home"])
        budget = req.get("budget_cents")
        stores_used = sorted({s["store"] for s in shopping})
        totals: dict[str, Any] = {
            "food_cents": food, "food": eur(food), "stores": stores_used, "shopping_trips": len(shopping),
            "unpriced": sorted({u for t in trip_results for u in t["unpriced"]}),
            "budget": eur(budget) if budget else None,
            "over_budget_cents": max(0, food - budget) if budget else 0,
            "estimated_share": self._estimate_share(trip_results),
            "offers_used": offers_used,
        }
        if offer_savings_cents > 0:
            totals["offer_savings_cents"] = offer_savings_cents
            totals["offer_savings"] = eur(offer_savings_cents)
        alternatives = []
        for index, trip in enumerate(trip_results):
            for alt in trip["alternatives"]:
                alternatives.append({"date": trip["date"], "stores": alt["stores"],
                                     "food_difference": ("+" if alt["delta_cents"] >= 0 else "−") + eur(abs(alt["delta_cents"]))})
        ask_user: list[dict[str, Any]] = []
        hh = self.core.household()
        if not self.core.store_rows() and not hh["stores_asked"]:
            chains = self.core.offers.chains()
            ask_user.append({"question": "In welchen Supermärkten kaufst du normalerweise ein? Dann plane ich nur mit diesen.",
                             "options": chains[:8], "save_with": "manage_household(stores=[...])"})
        for item in final["early"]:
            warnings.append(f"{item['ingredient']} für {self.core.day_label(item['date'])} wird vor dem ersten Einkauf gebraucht und fehlt.")
        for item in final["freshness"]:
            warnings.append(f"{item['ingredient']} hält vermutlich nicht bis {self.core.day_label(item['date'])} – einfrieren oder später kaufen.")
        nutrition = self._nutrition_check(nutrition_by_day, req["meal_types"], used_offer_nutrition=used_offer_nutrition)
        warnings += nutrition.pop("warnings")
        proposal = {
            "proposal_id": f"{plan_id}.r{revision}", "plan_id": plan_id, "revision": revision,
            "period": {"start": req["start_on"], "end": (_d(req["start_on"]) + dt.timedelta(days=req["days"] - 1)).isoformat()},
            "meals": meals, "open_slots": open_slots, "shopping": shopping, "totals": totals,
            "alternatives": alternatives, "nutrition": nutrition, "warnings": list(dict.fromkeys(warnings)), "ask_user": ask_user,
            "_internal": {"slots": slots, "allocations": {k: v for k, v in final["allocations"].items()}, "trip_results": trip_results,
                          "trip_dates": trip_dates},
        }
        if open_slots:
            proposal["planning_context"] = self._planning_context(req, restrictions)
        return proposal

    def _planning_context(self, req: dict[str, Any], restrictions: list[dict[str, Any]]) -> dict[str, Any]:
        """Context for the agent to propose recipes that hit current offers, pantry stock, rules and targets in one shot."""
        today = self.core.today()
        stock = self.pantry.stock_map(today)
        expiring, available = [], []
        for ing_id, info in stock.items():
            if info["qty"] <= 0:
                continue
            ing = self.core.catalog.get(ing_id)
            label = f"{fmt_qty(info['qty'], ing['base_unit'])} {ing['name']}"
            if info["bb"] and (info["bb"] - today).days <= 5:
                expiring.append({"item": label, "until": self.core.day_label(info["bb"])})
            else:
                available.append(label)
        prefs = self.core.preferences()
        targets = [
            {"member": r["member"], "nutrient": r["nutrient"], "daily_min": r["daily_min"], "daily_max": r["daily_max"]}
            for r in self.core.conn.execute(
                "SELECT m.name AS member, t.nutrient, t.daily_min, t.daily_max FROM nutrition_target t JOIN member m ON m.id = t.member_id")
        ]
        return {
            "top_offers": self.core.offer_highlights(_d(req["start_on"]), stores=req.get("stores_only"), limit=10),
            "pantry_expiring": expiring[:8],
            "pantry_available": sorted(available)[:12],
            "restrictions": [f"{r['kind']}: {r['value']}" for r in restrictions],
            "dislikes": [p["value"] for p in prefs if p["weight"] < 0],
            "likes": [p["value"] for p in prefs if p["weight"] > 0],
            "nutrition_targets": targets,
        }

    def _estimate_share(self, trip_results: list[dict[str, Any]]) -> str:
        total = sum(c["price_cents"] or 0 for t in trip_results for c in t["choices"] if not c["check_at_home"])
        estimated = sum(c["price_cents"] or 0 for t in trip_results for c in t["choices"]
                        if not c["check_at_home"] and c["price_source"] == "estimate")
        if not total:
            return "keine Preise"
        return f"{round(100 * estimated / total)} % Schätzpreise"

    def _item_view(self, c: dict[str, Any]) -> dict[str, Any]:
        unit = c["base_unit"]
        if c["check_at_home"]:
            return {"name": c["name"], "buy": "1 Packung, nur falls nicht mehr zu Hause", "check_at_home": True,
                    "price_if_needed": eur(c["price_cents"]) if c["price_cents"] else None, "in_total": False, "section": c["section"]}
        if c["pack_count"] and c["packs"] and c["packs"][0]["label"].endswith("(lose)"):
            buy = f"{c['pack_count']} Stück (lose)"
        elif c["pack_count"] and c["pack_qty"]:
            buy = f"{c['pack_count']} × {fmt_qty(c['pack_qty'], unit)}"
        elif c["pack_count"] and c["packs"]:
            buy = " + ".join(f"{p['count']} × {fmt_qty(p['pack_qty'], unit)}" for p in c["packs"] if p["count"])
        else:
            buy = fmt_qty(c["purchase_qty"], unit)
        view = {"name": c["name"], "buy": buy, "need": fmt_qty(c["need_qty"], unit), "section": c["section"],
                "price": eur(c["price_cents"]) if c["price_cents"] is not None else "unbekannt",
                "price_source": {"offer": "Angebot", "history": "zuletzt bezahlt", "estimate": "Schätzung", "none": "ohne Preis"}[c["price_source"]]}
        if c["offer"]:
            view["offer"] = c["offer"]["name"]
        if c["surplus_qty"] > 1e-6:
            view["surplus"] = f"{fmt_qty(c['surplus_qty'], unit)} bleiben übrig"
        return view

    def _nutrition_check(self, by_day: dict[str, dict[str, float]], meal_types: list[str], *,
                         used_offer_nutrition: bool = False) -> dict[str, Any]:
        share = sum(MEAL_SHARE[m] for m in meal_types)
        targets = [dict(r) for r in self.core.conn.execute(
            "SELECT m.name, m.portion_factor, t.nutrient, t.daily_min, t.daily_max FROM nutrition_target t JOIN member m ON m.id = t.member_id")]
        days = [d for d, v in by_day.items() if v]
        avg = {k: round(sum(by_day[d][k] for d in days) / len(days), 1) for k in ("kcal", "protein_g", "carbs_g", "fat_g")} if days else {}
        checks, warnings = [], []
        for t in targets:
            if not avg:
                break
            planned = avg[t["nutrient"]] * t["portion_factor"]
            expected_min = t["daily_min"] * share if t["daily_min"] else None
            expected_max = t["daily_max"] * share if t["daily_max"] else None
            status = "ok"
            if expected_min and planned < 0.85 * expected_min:
                status = "zu niedrig"
                warnings.append(f"{t['name']}: geplante Mahlzeiten liefern Ø {planned:.0f} {t['nutrient'].replace('_g', ' g')} – "
                                f"anteilig wären ~{expected_min:.0f} nötig ({round(share * 100)} % des Tagesziels).")
            if expected_max and planned > 1.15 * expected_max:
                status = "zu hoch"
                warnings.append(f"{t['name']}: Ø {planned:.0f} {t['nutrient']} liegt über dem anteiligen Maximum ~{expected_max:.0f}.")
            checks.append({"member": t["name"], "nutrient": t["nutrient"], "planned_per_day": round(planned, 1),
                           "target_share": round(expected_min or expected_max or 0, 1), "status": status})
        source = ("Richtwerte aus Katalog + Produktangaben aus Angeboten"
                  if used_offer_nutrition else "Richtwerte aus Katalog/Angeboten, keine Produktangaben")
        return {"per_person_per_day_avg": avg, "meal_share_of_day": round(share, 2), "targets": checks, "warnings": warnings,
                "source": source}

    def _proposal_envelope(self, proposal: dict[str, Any], revised: bool = False) -> dict[str, Any]:
        meals = [m for m in proposal["meals"] if m.get("recipe")]
        totals = proposal["totals"]
        stores = ", ".join(totals["stores"]) or "–"
        start, end = proposal["period"]["start"], proposal["period"]["end"]
        summary = (f"{'Überarbeiteter ' if revised else ''}Vorschlag {self.core.day_label(start)}–{self.core.day_label(end)}: {len(meals)} Mahlzeiten, "
                   f"Einkauf bei {stores} für ca. {totals['food']}.")
        if totals.get("offer_savings_cents"):
            summary += f" Spart {totals['offer_savings']} durch {totals['offers_used']} Angebote."
        using = [m for m in meals if m.get("uses_pantry")]
        if using:
            summary += f" {len(using)} Gerichte nutzen Vorrat."
        next_actions = []
        if proposal["open_slots"]:
            summary += f" {len(proposal['open_slots'])} Termine noch ohne Gericht."
            next_actions.append(action(
                "revise_plan",
                "ZUERST: Für die offenen Termine passende Gerichte anhand data.planning_context (top_offers, pantry_expiring, "
                "restrictions, nutrition_targets) vorschlagen und mit replace_meals=[{date, meal_type, recipe:{name, servings, "
                "ingredients:[\"200 g Hähnchenbrust\", …]}}] eintragen – gern Zutaten teilen, damit weniger übrig bleibt. "
                "Danach dem Nutzer den vollständigen Plan zeigen.",
                {"proposal_id": proposal["proposal_id"]}))
        next_actions.append(action("confirm_plan", "Erst wenn der Nutzer dem gezeigten Plan zugestimmt hat",
                                   {"proposal_id": proposal["proposal_id"]}, consent=True))
        next_actions.append(action("revise_plan", "Wenn der Nutzer Gerichte, Tage, Läden oder Budget ändern möchte",
                                   {"proposal_id": proposal["proposal_id"]}))
        return envelope(summary, proposal, next_actions=next_actions, ask_user=proposal["ask_user"],
                        warnings=proposal["warnings"],
                        display_hint="Erst Gerichte nach Tagen (mit Grund, z. B. 'verwertet Spinat'), dann Einkauf je Laden mit Summe; "
                                     "Schätzpreise als 'ca.' kennzeichnen; Alternativen nur kurz erwähnen")

    # --- materialize -----------------------------------------------------------------------------
    def _materialize(self, plan_id: str, proposal: dict[str, Any], internal: dict[str, Any], today: dt.date) -> None:
        now = utc_now()
        slot_ids: dict[str, str] = {}
        for slot in internal["slots"]:
            if slot["source"] in ("skip", "done") or (not slot["recipe_id"] and not slot["lot_id"]):
                continue
            if slot["date"] < today.isoformat():
                continue
            slot_id = new_id("slot")
            slot_ids[slot["key"]] = slot_id
            mat_servings = (
                float(slot["batch_total_servings"])
                if slot.get("batch_role") == "cook" and slot.get("batch_total_servings")
                else slot["servings"]
            )
            self.core.conn.execute(
                "INSERT INTO meal_slot (id, plan_id, date_on, meal_type, recipe_id, lot_id, servings, note, batch_id, batch_role, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (slot_id, plan_id, slot["date"], slot["meal_type"], slot["recipe_id"], slot["lot_id"], mat_servings,
                 slot["reason"], slot.get("batch_id"), slot.get("batch_role"), now, now),
            )
        item_ids: dict[str, str] = {}
        for index, trip in enumerate(internal["trip_results"]):
            by_store: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for c in trip["choices"]:
                by_store[c["store"]].append(c)
            for store, items in by_store.items():
                store_row = self.core.conn.execute("SELECT id FROM store WHERE name = ?", (store,)).fetchone() if store else None
                trip_id = new_id("trip")
                self.core.conn.execute(
                    "INSERT INTO shopping_trip (id, plan_id, store_id, store_name, planned_on, estimated_total_cents, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (trip_id, plan_id, store_row["id"] if store_row else None, store or None, trip["date"],
                     sum(i["price_cents"] or 0 for i in items if not i["check_at_home"]), now, now))
                for c in items:
                    item_id = new_id("item")
                    snapshot = jdumps(c["offer"] | {"packs": c["packs"]}) if c["offer"] else None
                    rationale = self._rationale(c)
                    self.core.conn.execute(
                        "INSERT INTO shopping_item (id, trip_id, ingredient_id, need_qty, purchase_qty, surplus_qty, pack_count, pack_qty, "
                        "est_price_cents, price_source, price_confidence, offer_snapshot, rationale, check_at_home) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (item_id, trip_id, c["ingredient_id"], c["need_qty"], c["purchase_qty"], c["surplus_qty"], c["pack_count"],
                         c["pack_qty"], c["price_cents"], c["price_source"], c["price_confidence"], snapshot, rationale, int(c["check_at_home"])))
                    if not c["check_at_home"]:
                        item_ids[f"trip{index}:{c['ingredient_id']}"] = item_id
        for key, allocations in internal["allocations"].items():
            slot_id = slot_ids.get(key)
            if not slot_id:
                continue
            for a in allocations:
                if a["qty"] <= 1e-9:
                    continue
                ing = a["ing"]
                if a["source"].startswith("trip"):
                    item_id = item_ids.get(a["source"])
                    if item_id:
                        self.core.conn.execute("INSERT INTO reservation (id, slot_id, ingredient_id, shopping_item_id, qty) VALUES (?,?,?,?,?)",
                                               (new_id("res"), slot_id, ing, item_id, a["qty"]))
                else:
                    lot = self.core.conn.execute("SELECT ingredient_id FROM lot WHERE id = ?", (a["source"],)).fetchone()
                    if lot is None:
                        continue
                    self.core.conn.execute("INSERT INTO reservation (id, slot_id, ingredient_id, lot_id, qty) VALUES (?,?,?,?,?)",
                                           (new_id("res"), slot_id, lot["ingredient_id"] or self.core.leftover_ingredient(), a["source"], a["qty"]))

    @staticmethod
    def _rationale(c: dict[str, Any]) -> str:
        parts = []
        if c["offer"]:
            parts.append(f"Angebot: {c['offer']['name']} für {c['offer']['price']}")
        elif c["price_source"] == "history":
            parts.append("Preis vom letzten Einkauf")
        elif c["price_source"] == "estimate":
            parts.append("Schätzpreis")
        if c["surplus_qty"] > 1e-6:
            parts.append(f"Überschuss {fmt_qty(c['surplus_qty'], c['base_unit'])} geht in den Vorrat")
        return "; ".join(parts)
