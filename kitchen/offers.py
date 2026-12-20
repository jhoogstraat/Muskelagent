"""Offer cache: shared MuskelMarkt fetcher/cache (gzip + conditional GET), in-memory index, O(L) ingredient mapping."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Protocol

from .catalog import Catalog, norm, only_cuts as _only_cuts, variants
from .db import connect, jdumps, jloads, utc_now
from .units import pack_size

log = logging.getLogger("kitchen.offers")
REFRESH_AFTER = dt.timedelta(hours=20)
NOISE = {"xxl", "bio", "frische", "frisch", "frisches", "frischer", "fairtrade", "gewürzt", "mild", "aromatisch", "natur",
         "mariniert", "geröstet", "gesalzen", "gesalzene", "ungesalzen", "original", "deutsche", "dtsch", "regional", "premium",
         "extra", "light", "classic", "bbq", "metzgerfrisch", "go", "regio"}
GENERIC = {"steak", "hack", "hackfleisch", "hähnchen", "hühnchen", "schnitzel", "salat", "fleisch", "käse", "wurst", "fisch",
           "gemüse", "obst", "brot", "lachsschinken"}
_SPLIT_RE = re.compile(r"\s(?:mit|in|im|ohne|zero|oder|aus|für|nach|/)\s")

OFFER_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS offer_cache (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, store TEXT NOT NULL, name TEXT NOT NULL,
    price_cents INTEGER, regular_price_cents INTEGER, unit_price_cents INTEGER, unit_price_unit TEXT,
    pack_amount REAL, pack_unit TEXT, valid_from TEXT, valid_until TEXT,
    nutrition TEXT, categories TEXT, can_stock_up INTEGER, shelf_life_days REAL,
    storage_instructions TEXT, usage_hint TEXT, fetched_at TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class AdapterResult:
    not_modified: bool = False
    export: dict[str, Any] | None = None
    etag: str | None = None
    last_modified: str | None = None
    bytes_transferred: int = 0


class OfferAdapter(Protocol):
    name: str

    def fetch(self, *, etag: str | None = None, last_modified: str | None = None) -> AdapterResult: ...


class MuskelMarktAdapter:
    """Default offer adapter backed by muskelmarkt_extractor (gzip + conditional GET)."""

    name = "muskelmarkt"

    def fetch(self, *, etag: str | None = None, last_modified: str | None = None) -> AdapterResult:
        import muskelmarkt_extractor as extractor
        res = extractor.download_conditional(extractor.DEFAULT_URL, etag=etag, last_modified=last_modified)
        if res.not_modified:
            return AdapterResult(not_modified=True, etag=res.etag, last_modified=res.last_modified, bytes_transferred=0)
        assert res.html is not None
        export = extractor.extract_export(res.html, extractor.DEFAULT_URL)
        return AdapterResult(
            not_modified=False,
            export=export,
            etag=res.etag,
            last_modified=res.last_modified,
            bytes_transferred=res.bytes_transferred,
        )


def _cents(eur: float | None) -> int | None:
    return None if eur is None else int(round(eur * 100))


def _parse_iso(value: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def _has_known_affix(prefix: str, known: set[str]) -> bool:
    """True if `prefix` starts or ends with any term in `known` (all len >= 4), in O(len(prefix))."""
    n = len(prefix)
    if n < 4:
        return False
    for k in range(4, n + 1):
        if prefix[:k] in known or prefix[n - k:] in known:
            return True
    return False


def import_export(conn: sqlite3.Connection, export: dict[str, Any], *,
                  source: str = "muskelmarkt",
                  etag: str | None = None, last_modified: str | None = None,
                  content_hash: str | None = None) -> int:
    """Replace one adapter's slice of the cache with a fresh export."""
    fetched = export.get("retrieved_at") or utc_now()
    rows = []
    for offer in export.get("offers", []):
        if not offer.get("name") or not offer.get("supermarket"):
            continue
        price = offer.get("price") or {}
        unit_price = price.get("unit_price") or {}
        size = pack_size(offer["name"])
        unit_cents = _cents(unit_price.get("amount_eur"))
        current = _cents(price.get("current_eur"))
        if size is None and current and unit_cents and unit_price.get("unit") in ("kg", "l"):
            size = (round(current / unit_cents * 1000), "g" if unit_price["unit"] == "kg" else "ml")
        features = offer.get("agent_features") or {}
        period = offer.get("offer_period") or {}
        nutr = {k: v for k, v in (offer.get("nutrition_per_100g") or {}).items() if v is not None}
        rows.append((
            f"{source}:{offer['id']}", source, offer["supermarket"], offer["name"], current,
            _cents(price.get("regular_eur")), unit_cents, unit_price.get("unit"),
            size[0] if size else None, size[1] if size else None,
            period.get("starts_at"), period.get("ends_at"), jdumps(nutr) if nutr else "{}",
            jdumps(features.get("categories") or []),
            None if features.get("can_stock_up") is None else int(features["can_stock_up"]),
            features.get("shelf_life_days"), None, None, fetched,
        ))
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM offer_cache WHERE source = ?", (source,))
        conn.executemany(
            "INSERT OR REPLACE INTO offer_cache (id, source, store, name, price_cents, regular_price_cents, unit_price_cents, "
            "unit_price_unit, pack_amount, pack_unit, valid_from, valid_until, nutrition, categories, can_stock_up, "
            "shelf_life_days, storage_instructions, usage_hint, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('offers_fetched_at', ?)", (fetched,))
        if etag is not None:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (f"offers_etag:{source}", etag))
            if source == "muskelmarkt":
                conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('offers_etag', ?)", (etag,))
        if last_modified is not None:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (f"offers_last_modified:{source}", last_modified))
            if source == "muskelmarkt":
                conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('offers_last_modified', ?)", (last_modified,))
        if content_hash is not None:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (f"offers_hash:{source}", content_hash))
            if source == "muskelmarkt":
                conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('offers_hash', ?)", (content_hash,))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return len(rows)


