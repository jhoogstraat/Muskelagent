"""Offer cache: shared MuskelMarkt fetcher/cache (gzip + conditional GET), in-memory index, O(L) ingredient mapping."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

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
_SPLIT_RE = re.compile(r"\s(?:mit|in|im|ohne|zero|oder|aus|für|nach|vom|/)\s")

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
                  etag: str | None = None, last_modified: str | None = None,
                  content_hash: str | None = None) -> int:
    """Replace the Muskelmarkt part of the cache with a fresh export."""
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
            f"muskelmarkt:{offer['id']}", "muskelmarkt", offer["supermarket"], offer["name"], current,
            _cents(price.get("regular_eur")), unit_cents, unit_price.get("unit"),
            size[0] if size else None, size[1] if size else None,
            period.get("starts_at"), period.get("ends_at"), jdumps(nutr) if nutr else "{}",
            jdumps(features.get("categories") or []),
            None if features.get("can_stock_up") is None else int(features["can_stock_up"]),
            features.get("shelf_life_days"), None, None, fetched,
        ))
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM offer_cache WHERE source = 'muskelmarkt'")
        conn.executemany(
            "INSERT OR REPLACE INTO offer_cache (id, source, store, name, price_cents, regular_price_cents, unit_price_cents, "
            "unit_price_unit, pack_amount, pack_unit, valid_from, valid_until, nutrition, categories, can_stock_up, "
            "shelf_life_days, storage_instructions, usage_hint, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('offers_fetched_at', ?)", (fetched,))
        if etag is not None:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('offers_etag', ?)", (etag,))
        if last_modified is not None:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('offers_last_modified', ?)", (last_modified,))
        if content_hash is not None:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('offers_hash', ?)", (content_hash,))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return len(rows)


class OfferStore:
    """Shared offer database + in-memory cache + single background MuskelMarkt refresher."""

    def __init__(self, db_path: Path, *, conn: sqlite3.Connection | None = None,
                 offers_file: Path | None = None, auto_refresh: bool = True) -> None:
        self.db_path = db_path
        self._owns_conn = conn is None
        self.conn = conn if conn is not None else connect(db_path)
        if self._owns_conn:
            self.conn.executescript(OFFER_SCHEMA)
        self.offers_file = offers_file
        self.auto_refresh = auto_refresh
        self._lock = threading.RLock()
        self._refreshing = False
        self._cache: list[dict[str, Any]] | None = None
        self._chains: list[str] | None = None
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

    def _refresh(self, etag: str | None, last_modified: str | None) -> None:
        try:
            import muskelmarkt_extractor as extractor
            res = extractor.download_conditional(extractor.DEFAULT_URL, etag=etag, last_modified=last_modified)
            own = connect(self.db_path)
            try:
                if res.not_modified:
                    now_str = utc_now()
                    own.execute("BEGIN IMMEDIATE")
                    own.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('offers_fetched_at', ?)", (now_str,))
                    own.execute("COMMIT")
                    with self._lock:
                        self._fetched_str = now_str
                        self._fetched_dt = _parse_iso(now_str)
                    log.info("offers unchanged (304 Not Modified, 0 bytes)")
                    self.last_error = None
                else:
                    assert res.html is not None
                    export = extractor.extract_export(res.html, extractor.DEFAULT_URL)
                    if not export.get("offers"):
                        self.last_error = "MuskelMarkt lieferte 0 Angebote (Seitenstruktur evtl. geändert)."
                        log.warning("offer refresh returned 0 offers")
                    else:
                        digest = hashlib.sha256(jdumps(export["offers"]).encode()).hexdigest()
                        prev_row = own.execute("SELECT value FROM meta WHERE key = 'offers_hash'").fetchone()
                        if prev_row and prev_row[0] == digest:
                            now_str = utc_now()
                            own.execute("BEGIN IMMEDIATE")
                            own.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('offers_fetched_at', ?)", (now_str,))
                            own.execute("COMMIT")
                            with self._lock:
                                self._fetched_str = now_str
                                self._fetched_dt = _parse_iso(now_str)
                            log.info("offers unchanged (hash match, skipped DB rewrite)")
                        else:
                            count = import_export(own, export, etag=res.etag, last_modified=res.last_modified, content_hash=digest)
                            with self._lock:
                                self._invalidate()
                            log.info("offers refreshed: %s (%s bytes)", count, res.bytes_transferred)
                        self.last_error = None
            finally:
                own.close()
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            log.warning("offer refresh failed: %s", self.last_error)
        finally:
            with self._lock:
                self._refreshing = False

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

    # --- matching (O(L) dict lookups per word) -------------------------------------------
    def _ensure_mapped(self) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        offer_stamp, offers = self.store.all_offers()
        cat_stamp = self.catalog.stamp()
        stamp = (offer_stamp, cat_stamp)
        if self._mapped_offers is not None and self._by_ing is not None and stamp == self._map_stamp:
            return self._mapped_offers, self._by_ing

        raw_terms = self.catalog.terms()
        exact_single: dict[str, str] = {}
        multi_terms: list[tuple[str, str]] = []
        known: set[str] = set()
        for t, ing_id in raw_terms:
            if len(t) >= 4:
                known.add(t)
            if len(t) < 2 or t in GENERIC:
                continue
            if " " in t:
                multi_terms.append((t, ing_id))
            else:
                exact_single[t] = ing_id

        mapped_offers: list[dict[str, Any]] = []
        by_ing: dict[str, list[dict[str, Any]]] = {}
        for offer in offers:
            ing_id = self._match_offer(offer["name"], exact_single, multi_terms, known)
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

    def _match_offer(self, offer_name: str, exact_single: dict[str, str], multi_terms: list[tuple[str, str]],
                     known: set[str]) -> str | None:
        title = offer_name.casefold().split(", ")[0]
        title = _SPLIT_RE.split(f" {title} ")[0]
        words = [w for w in norm(title).split() if w not in NOISE and not any(ch.isdigit() for ch in w)]
        if not words:
            return None
        text = " ".join(words)
        vegan = any(w.startswith(("vegan", "pflanzlich", "veggie", "plant")) for w in words)
        best: tuple[float, str] | None = None

        def consider(score: float, ing_id: str) -> None:
            nonlocal best
            if best is not None and score <= best[0]:
                return
            if vegan and self.catalog.get(ing_id).get("animal"):
                return
            best = (score, ing_id)

        for term, ing_id in multi_terms:
            if term in text:
                consider(200 + len(term) + (len(words) - 1) * 0.5, ing_id)

        for position, word in enumerate(words):
            pos_bonus = position * 0.5
            for form in variants(word):
                ing_id = exact_single.get(form)
                if ing_id is not None:
                    consider(200 + len(form) + pos_bonus, ing_id)
                n = len(form)
                if n >= 6:
                    # Suffix match: form = prefix (len>=2) + term (len>=4)
                    for i in range(2, n - 3):
                        tid = exact_single.get(form[i:])
                        if tid is not None and not _has_known_affix(form[:i], known):
                            consider(100 + (n - i) + pos_bonus, tid)
                if n >= 5:
                    # Prefix + cut-word match: form = term (len>=4) + cuts
                    for j in range(4, n):
                        tid = exact_single.get(form[:j])
                        if tid is not None and _only_cuts(form[j:]):
                            consider(150 + j + pos_bonus, tid)
        return best[1] if best else None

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


def offer_pack_in_base(offer: dict[str, Any], ing: dict[str, Any]) -> float | None:
    """Offer pack size expressed in the ingredient's base unit."""
    amount, unit = offer.get("pack_amount"), offer.get("pack_unit")
    if not amount:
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
