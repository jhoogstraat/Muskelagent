"""Recipe URL importer: extracts standardized schema.org JSON-LD Recipe data (Chefkoch, blogs, etc.)."""

from __future__ import annotations

import html
import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Any, Callable

from .core import KitchenBase, action, envelope
from .db import KitchenError
from .recipes import RecipeService

USER_AGENT = "Muskelagent-Kitchen/2.0 (+https://github.com/muskelagent)"
DEFAULT_TIMEOUT = 12.0
MAX_HTML_BYTES = 2 * 1024 * 1024  # 2 MiB

_ISO_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(r"(\d+(?:[.,]\d+)?)")
_UNICODE_FRACTIONS = {
    "¼": "0.25",
    "½": "0.5",
    "¾": "0.75",
    "⅓": "0.33",
    "⅔": "0.67",
    "⅛": "0.125",
    "⅜": "0.375",
    "⅝": "0.625",
    "⅞": "0.875",
}
_ASCII_FRACTION_RE = re.compile(r"\b(\d+)\s+(\d+)/(\d+)\b|\b(\d+)/(\d+)\b")


class _JsonLdExtractor(HTMLParser):
    """Collect raw text inside <script type="application/ld+json"> tags."""

    def __init__(self) -> None:
        super().__init__()
        self._in_jsonld = False
        self._buf: list[str] = []
        self.blocks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "script":
            return
        attr_map = {k.lower(): (v or "").lower() for k, v in attrs}
        if "ld+json" in attr_map.get("type", ""):
            self._in_jsonld = True
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._in_jsonld:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_jsonld:
            text = "".join(self._buf).strip()
            if text:
                self.blocks.append(text)
            self._in_jsonld = False
            self._buf = []


def _validate_public_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise KitchenError("validation_error", "Bitte eine gültige http(s)-URL angeben.")
    host = parsed.hostname
    if host.lower() in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        raise KitchenError("validation_error", "Lokale Adressen sind für den Rezept-Import nicht erlaubt.")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise KitchenError("validation_error", "Private oder lokale IP-Adressen sind nicht erlaubt.")
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None)
            for info in infos:
                addr = info[4][0]
                ip = ipaddress.ip_address(addr)
                if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                    raise KitchenError("validation_error", "Ziel-Host löst auf eine private/lokale IP auf.")
        except socket.gaierror:
            pass  # Let the HTTP fetch report DNS failure cleanly
    return parsed.geturl()