def _build_term_index(raw_terms: list[tuple[str, str]]) -> tuple[dict[str, str], list[tuple[str, str]], set[str]]:
    exact_single: dict[str, str] = {}
    multi_terms: list[tuple[str, str]] = []
    known: set[str] = set()
    for t, key in raw_terms:
        if len(t) >= 4:
            known.add(t)
        if len(t) < 2 or t in GENERIC:
            continue
        if " " in t:
            multi_terms.append((t, key))
        else:
            exact_single[t] = key
    for t, key in raw_terms:
        if " " in t or len(t) < 4 or t in GENERIC:
            continue
        for form in variants(t)[1:]:
            if len(form) >= 4 and form not in GENERIC and form not in exact_single:
                exact_single[form] = key
    return exact_single, multi_terms, known


def _match_offer_name(
    offer_name: str,
    exact_single: dict[str, str],
    multi_terms: list[tuple[str, str]],
    known: set[str],
    is_animal: Any,
) -> str | None:
    title = offer_name.casefold().split(", ")[0]
    title = _SPLIT_RE.split(f" {title} ")[0]
    words = [w for w in norm(title).split() if w not in NOISE and not any(ch.isdigit() for ch in w)]
    if not words:
        return None
    text = " ".join(words)
    vegan = any(w.startswith(("vegan", "pflanzlich", "veggie", "plant")) for w in words)
    best: tuple[float, str] | None = None

    def consider(score: float, key: str) -> None:
        nonlocal best
        if best is not None and score <= best[0]:
            return
        if vegan and is_animal(key):
            return
        best = (score, key)

    for term, key in multi_terms:
        if term in text:
            consider(200 + len(term) + (len(words) - 1) * 0.5, key)

    for position, word in enumerate(words):
        pos_bonus = position * 0.5
        for form in variants(word):
            key = exact_single.get(form)
            if key is not None:
                consider(200 + len(form) + pos_bonus, key)
            n = len(form)
            if n >= 6:
                for i in range(2, n - 3):
                    tid = exact_single.get(form[i:])
                    if tid is not None and not _has_known_affix(form[:i], known):
                        consider(100 + (n - i) + pos_bonus, tid)
            if n >= 5:
                for j in range(4, n):
                    tid = exact_single.get(form[:j])
                    if tid is not None and _only_cuts(form[j:]):
                        consider(150 + j + pos_bonus, tid)
    return best[1] if best else None


