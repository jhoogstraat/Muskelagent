"""Proactive digest: expiry alerts, tonight's meals, thaw reminders, restock nudges, and offer highlights."""

from __future__ import annotations

import datetime as dt
from typing import Any

from .catalog import norm, violations
from .core import KitchenBase, MEAL_LABEL, action, envelope
from .db import utc_now
from .pantry import PantryService
from .shopping import ShoppingService
from .units import eur, fmt_qty


class DigestService:
    """Produces a structured, notification-ready daily/weekly kitchen digest."""

    def __init__(self, core: KitchenBase, pantry: PantryService, shopping: ShoppingService) -> None:
        self.core = core
        self.pantry = pantry
        self.shopping = shopping

    def get_proactive_digest(
        self,
        *,
        expiry_days: int = 2,
        include_offers: bool = True,
        offer_limit: int = 5,
    ) -> dict[str, Any]:
        def run() -> dict[str, Any]:
            today = self.core.today()
            tomorrow = today + dt.timedelta(days=1)
            alerts: list[dict[str, Any]] = []

            expiry_alerts = self._expiry_alerts(today, max(0, int(expiry_days)))
            alerts.extend(expiry_alerts)

            meals_today = self._meals_today_alerts(today)
            alerts.extend(meals_today)

            thaw_alerts = self._thaw_reminders(today, tomorrow)
            alerts.extend(thaw_alerts)

            restock_alerts = self._restock_alerts()
            alerts.extend(restock_alerts)

            offer_alerts = self._offer_highlight_alerts(today, max(1, min(20, int(offer_limit)))) if include_offers else []
            alerts.extend(offer_alerts)

            severity_rank = {"high": 3, "medium": 2, "low": 1}
            highest = max((severity_rank.get(a["severity"], 0) for a in alerts), default=0)
            priority = {3: "high", 2: "medium", 1: "low", 0: "none"}[highest]

            message = self._format_message(today, expiry_alerts, meals_today, thaw_alerts, restock_alerts, offer_alerts)
            has_alerts = bool(alerts)

            next_actions = []
            if expiry_alerts:
                exp_names = [a["data"]["name"] for a in expiry_alerts if a["data"].get("kind") == "raw" and not a["data"].get("expired")][:5]
                if exp_names:
                    next_actions.append(action("find_recipes", "Verwertung für bald Ablaufendes vorschlagen",
                                               {"ingredients": exp_names, "use_expiring": True}))
            if restock_alerts:
                supply_names = [a["data"]["name"] for a in restock_alerts if a["data"].get("type") == "supply"]
                if supply_names:
                    next_actions.append(action("update_shopping_list", "Fällige Haushaltsartikel auf die Liste setzen",
                                               {"add": supply_names}))

            summary = (
                f"{len(alerts)} Hinweise ({priority})" if has_alerts else "Alles entspannt – keine dringenden Hinweise."
            )
            payload = {
                "today": today.isoformat(),
                "weekday": self.core.day_label(today),
                "generated_at": utc_now(),
                "has_alerts": has_alerts,
                "priority": priority,
                "counts": {
                    "expiry": len(expiry_alerts),
                    "meals_today": len(meals_today),
                    "thaw": len(thaw_alerts),
                    "restock": len(restock_alerts),
                    "offers": len(offer_alerts),
                },
                "alerts": alerts,
                "message": message,
            }
            return envelope(summary, payload, next_actions=next_actions)

        return self.core.read(run)

    def _expiry_alerts(self, today: dt.date, expiry_days: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for lot in self.pantry.lots():
            if lot["staple_level"] is not None:
                continue
            free = lot["qty"] - lot["reserved"]
            if free <= 1e-6:
                continue
            ing = self.core.catalog.get(lot["ingredient_id"]) if lot["kind"] == "raw" and lot["ingredient_id"] else None
            bb = self.pantry.effective_bb(lot, ing)
            if bb is None:
                continue
            days_left = (bb - today).days
            if lot["kind"] == "prepared":
                if days_left <= 1:
                    expired = days_left < 0
                    label = lot["label"] or "Reste"
                    when = "abgelaufen" if expired else ("heute" if days_left == 0 else "morgen")
                    out.append({
                        "kind": "expiry",
                        "severity": "high" if days_left <= 0 else "medium",
                        "title": f"{label} ({when})",
                        "detail": f"{label} ({free:g} Portionen) – {when} verbrauchen.",
                        "data": {"kind": "prepared", "name": label, "portions": round(free, 2),
                                 "best_before_on": bb.isoformat(), "days_left": days_left, "expired": expired},
                    })
                continue
            if ing is None or days_left > expiry_days:
                continue
            expired = days_left < 0
            qty_str = fmt_qty(free, ing["base_unit"])
            when = "abgelaufen" if expired else ("läuft heute ab" if days_left == 0 else f"läuft {self.core.day_label(bb)} ab")
            hint = "prüfen oder entsorgen" if expired else (
                "kochen oder einfrieren" if ing.get("freezer_days") and lot["location"] != "freezer" else "bald verbrauchen"
            )
            out.append({
                "kind": "expiry",
                "severity": "high" if days_left <= 1 else "medium",
                "title": f"{ing['name']} {when}",
                "detail": f"{qty_str} {ing['name']} {when} — {hint}.",
                "data": {
                    "kind": "raw",
                    "name": ing["name"],
                    "qty": qty_str,
                    "location": lot["location"],
                    "best_before_on": bb.isoformat(),
                    "days_left": days_left,
                    "expired": expired,
                    "can_freeze": bool(ing.get("freezer_days") and lot["location"] != "freezer"),
                },
            })
        out.sort(key=lambda a: (a["data"]["days_left"], a["data"]["name"]))
        return out

    def _meals_today_alerts(self, today: dt.date) -> list[dict[str, Any]]:
        rows = self.core.conn.execute(
            "SELECT s.*, coalesce(rc.name, l.label) AS label FROM meal_slot s "
            "LEFT JOIN recipe rc ON rc.id = s.recipe_id LEFT JOIN lot l ON l.id = s.lot_id "
            "WHERE s.status = 'planned' AND s.date_on = ? ORDER BY s.meal_type",
            (today.isoformat(),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            meal_label = MEAL_LABEL.get(r["meal_type"], r["meal_type"])
            unbought = [
                self.core.catalog.get(row["ingredient_id"])["name"]
                for row in self.core.conn.execute(
                    "SELECT r.ingredient_id FROM reservation r JOIN shopping_item i ON i.id = r.shopping_item_id "
                    "WHERE r.slot_id = ? AND r.status = 'active' AND i.status = 'open'",
                    (r["id"],),
                )
            ]
            batch_role = r["batch_role"] if "batch_role" in r.keys() else None
            role_hint = " (Meal-Prep kochen)" if batch_role == "cook" else (" (vorgekocht)" if batch_role == "eat" else "")
            detail = f"Heute {meal_label}: {r['label']}{role_hint} ({r['servings']:g} Portionen)"
            if unbought:
                detail += f" — noch einkaufen: {', '.join(unbought)}"
            out.append({
                "kind": "meal_today",
                "severity": "medium" if unbought else "low",
                "title": f"Heute {meal_label}: {r['label']}",
                "detail": detail,
                "data": {
                    "date": r["date_on"],
                    "meal_type": r["meal_type"],
                    "meal": meal_label,
                    "recipe": r["label"],
                    "servings": r["servings"],
                    "batch_role": batch_role,
                    "unbought_ingredients": unbought,
                },
            })
        return out

    def _thaw_reminders(self, today: dt.date, tomorrow: dt.date) -> list[dict[str, Any]]:
        """Detect ingredients needed for tomorrow's planned meals that are currently in the freezer."""
        rows = self.core.conn.execute(
            "SELECT s.id, s.date_on, s.meal_type, s.recipe_id, s.servings, coalesce(rc.name, l.label) AS label "
            "FROM meal_slot s LEFT JOIN recipe rc ON rc.id = s.recipe_id LEFT JOIN lot l ON l.id = s.lot_id "
            "WHERE s.status = 'planned' AND s.date_on = ?",
            (tomorrow.isoformat(),),
        ).fetchall()
        if not rows:
            return []
        lots = self.pantry.lots()
        freezer_by_ing: dict[str, float] = {}
        non_freezer_by_ing: dict[str, float] = {}
        for lot in lots:
            if lot["kind"] != "raw" or not lot["ingredient_id"] or lot["staple_level"] is not None:
                continue
            if lot["qty"] <= 1e-6:
                continue
            iid = lot["ingredient_id"]
            if lot["location"] == "freezer":
                freezer_by_ing[iid] = freezer_by_ing.get(iid, 0.0) + lot["qty"]
            else:
                non_freezer_by_ing[iid] = non_freezer_by_ing.get(iid, 0.0) + lot["qty"]

        out: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for slot in rows:
            if not slot["recipe_id"]:
                continue
            # Skip eat-only batch slots (already cooked)
            if "batch_role" in slot.keys() and slot["batch_role"] == "eat":
                continue
            ris = self.core.conn.execute(
                "SELECT ingredient_id, qty_per_serving FROM recipe_ingredient WHERE recipe_id = ? AND is_optional = 0",
                (slot["recipe_id"],),
            ).fetchall()
            for ri in ris:
                iid = ri["ingredient_id"]
                need = ri["qty_per_serving"] * slot["servings"]
                if need <= 1e-9:
                    continue
                if freezer_by_ing.get(iid, 0.0) > 1e-6 and non_freezer_by_ing.get(iid, 0.0) + 1e-6 < need:
                    key = (iid, slot["id"])
                    if key in seen:
                        continue
                    seen.add(key)
                    ing = self.core.catalog.get(iid)
                    qty_str = fmt_qty(min(need, freezer_by_ing[iid]), ing["base_unit"])
                    out.append({
                        "kind": "thaw",
                        "severity": "medium",
                        "title": f"{ing['name']} auftauen für morgen",
                        "detail": f"{qty_str} {ing['name']} für morgen ({slot['label']}) aus dem Tiefkühler holen.",
                        "data": {
                            "ingredient": ing["name"],
                            "qty": qty_str,
                            "for_recipe": slot["label"],
                            "for_date": slot["date_on"],
                            "meal": MEAL_LABEL.get(slot["meal_type"], slot["meal_type"]),
                        },
                    })
        return out

    def _restock_alerts(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in self.shopping.restock_preview():
            out.append({
                "kind": "restock",
                "severity": "medium" if item.get("reason") in ("leer", "überfällig") else "low",
                "title": f"{item['name']} nachkaufen",
                "detail": f"{item['name']} ({item.get('reason', 'bald fällig')}) bald nachkaufen.",
                "data": {"type": "supply", **item},
            })
        for lot in self.pantry.lots():
            if lot["staple_level"] in ("low", "empty") and lot["ingredient_id"]:
                ing = self.core.catalog.get(lot["ingredient_id"])
                state = "leer" if lot["staple_level"] == "empty" else "fast leer"
                out.append({
                    "kind": "restock",
                    "severity": "medium" if lot["staple_level"] == "empty" else "low",
                    "title": f"{ing['name']} ist {state}",
                    "detail": f"Grundzutat {ing['name']} ist {state}.",
                    "data": {"type": "staple", "name": ing["name"], "level": lot["staple_level"]},
                })
        return out

    def _offer_highlight_alerts(self, today: dt.date, limit: int) -> list[dict[str, Any]]:
        active = self.core.offers.active_offers(on=today)
        if not active:
            return []
        saved_recipe_ings = {
            r["ingredient_id"]
            for r in self.core.conn.execute("SELECT DISTINCT ingredient_id FROM recipe_ingredient WHERE is_optional = 0")
        }
        has_protein_target = bool(
            self.core.conn.execute("SELECT 1 FROM nutrition_target WHERE nutrient = 'protein_g' AND daily_min IS NOT NULL").fetchone()
        )
        store_rows = self.core.store_rows()
        avoided = {norm(r["name"]) for r in store_rows if r["stance"] == "avoid"}
        preferred = {norm(r["name"]) for r in store_rows if r["stance"] == "preferred"}
        restrictions = self.core.restrictions()

        scored: list[tuple[float, dict[str, Any]]] = []
        seen_names: set[str] = set()
        for o in active:
            if avoided and o["_norm_store"] in avoided:
                continue
            ing = self.core.catalog.get(o["ingredient_id"]) if o["ingredient_id"] else None
            if restrictions and ing and violations(ing, restrictions):
                continue
            matches_recipe = bool(o["ingredient_id"] and o["ingredient_id"] in saved_recipe_ings)
            protein = (o["nutrition"] or {}).get("protein_g")
            per_euro = None
            if protein and o["pack_amount"] and o["price_cents"] and o["pack_unit"] in ("g", "ml"):
                per_euro = round(protein * o["pack_amount"] / 100 / (o["price_cents"] / 100), 1)
            disc = None
            if o["price_cents"] and o["regular_price_cents"] and o["regular_price_cents"] > o["price_cents"]:
                disc = round(100 * (1 - o["price_cents"] / o["regular_price_cents"]))

            # Only highlight offers that either match saved recipes, have strong protein/€, or strong discount
            if not matches_recipe and (per_euro is None or per_euro < (30 if has_protein_target else 40)) and (disc is None or disc < 25):
                continue
            dedup_key = f"{o['store']}:{o['name']}"
            if dedup_key in seen_names:
                continue
            seen_names.add(dedup_key)

            score = (
                (50.0 if matches_recipe else 0.0)
                + (per_euro or 0.0) * (1.2 if has_protein_target else 0.6)
                + (disc or 0.0) * 0.8
                + (15.0 if o["_norm_store"] in preferred else 0.0)
            )
            reasons = []
            if matches_recipe and ing:
                reasons.append(f"passt zu gespeicherten Rezepten ({ing['name']})")
            if per_euro:
                reasons.append(f"{per_euro:g} g Protein/€")
            if disc:
                reasons.append(f"-{disc}%")
            price_str = eur(o["price_cents"]) if o["price_cents"] is not None else "?"
            scored.append((score, {
                "kind": "offer_highlight",
                "severity": "low",
                "title": f"{o['store']}: {o['name']} ({price_str})",
                "detail": f"{o['store']}: {o['name']} für {price_str}" + (f" ({', '.join(reasons)})" if reasons else ""),
                "data": {
                    "store": o["store"],
                    "name": o["name"],
                    "price": price_str,
                    "discount_pct": disc,
                    "protein_per_euro_g": per_euro,
                    "matches_saved_recipe": matches_recipe,
                    "ingredient": ing["name"] if ing else None,
                    "valid_until": o["valid_until"][:10] if o["valid_until"] else None,
                },
            }))

        scored.sort(key=lambda pair: (-pair[0], pair[1]["title"]))
        return [item for _, item in scored[:limit]]

    def _format_message(
        self,
        today: dt.date,
        expiry: list[dict[str, Any]],
        meals_today: list[dict[str, Any]],
        thaw: list[dict[str, Any]],
        restock: list[dict[str, Any]],
        offers: list[dict[str, Any]],
    ) -> str:
        sections: list[str] = []
        if expiry:
            lines = "\n".join(f"• {a['detail']}" for a in expiry)
            sections.append(f"⏰ Bald fällig:\n{lines}")
        if thaw:
            lines = "\n".join(f"• {a['detail']}" for a in thaw)
            sections.append(f"❄️ Auftauen:\n{lines}")
        if meals_today:
            lines = "\n".join(f"• {a['detail']}" for a in meals_today)
            sections.append(f"🍽️ Heute geplant:\n{lines}")
        if restock:
            lines = "\n".join(f"• {a['detail']}" for a in restock)
            sections.append(f"🧻 Nachkaufen:\n{lines}")
        if offers:
            lines = "\n".join(f"• {a['detail']}" for a in offers)
            sections.append(f"🏷️ Passende Angebote:\n{lines}")
        if not sections:
            return f"Küche ({self.core.day_label(today)}): Alles entspannt – keine dringenden Hinweise."
        return f"Küche ({self.core.day_label(today)}):\n\n" + "\n\n".join(sections)
