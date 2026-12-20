"""Meal planning simulation, trip optimization, macro-budget checks, and shopping item formatting."""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from typing import Any, Mapping

from .core import KitchenBase
from .optimizer import ANY, Need, optimize
from .pantry import PantryService
from .shopping import ShoppingService
from .units import eur, fmt_qty

MEAL_ORDER = {"breakfast": 0, "lunch": 1, "snack": 2, "dinner": 3}
SKIP_WORDS = {"none", "nichts", "auswärts", "auswaerts", "frei", "skip", "kein", "keins", "-"}
LEFTOVER_WORDS = {"reste", "rest", "leftovers", "leftover", "resteessen"}
AUTO_WORDS = {"auto", "automatisch", "egal", "vorschlag", "irgendwas"}

_MACRO_BUDGET_KEYS = (
    "min_kcal", "max_kcal",
    "min_protein_g", "max_protein_g",
    "min_carbs_g", "max_carbs_g",
    "min_fat_g", "max_fat_g",
)

_MACRO_BUDGET_CHECKS = (
    ("min_kcal", "kcal", "min", "kcal"),
    ("max_kcal", "kcal", "max", "kcal"),
    ("min_protein_g", "protein_g", "min", "g Protein"),
    ("max_protein_g", "protein_g", "max", "g Protein"),
    ("min_carbs_g", "carbs_g", "min", "g Kohlenhydrate"),
    ("max_carbs_g", "carbs_g", "max", "g Kohlenhydrate"),
    ("min_fat_g", "fat_g", "min", "g Fett"),
    ("max_fat_g", "fat_g", "max", "g Fett"),
)


def parse_iso_date(value: str | dt.date) -> dt.date:
    return value if isinstance(value, dt.date) else dt.date.fromisoformat(value)


def normalize_meal_budgets(core: KitchenBase, raw: dict[str, Any] | None) -> dict[str, dict[str, float]]:
    if not raw:
        return {}
    out: dict[str, dict[str, float]] = {}
    for meal_name, limits in raw.items():
        if not isinstance(limits, dict):
            continue
        mt = core.meal_type(meal_name)
        clean: dict[str, float] = {}
        for k in _MACRO_BUDGET_KEYS:
            if limits.get(k) is not None:
                clean[k] = float(limits[k])
        if clean:
            out[mt] = clean
    return out


def eval_meal_budget(per_serving: Mapping[str, float], budget: Mapping[str, float]) -> list[str]:
    issues: list[str] = []
    for bkey, nkey, mode, unit in _MACRO_BUDGET_CHECKS:
        limit = budget.get(bkey)
        if limit is None:
            continue
        val = per_serving.get(nkey, 0.0)
        if mode == "min" and val < limit:
            issues.append(f"{val:.0f} < min {limit:.0f} {unit}")
        elif mode == "max" and val > limit:
            issues.append(f"{val:.0f} > max {limit:.0f} {unit}")
    return issues


def estimate_share(trip_results: list[dict[str, Any]]) -> str:
    total = sum(c["price_cents"] or 0 for t in trip_results for c in t["choices"] if not c["check_at_home"])
    estimated = sum(c["price_cents"] or 0 for t in trip_results for c in t["choices"]
                    if not c["check_at_home"] and c["price_source"] == "estimate")
    if not total:
        return "keine Preise"
    return f"{round(100 * estimated / total)} % Schätzpreise"


def item_view(c: dict[str, Any]) -> dict[str, Any]:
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
    view: dict[str, Any] = {
        "name": c["name"], "buy": buy, "need": fmt_qty(c["need_qty"], unit), "section": c["section"],
        "price": eur(c["price_cents"]) if c["price_cents"] is not None else "unbekannt",
        "price_source": {"offer": "Angebot", "history": "zuletzt bezahlt", "estimate": "Schätzung", "none": "ohne Preis"}[c["price_source"]],
    }
    if c["offer"]:
        view["offer"] = c["offer"]["name"]
    if c["surplus_qty"] > 1e-6:
        view["surplus"] = f"{fmt_qty(c['surplus_qty'], unit)} bleiben übrig"
    return view


def item_rationale(c: dict[str, Any]) -> str:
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


class PlanningSimulator:
    """Simulates multi-day inventory allocation and optimizes per-trip supermarket baskets."""

    def __init__(self, core: KitchenBase, pantry: PantryService, shopping: ShoppingService) -> None:
        self.core = core
        self.pantry = pantry
        self.shopping = shopping

    @staticmethod
    def shelf_days(ing: Mapping[str, Any]) -> int:
        return int(ing.get("shelf_life_days") or 7)

    def pool(self, exclude_plan: str | None) -> list[dict[str, Any]]:
        """Usable stock: lots minus reservations held by other plans."""
        result = []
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
            result.append({"id": lot["id"], "ing": lot["ingredient_id"], "qty": free, "from": dt.date.min,
                           "bb": self.pantry.effective_bb(lot, ing), "kind": lot["kind"]})
        return result

    def simulate(self, slots: list[dict[str, Any]], recipes: dict[str, dict[str, Any]], pool: list[dict[str, Any]],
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
        trips = [parse_iso_date(t) for t in trip_dates]
        for slot in sorted(slots, key=lambda s: (s["date"], MEAL_ORDER[s["meal_type"]])):
            day = parse_iso_date(slot["date"])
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
                continue
            cook_servings = (
                float(slot["batch_total_servings"])
                if slot.get("batch_role") == "cook" and slot.get("batch_total_servings")
                else slot["servings"]
            )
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
                shelf = self.shelf_days(ing)
                fresh = [i for i in before if (day - trips[i]).days <= shelf]
                index = max(fresh) if fresh else max(before)
                if not fresh:
                    freshness.append({"date": slot["date"], "ingredient": ing["name"], "ingredient_id": ing["id"]})
                trip_needs[index][ing["id"]] += need
                allocations[slot["key"]].append({"ing": ing["id"], "source": f"trip{index}:{ing['id']}", "qty": need, "trip": index})
        return {"allocations": allocations, "trip_needs": trip_needs, "staples_missing": staples_missing,
                "freshness": freshness, "early": early}

    def optimize_trip(self, day: dt.date, needs: dict[str, float], staples: set[str], stores: dict[str, int],
                      preferred: list[str], max_stores: int) -> dict[str, Any]:
        items: list[Need] = []
        for ing_id, qty in sorted(needs.items()):
            ing = self.core.catalog.get(ing_id)
            shelf = self.shelf_days(ing)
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

    def offer_nutrition_map(self, trip_results: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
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