class OfferStore:
    """Shared offer database + in-memory cache + pluggable multi-source refresher + shared builtin mapping."""

    def __init__(self, db_path: Path, *, conn: sqlite3.Connection | None = None,
                 offers_file: Path | None = None, auto_refresh: bool = True,
                 adapters: list[OfferAdapter] | None = None) -> None:
        self.db_path = db_path
        self._owns_conn = conn is None
        self.conn = conn if conn is not None else connect(db_path)
        if self._owns_conn:
            self.conn.executescript(OFFER_SCHEMA)
        self.offers_file = offers_file
        self.auto_refresh = auto_refresh
        self.adapters: list[OfferAdapter] = list(adapters) if adapters is not None else [MuskelMarktAdapter()]
        self._lock = threading.RLock()
        self._refreshing = False
        self._cache: list[dict[str, Any]] | None = None
        self._chains: list[str] | None = None
        self._builtin_map: dict[str, str] | None = None
        self._builtin_map_stamp: int = -1
        self._fetched_str: str | None = None
        self._fetched_dt: dt.datetime | None = None
        self._stamp: int = 0
        self.last_error: str | None = None
        self._startup()

    def close(self) -> None:
        if self._owns_conn:
            with self._lock:
                self.conn.close()

    def _meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def fetched_at(self) -> dt.datetime | None:
        return self._fetched_dt

    def _sync_fetched(self) -> None:
        self._fetched_str = self._meta("offers_fetched_at")
        self._fetched_dt = _parse_iso(self._fetched_str)

    def _startup(self) -> None:
        with self._lock:
            self._sync_fetched()
            empty = self.conn.execute("SELECT 1 FROM offer_cache LIMIT 1").fetchone() is None
            if self.offers_file and self.offers_file.exists():
                mtime = dt.datetime.fromtimestamp(self.offers_file.stat().st_mtime, dt.timezone.utc)
                if empty or self._fetched_dt is None or mtime > self._fetched_dt:
                    import_export(self.conn, json.loads(self.offers_file.read_text(encoding="utf-8")))
                    self._invalidate()
        self.ensure_fresh()

    def _invalidate(self) -> None:
        self._cache = None
        self._chains = None
        self._builtin_map = None
        self._builtin_map_stamp = -1
        self._stamp += 1
        self._sync_fetched()

    def ensure_fresh(self) -> None:
        """Kick off a background refresh when the cache is older than a day. Zero SQLite work when fresh."""
        if not self.auto_refresh:
            return
        fetched = self._fetched_dt
        if fetched and dt.datetime.now(dt.timezone.utc) - fetched < REFRESH_AFTER:
            return
        with self._lock:
            if self._refreshing:
                return
            self._refreshing = True
            etag = self._meta("offers_etag")
            last_modified = self._meta("offers_last_modified")
        threading.Thread(target=self._refresh, args=(etag, last_modified), name="offer-refresh", daemon=True).start()

    def _refresh(self, etag: str | None = None, last_modified: str | None = None) -> None:
        errors: list[str] = []
        changed_any = False
        try:
            own = connect(self.db_path)
            try:
                for adapter in self.adapters:
                    src = adapter.name
                    a_etag = etag if (src == "muskelmarkt" and etag is not None) else (
                        (own.execute("SELECT value FROM meta WHERE key = ?", (f"offers_etag:{src}",)).fetchone() or [None])[0]
                        or (etag if src == "muskelmarkt" else None)
                    )
                    a_lm = last_modified if (src == "muskelmarkt" and last_modified is not None) else (
                        (own.execute("SELECT value FROM meta WHERE key = ?", (f"offers_last_modified:{src}",)).fetchone() or [None])[0]
                        or (last_modified if src == "muskelmarkt" else None)
                    )
                    try:
                        res = adapter.fetch(etag=a_etag, last_modified=a_lm)
                    except Exception as exc:
                        err = f"{src}: {type(exc).__name__}: {exc}"
                        errors.append(err)
                        log.warning("offer refresh failed (%s)", err)
                        continue
                    if res.not_modified:
                        now_str = utc_now()
                        own.execute("BEGIN IMMEDIATE")
                        own.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('offers_fetched_at', ?)", (now_str,))
                        own.execute("COMMIT")
                        with self._lock:
                            self._fetched_str = now_str
                            self._fetched_dt = _parse_iso(now_str)
                        log.info("offers unchanged for %s (304 Not Modified, 0 bytes)", src)
                        continue
                    export = res.export or {}
                    if not export.get("offers"):
                        errors.append(f"{src}: 0 Angebote (Seitenstruktur evtl. geändert).")
                        log.warning("offer refresh returned 0 offers for %s", src)
                        continue
                    digest = hashlib.sha256(jdumps(export["offers"]).encode()).hexdigest()
                    prev_row = own.execute("SELECT value FROM meta WHERE key = ?", (f"offers_hash:{src}",)).fetchone()
                    if prev_row is None and src == "muskelmarkt":
                        prev_row = own.execute("SELECT value FROM meta WHERE key = 'offers_hash'").fetchone()
                    if prev_row and prev_row[0] == digest:
                        now_str = utc_now()
                        own.execute("BEGIN IMMEDIATE")
                        own.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('offers_fetched_at', ?)", (now_str,))
                        own.execute("COMMIT")
                        with self._lock:
                            self._fetched_str = now_str
                            self._fetched_dt = _parse_iso(now_str)
                        log.info("offers unchanged for %s (hash match, skipped DB rewrite)", src)
                    else:
                        count = import_export(own, export, source=src, etag=res.etag, last_modified=res.last_modified, content_hash=digest)
                        changed_any = True
                        log.info("offers refreshed for %s: %s (%s bytes)", src, count, res.bytes_transferred)
            finally:
                own.close()
            if changed_any:
                with self._lock:
                    self._invalidate()
            self.last_error = "; ".join(errors) if errors else None
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            log.warning("offer refresh failed: %s", self.last_error)
        finally:
            with self._lock:
                self._refreshing = False

    def builtin_mappings(self) -> tuple[int, dict[str, str]]:
        """Shared offer_id -> normalized builtin ingredient name mapping, computed once across all tenants."""
        stamp, offers = self.all_offers()
        with self._lock:
            if self._builtin_map is not None and self._builtin_map_stamp == stamp:
                return stamp, self._builtin_map
        from .catalog_seed import SEED
        raw_terms: list[tuple[str, str]] = []
        animal_by_name: dict[str, Any] = {}
        for item in SEED:
            cname = norm(item["name"])
            animal_by_name[cname] = item.get("animal")
            for label in (item["name"], *(item.get("synonyms") or ())):
                raw_terms.append((norm(label), cname))
        exact_single, multi_terms, known = _build_term_index(raw_terms)
        mapping: dict[str, str] = {}
        for offer in offers:
            matched = _match_offer_name(offer["name"], exact_single, multi_terms, known, animal_by_name.get)
            if matched:
                mapping[offer["id"]] = matched
        with self._lock:
            self._builtin_map = mapping
            self._builtin_map_stamp = stamp
            return stamp, mapping

    def all_offers(self) -> tuple[int, list[dict[str, Any]]]:
        """Return (stamp, cached pre-parsed offer dicts)."""
        with self._lock:
            if self._cache is not None:
                return self._stamp, self._cache
            parsed: list[dict[str, Any]] = []
            stores: set[str] = set()
            for row in self.conn.execute(
                "SELECT id, source, store, name, price_cents, regular_price_cents, unit_price_cents, unit_price_unit, "
                "pack_amount, pack_unit, valid_from, valid_until, nutrition, categories, can_stock_up, shelf_life_days, fetched_at "
                "FROM offer_cache"
            ):
                offer = dict(row)
                offer["nutrition"] = jloads(offer["nutrition"], {})
                offer["categories"] = jloads(offer["categories"], [])
                offer["_start"] = _parse_iso(offer["valid_from"])
                offer["_end"] = _parse_iso(offer["valid_until"])
                offer["_norm_name"] = norm(offer["name"])
                offer["_norm_store"] = norm(offer["store"])
                offer["_norm_cats"] = [norm(c) for c in offer["categories"]]
                parsed.append(offer)
                stores.add(offer["store"])
            self._cache = parsed
            self._chains = sorted(stores)
            return self._stamp, parsed

    def chains(self) -> list[str]:
        with self._lock:
            if self._chains is None:
                self.all_offers()
            return list(self._chains or [])


