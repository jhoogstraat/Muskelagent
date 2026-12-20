"""Ingredient catalog: seed data, in-memory cache, fuzzy name resolution, dietary rule checks."""

from __future__ import annotations

import re
import sqlite3
from types import MappingProxyType
from typing import Any, Mapping

from .db import KitchenError, jdumps, jloads, new_id, utc_now

ALLERGEN_WORDS = {
    "gluten": "gluten", "weizen": "gluten", "zöliakie": "gluten",
    "laktose": "lactose", "lactose": "lactose", "milchzucker": "lactose",
    "milch": "milk", "milcheiweiß": "milk", "milk": "milk", "kuhmilch": "milk",
    "ei": "eggs", "eier": "eggs", "eggs": "eggs", "hühnerei": "eggs",
    "fisch": "fish", "fish": "fish",
    "erdnuss": "peanuts", "erdnüsse": "peanuts", "peanuts": "peanuts",
    "nuss": "tree_nuts", "nüsse": "tree_nuts", "schalenfrüchte": "tree_nuts", "baumnüsse": "tree_nuts", "tree_nuts": "tree_nuts",
    "soja": "soy", "soy": "soy",
    "sellerie": "celery", "celery": "celery",
    "senf": "mustard", "mustard": "mustard",
    "sesam": "sesame", "sesame": "sesame",
    "sulfit": "sulphites", "sulfite": "sulphites", "schwefeldioxid": "sulphites", "sulphites": "sulphites",
    "lupine": "lupin", "lupinen": "lupin", "lupin": "lupin",
    "krebstiere": "crustaceans", "garnelen": "crustaceans", "shrimps": "crustaceans", "krustentiere": "crustaceans", "crustaceans": "crustaceans",
    "weichtiere": "molluscs", "muscheln": "molluscs", "tintenfisch": "molluscs", "molluscs": "molluscs",
}
DIETS = {
    "vegetarisch": "vegetarian", "vegetarian": "vegetarian", "vegetarier": "vegetarian",
    "vegan": "vegan", "veganer": "vegan",
    "pescetarisch": "pescetarian", "pescetarian": "pescetarian", "pescetarier": "pescetarian",
    "kein schwein": "no_pork", "no_pork": "no_pork", "halal": "no_pork",
}
DIET_FORBIDS = {
    "vegetarian": {"meat", "fish"},
    "pescetarian": {"meat"},
    "vegan": {"meat", "fish", "dairy", "egg", "honey"},
}
CUTS = ("filetseite", "filets", "filet", "portionen", "portion", "teilstücke", "teilstück", "kerne", "stücke", "scheiben",
        "würfel", "streifen", "seite", "s", "n", "e")
STORAGE_WORDS = {
    "kühlschrank": "fridge", "fridge": "fridge", "kühl": "fridge", "gekühlt": "fridge",
    "tiefkühler": "freezer", "gefrierschrank": "freezer", "tk": "freezer", "freezer": "freezer",
    "eisfach": "freezer", "tiefkühltruhe": "freezer", "tiefgekühlt": "freezer",
    "vorrat": "pantry", "schrank": "pantry", "vorratsschrank": "pantry", "pantry": "pantry",
    "keller": "pantry", "cabinet": "pantry", "speisekammer": "pantry", "other": "pantry",
    "regal": "pantry", "trocken": "pantry", "raumtemperatur": "pantry",
}
_NON_WORD_RE = re.compile(r"[^\w\s']")
_FOLD_TABLE = str.maketrans({"ä": "a", "ö": "o", "ü": "u", "ß": "ss"})


def only_cuts(rest: str) -> bool:
    """True if `rest` is made only of cut/form words: "filetportionen", "kerne", "filets"."""
    while rest:
        for cut in CUTS:
            if rest.startswith(cut):
                rest = rest[len(cut):]
                break
        else:
            return False
    return True


def fold(text: str) -> str:
    return text.translate(_FOLD_TABLE)


def storage_code(value: str | None) -> str | None:
    return STORAGE_WORDS.get(norm(value)) if value else None


def norm(text: str) -> str:
    return " ".join(_NON_WORD_RE.sub(" ", text.casefold().replace("-", "").replace("’", "'")).split())


