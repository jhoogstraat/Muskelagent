"""OpenFoodFacts barcode and product lookup: exact macros, pack sizes, and optional catalog enrichment."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from .core import KitchenBase, action, envelope
from .db import KitchenError, utc_now
from .units import fmt_qty, parse_item

USER_AGENT = "Muskelagent-Kitchen/2.0 (+https://github.com/muskelagent)"
DEFAULT_TIMEOUT = 10.0

_BARCODE_RE = re.compile(r"^\d{8,14}$")
_PACK_RE = re.compile(r"(?:(\d+)\s*[x×]\s*)?(\d+(?:[.,]\d+)?)\s*(kg|g|ml|cl|dl|l)\b", re.IGNORECASE)

_OFF_ALLERGEN_MAP = {
    "gluten": "gluten",
    "milk": "milk",
    "lactose": "lactose",
    "eggs": "eggs",
    "fish": "fish",
    "peanuts": "peanuts",
    "nuts": "tree_nuts",
    "soybeans": "soy",
    "celery": "celery",
    "mustard": "mustard",
    "sesame-seeds": "sesame",
    "sulphur-dioxide-and-sulphites": "sulphites",
    "lupin": "lupin",
    "crustaceans": "crustaceans",
    "molluscs": "molluscs",
}


def fetch_json(url: str, *, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as err:
        raise KitchenError("fetch_error", f"OpenFoodFacts antwortete mit HTTP {err.code}.", {"status": err.code}) from err
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as err:
        raise KitchenError("fetch_error", f"OpenFoodFacts-Abfrage fehlgeschlagen: {err}") from err


def _parse_pack_size(product: dict[str, Any]) -> tuple[float | None, str]:
    """Return (pack_qty, base_unit) from product_quantity or quantity text."""
    raw_qty = product.get("product_quantity")
    raw_unit = str(product.get("product_quantity_unit") or "").strip().lower()
    if raw_qty is not None:
        try:
            val = float(str(raw_qty).replace(",", "."))
            if val > 0:
                if raw_unit in ("g", "gram", "grams"):
                    return round(val, 1), "g"
                if raw_unit in ("kg",):
                    return round(val * 1000, 1), "g"
                if raw_unit in ("ml",):
                    return round(val, 1), "ml"
                if raw_unit in ("l", "liter", "litre"):
                    return round(val * 1000, 1), "ml"
                if raw_unit in ("cl",):
                    return round(val * 10, 1), "ml"
        except ValueError:
            pass

    qty_text = str(product.get("quantity") or "").strip()
    m = _PACK_RE.search(qty_text)
    if m:
        mult = int(m.group(1)) if m.group(1) else 1
        amount = float(m.group(2).replace(",", ".")) * mult
        unit = m.group(3).lower()
        if unit == "kg":
            return round(amount * 1000, 1), "g"
        if unit == "g":
            return round(amount, 1), "g"
        if unit == "l":
            return round(amount * 1000, 1), "ml"
        if unit == "dl":
            return round(amount * 100, 1), "ml"
        if unit == "cl":
            return round(amount * 10, 1), "ml"
        if unit == "ml":
            return round(amount, 1), "ml"
    return None, "g"


def _parse_nutriments(nutr: dict[str, Any]) -> dict[str, float | None]:
    def _num(*keys: str) -> float | None:
        for k in keys:
            v = nutr.get(k)
            if v is not None and v != "":
                try:
                    return round(float(v), 1)
                except (TypeError, ValueError):
                    continue
        return None

    kcal = _num("energy-kcal_100g", "energy-kcal")
    if kcal is None:
        kj = _num("energy-kj_100g", "energy_100g")
        if kj is not None:
            kcal = round(kj / 4.184, 1)
    return {
        "kcal": kcal,
        "protein_g": _num("proteins_100g", "proteins"),
        "carbs_g": _num("carbohydrates_100g", "carbohydrates"),
        "fat_g": _num("fat_100g", "fat"),
    }


def _parse_allergens(product: dict[str, Any]) -> list[str]:
    tags = product.get("allergens_tags") or []
    out: list[str] = []
    seen: set[str] = set()
    for tag in tags:
        clean = str(tag).split(":", 1)[-1].strip().lower()
        mapped = _OFF_ALLERGEN_MAP.get(clean)
        if mapped and mapped not in seen:
            seen.add(mapped)
            out.append(mapped)
    return out


def normalize_off_product(product: dict[str, Any]) -> dict[str, Any]:
    name = (
        product.get("product_name_de")
        or product.get("product_name")
        or product.get("generic_name_de")
        or product.get("generic_name")
        or ""
    ).strip()
    brand = str(product.get("brands") or "").split(",")[0].strip() or None
    pack_qty, base_unit = _parse_pack_size(product)
    per_100g = _parse_nutriments(product.get("nutriments") or {})
    allergens = _parse_allergens(product)
    nutriscore = str(product.get("nutriscore_grade") or "").strip().lower() or None
    if nutriscore not in ("a", "b", "c", "d", "e"):
        nutriscore = None
    return {
        "schema": "kitchen.product.v1",
        "source": "openfoodfacts",
        "barcode": str(product.get("code") or "").strip() or None,
        "name": name,
        "brand": brand,
        "quantity_raw": str(product.get("quantity") or "").strip() or None,
        "pack_qty": pack_qty,
        "base_unit": base_unit,
        "pack_display": fmt_qty(pack_qty, base_unit) if pack_qty is not None else None,
        "per_100g": per_100g,
        "allergens": allergens,
        "nutriscore": nutriscore,
    }


class OpenFoodFactsService:
    def __init__(self, core: KitchenBase, *, fetcher: Callable[[str], dict[str, Any]] | None = None) -> None:
        self.core = core
        self._fetcher = fetcher or fetch_json

    def lookup_product(
        self,
        *,
        barcode: str | None = None,
        query: str | None = None,
        limit: int = 5,
        save_to_catalog: bool = False,
        ingredient_name: str | None = None,
    ) -> dict[str, Any]:
        code = re.sub(r"[\s-]+", "", barcode or "")
        q = (query or "").strip()
        if not code and q and _BARCODE_RE.match(re.sub(r"[\s-]+", "", q)):
            code = re.sub(r"[\s-]+", "", q)
            q = ""
        if not code and not q:
            raise KitchenError("validation_error", "Bitte einen Barcode (EAN) oder Produktnamen angeben.")

        products: list[dict[str, Any]] = []
        if code:
            if not _BARCODE_RE.match(code):
                raise KitchenError("validation_error", f"Ungültiger Barcode „{barcode}“ (erwartet 8–14 Ziffern).")
            fields = "code,product_name,product_name_de,generic_name,generic_name_de,brands,quantity,product_quantity,product_quantity_unit,nutriments,allergens_tags,nutriscore_grade"
            url = f"https://world.openfoodfacts.org/api/v2/product/{code}.json?fields={fields}"
            raw = self._fetcher(url)
            if raw.get("status") == 1 and isinstance(raw.get("product"), dict):
                item = normalize_off_product(raw["product"])
                if not item["barcode"]:
                    item["barcode"] = code
                if item["name"]:
                    products.append(item)
        else:
            page_size = max(1, min(15, int(limit)))
            qs = urllib.parse.urlencode({
                "search_terms": q,
                "search_simple": 1,
                "action": "process",
                "json": 1,
                "page_size": page_size,
                "fields": "code,product_name,product_name_de,brands,quantity,product_quantity,product_quantity_unit,nutriments,allergens_tags,nutriscore_grade",
            })
            url = f"https://de.openfoodfacts.org/cgi/search.pl?{qs}"
            raw = self._fetcher(url)
            for p in raw.get("products") or []:
                if isinstance(p, dict):
                    item = normalize_off_product(p)
                    if item["name"]:
                        products.append(item)

        if not products:
            label = f"Barcode {code}" if code else f"„{q}“"
            return envelope(
                f"Kein Produkt bei OpenFoodFacts für {label} gefunden.",
                {"products": [], "query": q or None, "barcode": code or None},
            )

        saved_ingredient: dict[str, Any] | None = None
        if save_to_catalog:
            top = products[0]
            target_name = (ingredient_name or top["name"]).strip()
            saved_ingredient = self._save_product_to_catalog(top, target_name)

        top = products[0]
        p100 = top["per_100g"]
        macro_bits = []
        if p100.get("kcal") is not None:
            macro_bits.append(f"{p100['kcal']:g} kcal")
        if p100.get("protein_g") is not None:
            macro_bits.append(f"{p100['protein_g']:g} g Protein")
        summary = f"OpenFoodFacts: {top['name']}"
        if top.get("pack_display"):
            summary += f" ({top['pack_display']})"
        if macro_bits:
            summary += f" – {', '.join(macro_bits)} / 100 g"
        if saved_ingredient:
            summary += f"; im Katalog unter „{saved_ingredient['name']}“ gespeichert"

        next_actions = []
        if not save_to_catalog:
            next_actions.append(action(
                "lookup_product",
                "Produktwerte dauerhaft im Katalog speichern",
                {"barcode": top["barcode"], "save_to_catalog": True} if top["barcode"] else {"query": top["name"], "save_to_catalog": True},
            ))
        next_actions.append(action(
            "update_pantry",
            "Produkt direkt in den Vorrat buchen",
            {"items": [{"name": f"{top['pack_display']} {top['name']}" if top.get("pack_display") else top["name"], "action": "add"}]},
        ))
        return envelope(
            summary + ".",
            {
                "product": top,
                "products": products,
                "saved_to_catalog": saved_ingredient,
            },
            next_actions=next_actions,
        )

    def _save_product_to_catalog(self, product: dict[str, Any], target_name: str) -> dict[str, Any]:
        details: dict[str, Any] = {}
        p100 = product["per_100g"]
        for k in ("kcal", "protein_g", "carbs_g", "fat_g"):
            if p100.get(k) is not None:
                details[k] = p100[k]
        if product.get("allergens"):
            details["allergens"] = product["allergens"]
        if product.get("pack_qty"):
            details["pack_qty"] = product["pack_qty"]

        def run() -> dict[str, Any]:
            amount = parse_item(target_name)
            ing = self.core.catalog.resolve(
                amount.name,
                kind_hint=product["base_unit"],
                details=details or None,
            )
            # Explicitly stamp nutrient_source = 'openfoodfacts' and pack_qty when known
            updates: list[str] = ["updated_at = ?"]
            params: list[Any] = [utc_now()]
            if any(p100.get(k) is not None for k in ("kcal", "protein_g", "carbs_g", "fat_g")):
                updates.append("nutrient_source = 'openfoodfacts'")
            if product.get("pack_qty"):
                updates.append("pack_qty = ?")
                params.append(float(product["pack_qty"]))
            params.append(ing["id"])
            self.core.conn.execute(f"UPDATE ingredient SET {', '.join(updates)} WHERE id = ?", params)
            self.core.catalog.invalidate()
            updated = dict(self.core.catalog.get(ing["id"]))
            return envelope(
                f"Katalog aktualisiert: {updated['name']}",
                {"id": updated["id"], "name": updated["name"], "pack_qty": updated["pack_qty"],
                 "base_unit": updated["base_unit"], "kcal": updated["kcal"], "protein_g": updated["protein_g"],
                 "carbs_g": updated["carbs_g"], "fat_g": updated["fat_g"], "nutrient_source": updated["nutrient_source"]},
            )

        res = self.core.command("lookup_product_save", {"name": target_name, "barcode": product.get("barcode")}, run)
        return res["data"]