class OfferService:
    """Per-household view over an OfferStore, caching offer->ingredient mappings and active-by-day slices."""

    def __init__(self, store: OfferStore, catalog: Catalog, *, tz: Any = None) -> None:
        self.store = store
        self.catalog = catalog
        self.tz = tz or dt.timezone(dt.timedelta(hours=1))
        self._mapped_offers: list[dict[str, Any]] | None = None
        self._by_ing: dict[str, list[dict[str, Any]]] | None = None
        self._by_day: dict[dt.date, list[dict[str, Any]]] = {}
        self._map_stamp: tuple | None = None

    @property
    def last_error(self) -> str | None:
        return self.store.last_error

    def fetched_at(self) -> dt.datetime | None:
        return self.store.fetched_at()

    def ensure_fresh(self) -> None:
        self.store.ensure_fresh()

    def chains(self) -> list[str]:
        return self.store.chains()

    # --- matching (reuses shared builtin map; only runs matcher for custom tenant ingredients) ---
    def _ensure_mapped(self) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        offer_stamp, offers = self.store.all_offers()
        cat_stamp = self.catalog.stamp()
        stamp = (offer_stamp, cat_stamp)
        if self._mapped_offers is not None and self._by_ing is not None and stamp == self._map_stamp:
            return self._mapped_offers, self._by_ing

        _, builtin_map = self.store.builtin_mappings()
        exact_by_norm = self.catalog.exact_map()
        custom_terms = self.catalog.custom_terms()
        if custom_terms:
            exact_single, multi_terms, known = _build_term_index(self.catalog.terms())
        else:
            exact_single, multi_terms, known = {}, [], set()

        mapped_offers: list[dict[str, Any]] = []
        by_ing: dict[str, list[dict[str, Any]]] = {}
        is_animal = lambda iid: bool(self.catalog.get(iid).get("animal"))  # noqa: E731
        for offer in offers:
            cname = builtin_map.get(offer["id"])
            ing_id = exact_by_norm.get(cname) if cname else None
            if ing_id is None and custom_terms:
                ing_id = _match_offer_name(offer["name"], exact_single, multi_terms, known, is_animal)
            item = dict(offer)
            item["ingredient_id"] = ing_id
            mapped_offers.append(item)
            if ing_id:
                by_ing.setdefault(ing_id, []).append(item)
        self._mapped_offers = mapped_offers
        self._by_ing = by_ing
        self._by_day.clear()
        self._map_stamp = stamp
        return mapped_offers, by_ing

    def active_offers(self, on: dt.date | None = None, at: dt.datetime | None = None) -> list[dict[str, Any]]:
        offers, _ = self._ensure_mapped()
        if on is not None:
            cached = self._by_day.get(on)
            if cached is not None:
                return cached
            day_start = dt.datetime.combine(on, dt.time(0), self.tz)
            day_end = day_start + dt.timedelta(days=1)
            active = [o for o in offers if (o["_start"] is None or o["_start"] < day_end)
                      and (o["_end"] is None or o["_end"] >= day_start)]
            if len(self._by_day) > 16:
                self._by_day.clear()
            self._by_day[on] = active
            return active
        ref_at = at or dt.datetime.now(dt.timezone.utc)
        return [o for o in offers if (o["_start"] is None or o["_start"] <= ref_at)
                and (o["_end"] is None or ref_at <= o["_end"])]

    def for_ingredients(self, ingredient_ids: set[str], on: dt.date) -> dict[str, list[dict[str, Any]]]:
        _, by_ing = self._ensure_mapped()
        day_start = dt.datetime.combine(on, dt.time(0), self.tz)
        day_end = day_start + dt.timedelta(days=1)
        result: dict[str, list[dict[str, Any]]] = {}
        for ing_id in ingredient_ids:
            bucket = by_ing.get(ing_id)
            if not bucket:
                continue
            valid = [o for o in bucket if (o["_start"] is None or o["_start"] < day_end)
                     and (o["_end"] is None or o["_end"] >= day_start)]
            if valid:
                result[ing_id] = valid
        return result