def variants(q: str) -> list[str]:
    """q plus singular guesses for its last word (German plurals)."""
    words = q.split()
    if not words:
        return [q]
    last = words[-1]
    forms = [last]
    for suffix in ("nen", "en", "er", "n", "e", "s"):
        if last.endswith(suffix) and len(last) - len(suffix) >= 3:
            forms.append(last[:-len(suffix)])
    if last.endswith("äpfel"):
        forms.append(last[:-5] + "apfel")
    prefix = " ".join(words[:-1])
    if not prefix:
        return list(dict.fromkeys(forms))
    return list(dict.fromkeys(f"{prefix} {f}" for f in forms))


def load_seed(conn: sqlite3.Connection) -> int:
    return _load_food(conn) + _load_supplies(conn)


def _load_supplies(conn: sqlite3.Connection) -> int:
    """Household supplies; also added to existing databases, and turns same-named user items into supplies."""
    from .supplies_seed import SUPPLIES, SUPPLY_SECTION
    stamp = f"{len(SUPPLIES)}:{sum(len(s['synonyms']) for s in SUPPLIES)}"
    if (conn.execute("SELECT value FROM meta WHERE key = 'supply_seed'").fetchone() or [None])[0] == stamp:
        return 0
    now = utc_now()
    insert_rows = []
    update_rows = []
    synonym_updates = []
    for item in SUPPLIES:
        syns_json = jdumps(item["synonyms"])
        per_p = int(item["per_person"])
        insert_rows.append((new_id("ing"), item["name"], now, now, syns_json, item["category"], SUPPLY_SECTION,
                            item["price_cents"], item["restock_days"], per_p))
        update_rows.append((syns_json, item["category"], SUPPLY_SECTION, item["price_cents"],
                            item["restock_days"], per_p, now, item["name"]))
        for label in item["synonyms"]:
            synonym_updates.append((SUPPLY_SECTION, item["category"], item["restock_days"], per_p, now, label.casefold()))
    conn.executemany(
        "INSERT OR IGNORE INTO ingredient (id, name, base_unit, pack_qty, storage, allergens, animal, is_supply, is_builtin, "
        "details_known, created_at, updated_at, synonyms, category, section, price_cents, restock_days, restock_per_person) "
        "VALUES (?, ?, 'pc', 1, 'pantry', '[]', NULL, 1, 1, 1, ?, ?, ?, ?, ?, ?, ?, ?)",
        insert_rows,
    )
    conn.executemany(
        "UPDATE ingredient SET is_supply = 1, details_known = 1, base_unit = 'pc', pack_qty = 1, allergens = '[]', animal = NULL, "
        "synonyms = ?, category = ?, section = ?, price_cents = ?, restock_days = ?, restock_per_person = ?, updated_at = ? "
        "WHERE name = ? COLLATE NOCASE",
        update_rows,
    )
    conn.executemany(
        "UPDATE ingredient SET is_supply = 1, details_known = 1, base_unit = 'pc', pack_qty = 1, allergens = '[]', animal = NULL, "
        "section = ?, category = coalesce(category, ?), restock_days = ?, restock_per_person = ?, updated_at = ? "
        "WHERE is_builtin = 0 AND is_supply = 0 AND lower(name) = ?",
        synonym_updates,
    )
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('supply_seed', ?)", (stamp,))
    return len(SUPPLIES)


