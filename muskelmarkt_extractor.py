#!/usr/bin/env python3
"""Export current MuskelMarkt supermarket offers as stable, agent-friendly JSON.

The page already combines offers from Aldi, Edeka, Kaufland, Lidl, Rewe, etc.
This extractor keeps its published product data intact and normalizes the parts
an nutrition/recommendation agent needs for deterministic filtering.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import re
import sys
import zlib
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen

DEFAULT_URL = "https://www.muskelmarkt.de/app1.php"
SCHEMA_VERSION = "1.0"

_UNIT_PRICE_RE = re.compile(r"([0-9]+(?:[.,][0-9]+)?)\s*€\s*/\s*([A-Za-z]+)")
_PROT_EUR_RE = re.compile(r"([0-9]+(?:[.,][0-9]+)?)\s*g\s+Prot\./€")


def decimal(value: str | None) -> float | None:
    if not value:
        return None
    try:
        cleaned = value.strip()
        if "," in cleaned:
            cleaned = cleaned.replace(".", "").replace(",", ".")
        return float(cleaned)
    except ValueError:
        return None


def iso_datetime(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value).astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    except ValueError:
        return value


def unit_price(value: str | None) -> dict[str, Any] | None:
    if not value:
        return None
    match = _UNIT_PRICE_RE.search(value)
    if not match:
        return {"display": value}
    return {"amount_eur": decimal(match.group(1)), "unit": match.group(2).lower(), "display": value}


def protein_per_euro(text: str) -> float | None:
    match = _PROT_EUR_RE.search(text)
    return decimal(match.group(1)) if match else None


class OfferCards(HTMLParser):
    """Minimal dependency-free parser for the offer-card data contract."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.offers: list[dict[str, Any]] = []
        self._card: dict[str, Any] | None = None
        self._article_depth = 0
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._card is None:
            if tag != "article":
                return
            attributes = dict(attrs)
            if "offer-card" in (attributes.get("class") or "").split():
                self._card = attributes
                self._article_depth = 1
                self._text = []
            return
        if tag == "article":
            self._article_depth += 1
        elif tag == "img":
            for k, v in attrs:
                if k == "data-large" and v:
                    self._card["_image"] = v
                    break
        elif tag == "button":
            for k, v in attrs:
                if k == "data-suggestion" and v:
                    self._card["_suggestion"] = v
                    break

    def handle_endtag(self, tag: str) -> None:
        if self._card is not None and tag == "article":
            self._article_depth -= 1
            if self._article_depth == 0:
                self._card["_text"] = " ".join("".join(self._text).split())
                self.offers.append(self._card)
                self._card = None

    def handle_data(self, data: str) -> None:
        if self._card is not None:
            self._text.append(data)


def as_bool(value: str | None) -> bool | None:
    return None if value is None or value == "" else value == "1"


def normalize(card: dict[str, Any], source_url: str) -> dict[str, Any] | None:
    if not (card.get("data-id") and card.get("data-name") and card.get("data-store")):
        return None
    text = card.get("_text", "")
    categories = [x.strip() for x in card.get("data-categories", "").split(",") if x.strip()]
    up_match = _UNIT_PRICE_RE.search(text)
    return {
        "id": card.get("data-id"),
        "supermarket": card.get("data-store"),
        "name": card.get("data-name"),
        "price": {
            "current_eur": decimal(card.get("data-price")),
            "regular_eur": decimal(card.get("data-normal-price")),
            "unit_price": unit_price(up_match.group(0)) if up_match else None,
        },
        "offer_period": {
            "starts_at": iso_datetime(card.get("data-offer-start")),
            "ends_at": iso_datetime(card.get("data-offer-end")),
        },
        "nutrition_per_100g": {
            "protein_g": decimal(card.get("data-protein")),
            "carbohydrates_g": decimal(card.get("data-carbs")),
            "fat_g": decimal(card.get("data-fat")),
            "energy_kcal": decimal(card.get("data-kcal")),
        },
        "agent_features": {
            "protein_per_euro_g": protein_per_euro(text),
            "categories": categories,
            "can_stock_up": as_bool(card.get("data-can-stock-up")),
            "shelf_life_days": decimal(card.get("data-shelf-life")),
            "shelf_life_after_expiry_days": decimal(card.get("data-shelf-life-after-expiry")),
            "storage_instructions": card.get("data-storage-instructions") or None,
            "usage_hint": card.get("_suggestion") or None,
        },
        "source": {
            "url": source_url,
            "catalog_page": decimal(card.get("data-catalog-page")),
            "image_url": urljoin(source_url, card["_image"]) if card.get("_image") else None,
        },
    }


@dataclass(frozen=True)
class FetchResult:
    html: str | None  # None when 304 Not Modified
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False
    bytes_transferred: int = 0


def _decode_body(raw: bytes, encoding: str | None, charset: str) -> str:
    enc = (encoding or "").lower()
    if "gzip" in enc:
        raw = gzip.decompress(raw)
    elif "deflate" in enc:
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            raw = zlib.decompress(raw, -zlib.MAX_WBITS)
    return raw.decode(charset, errors="replace")


def download_conditional(url: str, *, etag: str | None = None, last_modified: str | None = None,
                         timeout: int = 30) -> FetchResult:
    """Download URL with gzip/deflate compression and conditional GET (ETag / Last-Modified)."""
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; meal-offer-export/1.0)",
        "Accept-Encoding": "gzip, deflate",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    request = Request(url, headers=headers)
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read()
            charset = response.headers.get_content_charset() or "utf-8"
            html = _decode_body(raw, response.headers.get("Content-Encoding"), charset)
            return FetchResult(
                html=html,
                etag=response.headers.get("ETag"),
                last_modified=response.headers.get("Last-Modified"),
                not_modified=False,
                bytes_transferred=len(raw),
            )
    except HTTPError as error:
        if error.code == 304:
            return FetchResult(
                html=None,
                etag=error.headers.get("ETag") or etag,
                last_modified=error.headers.get("Last-Modified") or last_modified,
                not_modified=True,
                bytes_transferred=0,
            )
        raise RuntimeError(f"Could not download {url}: {error}") from error
    except (URLError, TimeoutError) as error:
        raise RuntimeError(f"Could not download {url}: {error}") from error


def download(url: str) -> str:
    result = download_conditional(url)
    assert result.html is not None
    return result.html


def extract_export(html: str, source_url: str = DEFAULT_URL, stores: set[str] | None = None) -> dict[str, Any]:
    cards = OfferCards()
    cards.feed(html)
    offers = [o for card in cards.offers if (o := normalize(card, source_url)) is not None]
    if stores:
        offers = [offer for offer in offers if offer["supermarket"] in stores]
    return {
        "schema_version": SCHEMA_VERSION,
        "source": {"name": "MuskelMarkt", "url": source_url},
        "retrieved_at": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "offer_count": len(offers),
        "offers": offers,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL, help="Offer page to extract")
    parser.add_argument("--store", action="append", help="Only export this supermarket (repeatable, exact name)")
    parser.add_argument("--input-html", type=Path, help="Parse a saved page instead of downloading it")
    parser.add_argument("--output", type=Path, help="Write JSON to this file (stdout by default)")
    args = parser.parse_args()

    html = args.input_html.read_text(encoding="utf-8") if args.input_html else download(args.url)
    export = extract_export(html, args.url, set(args.store) if args.store else None)
    rendered = json.dumps(export, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