def offer_metrics(offer: Mapping[str, Any]) -> tuple[float | None, int | None]:
    """Return (protein_per_euro_g, discount_pct) for an offer."""
    protein = (offer.get("nutrition") or {}).get("protein_g")
    per_euro: float | None = None
    if protein and offer.get("pack_amount") and offer.get("price_cents") and offer.get("pack_unit") in ("g", "ml"):
        per_euro = round(protein * offer["pack_amount"] / 100 / (offer["price_cents"] / 100), 1)
    disc: int | None = None
    if offer.get("price_cents") and offer.get("regular_price_cents") and offer["regular_price_cents"] > offer["price_cents"]:
        disc = round(100 * (1 - offer["price_cents"] / offer["regular_price_cents"]))
    return per_euro, disc


def offer_pack_in_base(offer: Mapping[str, Any], ing: Mapping[str, Any]) -> float | None:
    """Offer pack size expressed in the ingredient's base unit."""
    amount, unit = offer.get("pack_amount"), offer.get("pack_unit")
    if not amount:
        unit_price_unit = (offer.get("unit_price_unit") or "").casefold()
        if ing.get("g_per_piece") and unit_price_unit in ("", "stück", "stk", "st"):
            return 1.0 if ing["base_unit"] == "pc" else float(ing["g_per_piece"])
        return None
    base = ing["base_unit"]
    if unit == base:
        return amount
    grams = amount if unit == "g" else amount * (ing.get("density_g_per_ml") or 1.0) if unit == "ml" else \
        amount * ing["g_per_piece"] if unit == "pc" and ing.get("g_per_piece") else None
    if grams is None:
        return None
    if base == "g":
        return grams
    if base == "ml":
        return grams / (ing.get("density_g_per_ml") or 1.0)
    return grams / ing["g_per_piece"] if ing.get("g_per_piece") else None