def fetch_url_text(url: str, *, timeout: float = DEFAULT_TIMEOUT) -> str:
    clean_url = _validate_public_url(url)
    req = urllib.request.Request(
        clean_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/ld+json,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(MAX_HTML_BYTES + 1)
            if len(raw) > MAX_HTML_BYTES:
                raw = raw[:MAX_HTML_BYTES]
            charset = resp.headers.get_content_charset() or "utf-8"
            return raw.decode(charset, errors="replace")
    except urllib.error.HTTPError as err:
        raise KitchenError("fetch_error", f"Seite antwortete mit HTTP {err.code}.", {"url": clean_url, "status": err.code}) from err
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        raise KitchenError("fetch_error", f"Seite konnte nicht geladen werden: {err}", {"url": clean_url}) from err


def parse_iso_duration_minutes(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(round(value)) if value > 0 else None
    text = str(value).strip()
    if not text:
        return None
    m = _ISO_DURATION_RE.match(text)
    if not m:
        num = _NUMBER_RE.search(text)
        return int(round(float(num.group(1).replace(",", ".")))) if num else None
    days = int(m.group("days") or 0)
    hours = int(m.group("hours") or 0)
    minutes = int(m.group("minutes") or 0)
    seconds = int(m.group("seconds") or 0)
    total = days * 1440 + hours * 60 + minutes + (1 if seconds >= 30 else 0)
    return total if total > 0 else None


def _parse_servings(value: Any) -> float:
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    if isinstance(value, list):
        for item in value:
            parsed = _parse_servings(item)
            if parsed > 0:
                return parsed
        return 2.0
    if isinstance(value, str):
        m = _NUMBER_RE.search(value)
        if m:
            num = float(m.group(1).replace(",", "."))
            if num > 0:
                return num
    return 2.0


def _clean_text(value: Any) -> str:
    text = html.unescape(str(value or ""))
    text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(text.split())


def _normalize_ingredient_line(raw: str) -> str:
    text = _clean_text(raw)
    for frac, dec in _UNICODE_FRACTIONS.items():
        text = re.sub(rf"(\d)\s*{re.escape(frac)}", lambda m, d=dec: f"{int(m.group(1)) + float(d):g}", text)
        text = text.replace(frac, dec)

    def _replace_ascii_frac(m: re.Match[str]) -> str:
        if m.group(1) is not None:
            whole, num, den = int(m.group(1)), int(m.group(2)), int(m.group(3))
            return f"{whole + num / den:g}" if den else m.group(0)
        num, den = int(m.group(4)), int(m.group(5))
        return f"{num / den:g}" if den else m.group(0)

    text = _ASCII_FRACTION_RE.sub(_replace_ascii_frac, text)
    # Strip trailing parenthetical prep notes only when empty/noise; keep main string readable
    return " ".join(text.split())


def _parse_instructions(raw: Any) -> str | None:
    steps: list[str] = []

    def _collect(node: Any) -> None:
        if isinstance(node, str):
            cleaned = _clean_text(node)
            if cleaned:
                steps.append(cleaned)
        elif isinstance(node, list):
            for item in node:
                _collect(item)
        elif isinstance(node, dict):
            node_type = str(node.get("@type") or "").lower()
            if "howtosection" in node_type and node.get("name"):
                steps.append(f"{_clean_text(node['name'])}:")
            if "itemListElement" in node:
                _collect(node["itemListElement"])
            elif "text" in node:
                _collect(node["text"])
            elif "name" in node and "howtosection" not in node_type:
                _collect(node["name"])

    _collect(raw)
    return "\n".join(steps) if steps else None


def _parse_tags(node: dict[str, Any]) -> list[str]:
    tags: list[str] = []
    for key in ("recipeCategory", "recipeCuisine", "keywords"):
        val = node.get(key)
        if isinstance(val, str):
            tags.extend(t.strip() for t in re.split(r"[,;]+", val) if t.strip())
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    tags.append(item.strip())
    deduped: list[str] = []
    seen: set[str] = set()
    for t in tags:
        low = t.casefold()
        if low not in seen:
            seen.add(low)
            deduped.append(_clean_text(t))
    return deduped[:12]


def _parse_nutrition(raw: Any) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    mapping = {
        "calories": "kcal",
        "proteinContent": "protein_g",
        "carbohydrateContent": "carbs_g",
        "fatContent": "fat_g",
    }
    out: dict[str, float] = {}
    for src_key, dst_key in mapping.items():
        val = raw.get(src_key)
        if val is None:
            continue
        m = _NUMBER_RE.search(str(val))
        if m:
            out[dst_key] = round(float(m.group(1).replace(",", ".")), 1)
    return out or None


def _is_recipe_node(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    t = obj.get("@type")
    if isinstance(t, str):
        return t.lower() == "recipe" or t.lower().endswith("/recipe")
    if isinstance(t, list):
        return any(isinstance(x, str) and (x.lower() == "recipe" or x.lower().endswith("/recipe")) for x in t)
    return False


def _find_recipe_in_json(data: Any) -> dict[str, Any] | None:
    if isinstance(data, dict):
        if _is_recipe_node(data):
            return data
        graph = data.get("@graph")
        if isinstance(graph, list):
            for item in graph:
                found = _find_recipe_in_json(item)
                if found is not None:
                    return found
        for val in data.values():
            if isinstance(val, (dict, list)):
                found = _find_recipe_in_json(val)
                if found is not None:
                    return found
    elif isinstance(data, list):
        for item in data:
            found = _find_recipe_in_json(item)
            if found is not None:
                return found
    return None


def extract_recipe_from_html(content: str, *, source_url: str | None = None) -> dict[str, Any]:
    """Extract standardized recipe JSON from HTML containing schema.org JSON-LD or raw JSON-LD text."""
    stripped = content.strip()
    recipe_node: dict[str, Any] | None = None

    if stripped.startswith("{") or stripped.startswith("["):
        try:
            recipe_node = _find_recipe_in_json(json.loads(stripped))
        except json.JSONDecodeError:
            recipe_node = None

    if recipe_node is None:
        parser = _JsonLdExtractor()
        parser.feed(content)
        for block in parser.blocks:
            try:
                parsed = json.loads(block)
            except json.JSONDecodeError:
                # Some sites leave unescaped control chars in JSON-LD
                try:
                    parsed = json.loads(re.sub(r"[\x00-\x1f]+", " ", block))
                except json.JSONDecodeError:
                    continue
            recipe_node = _find_recipe_in_json(parsed)
            if recipe_node is not None:
                break

    if recipe_node is None:
        raise KitchenError(
            "parse_error",
            "Auf dieser Seite wurde kein schema.org Recipe (JSON-LD) gefunden.",
            {"url": source_url},
        )

    name = _clean_text(recipe_node.get("name"))
    if not name:
        raise KitchenError("parse_error", "Rezept-JSON-LD enthält keinen Namen.", {"url": source_url})

    raw_ings = recipe_node.get("recipeIngredient") or recipe_node.get("ingredients") or []
    if isinstance(raw_ings, str):
        raw_ings = [line.strip() for line in raw_ings.splitlines() if line.strip()]
    ingredients = [_normalize_ingredient_line(str(i)) for i in raw_ings if str(i).strip()]
    if not ingredients:
        raise KitchenError("parse_error", f"Rezept „{name}“ enthält keine Zutatenliste.", {"url": source_url})

    prep_min = parse_iso_duration_minutes(recipe_node.get("prepTime"))
    cook_min = parse_iso_duration_minutes(recipe_node.get("cookTime"))
    total_min = parse_iso_duration_minutes(recipe_node.get("totalTime"))
    if prep_min is None and cook_min is None and total_min is not None:
        cook_min = total_min

    servings = _parse_servings(recipe_node.get("recipeYield"))
    tags = _parse_tags(recipe_node)
    instructions = _parse_instructions(recipe_node.get("recipeInstructions"))
    nutrition = _parse_nutrition(recipe_node.get("nutrition"))

    return {
        "schema": "kitchen.recipe.v1",
        "name": name,
        "servings": servings,
        "prep_min": prep_min,
        "cook_min": cook_min,
        "tags": tags,
        "ingredients": ingredients,
        "instructions": instructions,
        "nutrition_from_source": nutrition,
        "source_url": source_url,
    }


class RecipeImportService:
    def __init__(
        self,
        core: KitchenBase,
        recipes: RecipeService,
        *,
        fetcher: Callable[[str], str] | None = None,
    ) -> None:
        self.core = core
        self.recipes = recipes
        self._fetcher = fetcher or fetch_url_text

    def import_recipe(
        self,
        *,
        url: str | None = None,
        html_or_jsonld: str | None = None,
        save: bool = True,
        name_override: str | None = None,
        servings_override: float | None = None,
    ) -> dict[str, Any]:
        if not url and not html_or_jsonld:
            raise KitchenError("validation_error", "Bitte entweder url oder html_or_jsonld angeben.")
        raw_content = html_or_jsonld if html_or_jsonld is not None else self._fetcher(url or "")
        extracted = extract_recipe_from_html(raw_content, source_url=url)
        if name_override and name_override.strip():
            extracted["name"] = name_override.strip()
        if servings_override is not None and servings_override > 0:
            extracted["servings"] = float(servings_override)

        if not save:
            return envelope(
                f"Rezept „{extracted['name']}“ aus URL gelesen ({len(extracted['ingredients'])} Zutaten, nicht gespeichert).",
                {"extracted": extracted, "saved": False},
                next_actions=[action("save_recipe", "Rezept speichern", {"recipe": {
                    "name": extracted["name"],
                    "servings": extracted["servings"],
                    "ingredients": extracted["ingredients"],
                    "prep_min": extracted["prep_min"],
                    "cook_min": extracted["cook_min"],
                    "tags": extracted["tags"],
                    "instructions": extracted["instructions"],
                }})],
            )

        def run() -> dict[str, Any]:
            recipe_input = {
                "name": extracted["name"],
                "servings": extracted["servings"],
                "ingredients": extracted["ingredients"],
                "prep_min": extracted["prep_min"],
                "cook_min": extracted["cook_min"],
                "tags": extracted["tags"],
                "instructions": extracted["instructions"],
            }
            try:
                stored, warnings = self.recipes.store_recipe(recipe_input, source=url or "url_import")
            except KitchenError as err:
                # Return the standardized extracted JSON even if an ingredient needs clarification or missing qty
                return envelope(
                    f"Rezept „{extracted['name']}“ gelesen, aber noch nicht gespeichert: {err.message}",
                    {"extracted": extracted, "saved": False, "error": {"code": err.code, "message": err.message, "details": err.details}},
                    warnings=[err.message],
                    ask_user=err.ask_user,
                    next_actions=[action("save_recipe", "Zutaten ggf. anpassen und Rezept speichern")],
                )
            info = self.recipes.recipe_summary(stored, extracted["servings"])
            info.pop("used_offer_nutrition", None)
            payload = {
                "saved": True,
                "recipe": info,
                "extracted": extracted,
            }
            return envelope(
                f"Rezept „{stored['name']}“ importiert und gespeichert ({len(stored['ingredients'])} Zutaten).",
                payload,
                warnings=warnings,
                next_actions=[
                    action("plan_meals", "Importiertes Rezept direkt einplanen", {"meals": [{"recipe": stored["name"]}]}),
                    action("undo_last_action", "Falls der Import nicht passt"),
                ],
            )

        return self.core.command("import_recipe", {"url": url, "name": extracted["name"], "save": save}, run)