def _load_food(conn: sqlite3.Connection) -> int:
    try:
        from .catalog_seed import SEED
    except ImportError:
        return 0
    stamp = f"{len(SEED)}:{sum(len(s.get('synonyms') or ()) for s in SEED)}"
    if (conn.execute("SELECT value FROM meta WHERE key = 'food_seed'").fetchone() or [None])[0] == stamp:
        return 0
    now = utc_now()
    rows = [
        (
            new_id("ing"), item["name"], jdumps(item.get("synonyms") or []), item.get("category"),
            item.get("section"), item["base_unit"], item.get("g_per_piece"), item.get("density_g_per_ml"),
            item.get("shelf_life_days"), item.get("opened_shelf_life_days"), item.get("freezer_days"),
            item.get("storage") or "pantry", jdumps(item.get("allergens") or []), item.get("animal"),
            item.get("kcal"), item.get("protein_g"), item.get("carbs_g"), item.get("fat_g"), "builtin_approx",
            item.get("price_cents"), item.get("pack_qty"), int(bool(item.get("is_staple"))), now, now,
        )
        for item in SEED
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO ingredient (id, name, synonyms, category, section, base_unit, g_per_piece, density_g_per_ml, "
        "shelf_life_days, opened_shelf_life_days, freezer_days, storage, allergens, animal, kcal, protein_g, carbs_g, fat_g, "
        "nutrient_source, price_cents, pack_qty, is_staple, is_builtin, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
        rows,
    )
    syn_updates = [(jdumps(item.get("synonyms") or []), now, item["name"]) for item in SEED]
    conn.executemany(
        "UPDATE ingredient SET synonyms = ?, updated_at = ? WHERE name = ? AND is_builtin = 1 AND is_supply = 0",
        syn_updates,
    )
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('food_seed', ?)", (stamp,))
    return len(SEED)


def ingredient_row(row: sqlite3.Row | dict) -> Mapping[str, Any]:
    item = dict(row)
    item["synonyms"] = tuple(jloads(item.get("synonyms"), ()))
    item["allergens"] = tuple(jloads(item.get("allergens"), ()))
    return MappingProxyType(item)


class Catalog:
    """In-memory cached view of the household's ingredient table."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._version = 0
        self._loaded = False
        self._by_id: dict[str, Mapping[str, Any]] = {}
        self._terms: list[tuple[str, str]] = []
        self._exact: dict[str, str] = {}
        self._profiles: dict[str, tuple[Any, tuple[str, ...]]] = {}
        self._known: list[tuple[str, str]] = []

    def invalidate(self) -> None:
        self._loaded = False
        self._version += 1

    def stamp(self) -> int:
        if not self._loaded:
            self._load()
        return self._version

    def _load(self) -> None:
        by_id: dict[str, Mapping[str, Any]] = {}
        terms: list[tuple[str, str]] = []
        exact: dict[str, str] = {}
        profiles: dict[str, tuple[Any, tuple[str, ...]]] = {}
        known: list[tuple[str, str]] = []
        for row in self.conn.execute("SELECT * FROM ingredient"):
            ing = ingredient_row(row)
            iid = ing["id"]
            by_id[iid] = ing
            profiles[iid] = (ing["animal"], tuple(sorted(ing["allergens"])))
            for label in (ing["name"], *ing["synonyms"]):
                t = norm(label)
                terms.append((t, iid))
                exact[t] = iid
                if len(t) >= 4 and " " not in t:
                    known.append((fold(t), iid))
        self._by_id = by_id
        self._terms = terms
        self._exact = exact
        self._profiles = profiles
        self._known = known
        self._loaded = True

    def terms(self) -> list[tuple[str, str]]:
        if not self._loaded:
            self._load()
        return self._terms

    def exact_map(self) -> dict[str, str]:
        if not self._loaded:
            self._load()
        return self._exact

    def custom_terms(self) -> list[tuple[str, str]]:
        if not self._loaded:
            self._load()
        return [(t, iid) for t, iid in self._terms if not self._by_id[iid]["is_builtin"] and not self._by_id[iid].get("is_supply")]

    def get(self, ingredient_id: str) -> Mapping[str, Any]:
        if not self._loaded:
            self._load()
        ing = self._by_id.get(ingredient_id)
        if ing is None:
            raise KitchenError("not_found", "Zutat nicht gefunden.", {"ingredient_id": ingredient_id})
        return ing

    def candidates(self, name: str) -> tuple[str | None, list[str]]:
        """(exact or head-noun match, other plausible matches)."""
        if not self._loaded:
            self._load()
        q = norm(name)
        q_vars = variants(q)
        for v in q_vars:
            hit = self._exact.get(v)
            if hit is not None:
                return hit, []
        # Head noun: "bio hähnchenbrust" -> "hähnchenbrust"; longest suffix term wins.
        # A food word in front of the head makes it a different product ("haselnussmilch" != Milch).
        best: tuple[int, str] | None = None
        for v in q_vars:
            for term, ing_id in self._terms:
                if len(term) >= 4 and v.endswith(term) and (best is None or len(term) > best[0]):
                    prefix = v[:-len(term)].strip()
                    last = fold(prefix.split()[-1]) if prefix else ""
                    if len(last) >= 4 and not v.endswith(" " + term) and any(
                        (fk.startswith(last) or last.startswith(fk) or last.endswith(fk))
                        and self._profiles.get(ki) != self._profiles.get(ing_id)
                        for fk, ki in self._known
                    ):
                        continue
                    best = (len(term), ing_id)
        if best:
            return best[1], []
        if len(q) >= 3:
            containing = sorted({i for t, i in self._terms if any(v in t for v in q_vars)})
            if len(containing) == 1:
                return containing[0], []
            if containing:
                return None, containing
        # A known name followed only by a cut word: "putenbrustfilet" -> Putenbrust, "walnusskerne" -> Walnüsse.
        inner: tuple[int, str] | None = None
        for v in q_vars:
            for j in range(5, len(v)):
                tid = self._exact.get(v[:j])
                if tid is not None and only_cuts(v[j:]) and (inner is None or j > inner[0]):
                    inner = (j, tid)
        return (inner[1], []) if inner else (None, [])

    def resolve(self, name: str, *, create: bool = True, details: dict[str, Any] | None = None,
                kind_hint: str | None = None) -> Mapping[str, Any]:
        found, options = self.candidates(name)
        if found:
            ing = self.get(found)
            if details:
                self._fill_unknown(ing, details)
                ing = self.get(found)
            return ing
        if options and not (details and details.get("create_new")):
            names = sorted(self.get(i)["name"] for i in options)[:8]
            raise KitchenError(
                "needs_clarification", f"„{name}“ ist mehrdeutig.", {"input": name, "candidates": names},
                ask_user=[{"question": f"Welche Zutat ist mit „{name}“ gemeint?", "options": names}],
            )
        if not create:
            raise KitchenError("not_found", f"Zutat „{name}“ ist unbekannt.", {"input": name})
        return self.create(name, details or {}, kind_hint)

    def create(self, name: str, details: dict[str, Any], kind_hint: str | None) -> Mapping[str, Any]:
        clean = " ".join(name.strip().split())
        clean = clean[0].upper() + clean[1:]
        if details.get("non_food"):
            return self._create_supply(clean, details)
        base = details.get("base_unit") or {"ml": "ml", "pc": "pc"}.get(kind_hint or "", "g")
        values = {
            "name": clean, "synonyms": jdumps(details.get("synonyms") or []),
            "category": details.get("category"), "section": details.get("section") or "Drogerie & Sonstiges",
            "base_unit": base, "g_per_piece": details.get("g_per_piece"), "density_g_per_ml": details.get("density_g_per_ml"),
            "shelf_life_days": details.get("shelf_life_days"), "opened_shelf_life_days": details.get("shelf_life_days"),
            "freezer_days": details.get("freezer_days"), "storage": storage_code(details.get("storage")) or "pantry",
            "allergens": jdumps(_allergen_codes(details.get("allergens") or [])), "animal": details.get("animal"),
            "kcal": details.get("kcal"), "protein_g": details.get("protein_g"), "carbs_g": details.get("carbs_g"),
            "fat_g": details.get("fat_g"), "nutrient_source": "agent_estimate" if details.get("kcal") is not None else None,
            "price_cents": details.get("price_cents"), "pack_qty": details.get("pack_qty"),
            "is_staple": int(bool(details.get("is_staple"))),
        }
        known = int(details.get("allergens") is not None and details.get("animal", "unset") != "unset")
        now, ing_id = utc_now(), new_id("ing")
        self.conn.execute(
            f"INSERT INTO ingredient (id, {', '.join(values)}, details_known, created_at, updated_at) "
            f"VALUES (?, {', '.join('?' for _ in values)}, ?, ?, ?)",
            [ing_id, *values.values(), known, now, now],
        )
        self.invalidate()
        return self.get(ing_id)

    def _create_supply(self, name: str, details: dict[str, Any]) -> Mapping[str, Any]:
        now, ing_id = utc_now(), new_id("ing")
        self.conn.execute(
            "INSERT INTO ingredient (id, name, synonyms, category, section, base_unit, pack_qty, storage, allergens, price_cents, "
            "is_supply, restock_days, restock_per_person, details_known, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'Drogerie & Sonstiges', 'pc', 1, 'pantry', '[]', ?, 1, ?, ?, 1, ?, ?)",
            (ing_id, name, jdumps(details.get("synonyms") or []), details.get("category") or "Haushalt",
             details.get("price_cents"), details.get("lasts_days") or 30, int(details.get("per_person", True)), now, now),
        )
        self.invalidate()
        return self.get(ing_id)

    def _fill_unknown(self, ing: Mapping[str, Any], details: dict[str, Any]) -> None:
        """Agent-provided facts fill gaps of non-builtin ingredients; builtin values stay."""
        updates: dict[str, Any] = {}
        for key in ("category", "g_per_piece", "density_g_per_ml", "shelf_life_days", "animal",
                    "kcal", "protein_g", "carbs_g", "fat_g", "pack_qty"):
            if details.get(key) is not None and ing.get(key) is None:
                updates[key] = details[key]
        if storage_code(details.get("storage")) and not ing["is_builtin"]:
            updates["storage"] = storage_code(details.get("storage"))
        if details.get("allergens") is not None and not ing["is_builtin"] and not ing["details_known"]:
            updates["allergens"] = jdumps(_allergen_codes(details["allergens"]))
            updates["details_known"] = 1
        if "kcal" in updates:
            updates["nutrient_source"] = "agent_estimate"
        if updates:
            updates["updated_at"] = utc_now()
            self.conn.execute(
                f"UPDATE ingredient SET {', '.join(f'{k} = ?' for k in updates)} WHERE id = ?",
                [*updates.values(), ing["id"]],
            )
            self.invalidate()


def _allergen_codes(values: list[str]) -> list[str]:
    return list(dict.fromkeys(ALLERGEN_WORDS.get(norm(v), norm(v)) for v in values))


def parse_restriction(kind: str, value: str) -> tuple[str, str]:
    v = norm(value)
    if v in DIETS:
        return "diet", DIETS[v]
    if v in ALLERGEN_WORDS and kind in ("allergy", "intolerance"):
        return kind, ALLERGEN_WORDS[v]
    if kind in ("allergy", "intolerance") and v in ALLERGEN_WORDS.values():
        return kind, v
    if kind == "diet":
        raise KitchenError("validation_error", f"Unbekannte Ernährungsform „{value}“.",
                           {"known": ["vegetarisch", "vegan", "pescetarisch", "kein Schwein"]})
    return (kind, v) if kind in ("allergy", "intolerance") else ("exclude", v)


def violations(ing: Mapping[str, Any], restrictions: list[dict[str, Any]]) -> list[str]:
    if ing.get("is_supply"):
        return []
    reasons = []
    names = {norm(ing["name"]), *(norm(s) for s in ing.get("synonyms") or [])}
    category = norm(ing.get("category") or "")
    for r in restrictions:
        kind, value = r["kind"], r["value"]
        if kind in ("allergy", "intolerance"):
            if value in ing["allergens"]:
                reasons.append(f"{ing['name']} enthält {value} ({'Allergie' if kind == 'allergy' else 'Unverträglichkeit'})")
            elif value == "milk" and "lactose" in ing["allergens"]:
                reasons.append(f"{ing['name']} enthält Milch")
            elif any(value == n or value in n.split() for n in names):
                reasons.append(f"{ing['name']} ist ausgeschlossen ({value})")
        elif kind == "diet":
            if value == "no_pork":
                if category == "schwein" or any("schwein" in n or "speck" in n for n in names):
                    reasons.append(f"{ing['name']} ist Schwein")
            elif ing.get("animal") in DIET_FORBIDS.get(value, set()):
                reasons.append(f"{ing['name']} ist nicht {value}")
        elif kind == "exclude":
            if value == category or any(value == n or n.endswith(value) for n in names):
                reasons.append(f"{ing['name']} ist ausgeschlossen ({value})")
    return reasons


def unknown_details(ing: Mapping[str, Any], restrictions: list[dict[str, Any]]) -> bool:
    return bool(restrictions) and not ing["is_builtin"] and not ing["details_known"] and not ing.get("is_supply")
