"""MCP facade: intent tools with guiding descriptions, over stdio or multi-tenant Streamable HTTP."""

from __future__ import annotations

import argparse
from collections import OrderedDict
import contextvars
import functools
import hmac
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Callable, Literal

import anyio
from pydantic import BaseModel, Field

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .auth import KitchenOAuthProvider, render_login_page
from .db import KitchenError, connect
from .offers import OfferStore
from .status import GUIDE, Kitchen

DEFAULT_DB = Path.home() / ".local" / "share" / "muskelagent" / "kitchen.sqlite3"
API_VERSION = "2.0"
log = logging.getLogger("kitchen")
_TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_active_kitchen: contextvars.ContextVar[Kitchen | None] = contextvars.ContextVar("active_kitchen", default=None)


# --- multi-tenancy --------------------------------------------------------------------------
def parse_tenants(raw: str) -> dict[str, str]:
    """Parse tenant map into {token: household_id} from JSON '{"house":"token"}' or 'house=token,house2=token2'."""
    text = raw.strip()
    if not text:
        return {}
    if text.startswith("{"):
        pairs = json.loads(text)
        if not isinstance(pairs, dict):
            raise ValueError("KITCHEN_TENANTS JSON must be an object mapping household -> token")
        items = list(pairs.items())
    else:
        items = []
        for entry in re.split(r"[,\n]+", text):
            entry = entry.strip()
            if not entry or entry.startswith("#"):
                continue
            if "=" not in entry:
                raise ValueError(f"Invalid tenant entry {entry!r}; expected household=token")
            house, token = entry.split("=", 1)
            items.append((house.strip(), token.strip()))
    token_to_house: dict[str, str] = {}
    for house, token in items:
        if not _TENANT_RE.match(house):
            raise ValueError(f"Invalid household id {house!r} (use letters, digits, -, _)")
        if not token or "/" in token:
            raise ValueError(f"Invalid token for household {house!r}")
        if token in token_to_house:
            raise ValueError(f"Duplicate token assigned to {house!r} and {token_to_house[token]!r}")
        token_to_house[token] = house
    return token_to_house


class SessionRegistry:
    """Thread-safe MCP session -> owner binding with SQLite persistence across restarts."""

    def __init__(self, db_path: Path | None = None, *, max_cached: int = 10000) -> None:
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, str] = OrderedDict()
        self._max_cached = max_cached
        self._conn = connect(db_path) if db_path is not None else None
        if self._conn is not None:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS mcp_session (sid TEXT PRIMARY KEY, owner TEXT NOT NULL, updated_at REAL NOT NULL)"
            )
            self._conn.commit()

    def get(self, sid: str) -> str | None:
        with self._lock:
            owner = self._cache.get(sid)
            if owner is not None:
                self._cache.move_to_end(sid)
                return owner
            if self._conn is not None:
                row = self._conn.execute("SELECT owner FROM mcp_session WHERE sid = ?", (sid,)).fetchone()
                if row is not None:
                    self._remember(sid, row[0])
                    return row[0]
            return None

    def bind(self, sid: str, owner: str) -> None:
        with self._lock:
            self._remember(sid, owner)
            if self._conn is not None:
                self._conn.execute(
                    "INSERT OR REPLACE INTO mcp_session (sid, owner, updated_at) VALUES (?, ?, ?)",
                    (sid, owner, time.time()),
                )
                self._conn.commit()

    def delete(self, sid: str) -> None:
        with self._lock:
            self._cache.pop(sid, None)
            if self._conn is not None:
                self._conn.execute("DELETE FROM mcp_session WHERE sid = ?", (sid,))
                self._conn.commit()

    def _remember(self, sid: str, owner: str) -> None:
        self._cache[sid] = owner
        self._cache.move_to_end(sid)
        while len(self._cache) > self._max_cached:
            self._cache.popitem(last=False)

    def close(self) -> None:
        with self._lock:
            self._cache.clear()
            if self._conn is not None:
                self._conn.close()
                self._conn = None


class TenantManager:
    """Manages isolated per-household Kitchen instances backed by one shared OfferStore."""

    def __init__(self, *, tenants_dir: Path, token_to_house: dict[str, str], default_db: Path | None = None,
                 offers_db: Path | None = None, offers_file: Path | None = None, auto_refresh: bool = True,
                 max_open_tenants: int = 64, oauth_provider: KitchenOAuthProvider | None = None) -> None:
        self.tenants_dir = tenants_dir
        self.token_to_house = dict(token_to_house)
        self.default_db = default_db
        self.max_open_tenants = max(1, max_open_tenants)
        self.oauth_provider = oauth_provider
        self._lock = threading.RLock()
        self._kitchens: OrderedDict[str, Kitchen] = OrderedDict()
        self.offer_store = OfferStore(offers_db or (tenants_dir / "offers.sqlite3"),
                                      offers_file=offers_file, auto_refresh=auto_refresh)
        self.sessions = SessionRegistry(tenants_dir / "sessions.sqlite3")

    def resolve_token(self, candidate: str) -> str | None:
        for token, house in self.token_to_house.items():
            if hmac.compare_digest(candidate, token):
                return house
        return None

    def get(self, house: str) -> Kitchen:
        with self._lock:
            k = self._kitchens.get(house)
            if k is not None:
                self._kitchens.move_to_end(house)
                return k
            if house == "default" and self.default_db is not None:
                db_path = self.default_db
            else:
                if not _TENANT_RE.match(house):
                    raise ValueError(f"Invalid household id {house!r}")
                db_path = self.tenants_dir / f"{house}.sqlite3"
            k = Kitchen(db_path, offer_store=self.offer_store)
            self._kitchens[house] = k
            while len(self._kitchens) > self.max_open_tenants:
                _, evicted = self._kitchens.popitem(last=False)
                evicted.close()
            return k

    def close(self) -> None:
        with self._lock:
            for k in self._kitchens.values():
                k.close()
            self._kitchens.clear()
            self.offer_store.close()
            self.sessions.close()
            if self.oauth_provider is not None:
                self.oauth_provider.close()


# --- input models ---------------------------------------------------------------------------
class Item(BaseModel):
    name: str = Field(description="Zutat, gern mit Menge: '500 g Hähnchenbrust', '2 Zwiebeln', 'Feta'")
    qty: float | None = Field(None, description="Menge, falls nicht im Namen")
    unit: str | None = Field(None, description="g, kg, ml, l, Stück, EL, TL, Packung, Dose, Becher …")
    details: dict[str, Any] | None = Field(None, description="Nur für neue, unbekannte Zutaten: allergens (Liste), animal "
                                                             "(meat/fish/dairy/egg/null), category, kcal, protein_g, carbs_g, fat_g pro 100 g. "
                                                             "Unbekannter Haushaltsartikel (kein Lebensmittel): {non_food: true}")


class PantryItem(Item):
    action: Literal["add", "set", "use", "discard", "move", "level"] = Field(
        "add", description="add=dazu, set=genaue Ist-Menge, use=verbraucht, discard=weggeworfen, move=Lagerort wechseln "
                           "(z. B. einfrieren), level=Füllstand Grundzutat")
    location: str | None = Field(None, description="Kühlschrank, Tiefkühler oder Vorrat; sonst üblicher Ort der Zutat")
    best_before: str | None = Field(None, description="MHD, z. B. '2026-12-03' oder '3.12.'; ohne Angabe schätzt der Server")
    level: str | None = Field(None, description="Für Grundzutaten (Salz, Öl) und Haushaltsartikel (Klopapier): voll, knapp, leer")
    lasts_days: float | None = Field(None, description="Nur Haushaltsartikel: so viele Tage hält eine Packung bei uns")
    track: bool | None = Field(None, description="Nur Haushaltsartikel: false = nicht mehr ans Nachkaufen erinnern")


class BoughtItem(Item):
    price_eur: float | None = Field(None, description="Bezahlter Preis für diese Position, wenn bekannt")
    best_before: str | None = None
    location: str | None = None


class Recipe(BaseModel):
    name: str
    servings: float = Field(2, description="Für wie viele Portionen die Mengen gelten")
    ingredients: list[str | Item] = Field(description="Zutaten mit Mengen für `servings` Portionen, z. B. '300 g Spaghetti'")
    prep_min: int | None = None
    cook_min: int | None = None
    tags: list[str] | None = Field(None, description="z. B. vegetarisch, schnell, meal-prep, frühstück")
    instructions: str | None = Field(None, description="Kurze Zubereitung")
    cooked_shelf_life_days: float | None = Field(None, description="Wie lange Reste halten (Standard 3)")


class Meal(BaseModel):
    recipe: str | Recipe | None = Field(None, description="Name eines gespeicherten Rezepts, ein neues Rezept-Objekt, 'Reste', "
                                                          "'auto' (Server wählt) oder 'nichts' (Termin frei lassen)")
    date: str | None = Field(None, description="Tag: '2026-11-25', 'morgen', 'Dienstag'. Ohne Datum: nächster freier Termin")
    meal_type: str | None = Field(None, description="Frühstück, Mittagessen, Abendessen, Snack")
    servings: float | None = Field(None, description="Nur wenn abweichend von der Haushaltsgröße")


class BatchPrep(BaseModel):
    recipe: str | Recipe = Field(description="Rezeptname oder neues Rezept-Objekt zum Vorkochen (Meal-Prep)")
    cook_date: str = Field(description="Tag, an dem vorgekocht wird, z. B. 'Sonntag' oder '2026-11-22'")
    eat_dates: list[str] = Field(description="Tage, an denen die vorgekochten Portionen gegessen werden, z. B. ['Montag','Dienstag','Mittwoch','Donnerstag']")
    eat_meal_type: str | None = Field(None, description="Mahlzeit für die Esstage, z. B. 'Mittagessen'")
    cook_meal_type: str | None = Field(None, description="Optional: Slot am Kochtag, falls nicht an cook_date gegessen wird")
    servings_per_meal: float | None = Field(None, description="Portionen pro Esstag (Standard: Haushaltsgröße)")


class MealMacroBudget(BaseModel):
    min_kcal: float | None = None
    max_kcal: float | None = None
    min_protein_g: float | None = None
    max_protein_g: float | None = None
    min_carbs_g: float | None = None
    max_carbs_g: float | None = None
    min_fat_g: float | None = None
    max_fat_g: float | None = None


class Member(BaseModel):
    name: str
    portion_factor: float | None = Field(None, description="1 = normale Portion, 0.5 = Kind, 1.3 = großer Hunger")
    remove: bool = False


class Restriction(BaseModel):
    kind: Literal["allergy", "intolerance", "diet", "exclude"] = Field(
        description="allergy/intolerance: z. B. Laktose, Gluten, Nüsse; diet: vegetarisch, vegan, pescetarisch; exclude: Zutat/Kategorie wie Pilze")
    value: str
    member: str | None = Field(None, description="Name des Mitglieds; leer = ganzer Haushalt")
    remove: bool = False


class Target(BaseModel):
    nutrient: str = Field(description="kcal, protein, kohlenhydrate, fett")
    daily_min: float | None = None
    daily_max: float | None = None
    member: str | None = None


class StorePref(BaseModel):
    name: str = Field(description="Kette, z. B. Lidl, Rewe, Aldi Süd")
    stance: Literal["preferred", "neutral", "avoid"] = "preferred"
    visit_cost_eur: float | None = Field(None, description="Aufwand eines Besuchs in Euro (Standard 1,50)")
    remove: bool = False


class Preference(BaseModel):
    value: str = Field(description="Zutat, Kategorie oder Stichwort, z. B. 'Pilze', 'scharf', 'Fisch'")
    like: bool = True
    kind: Literal["ingredient", "tag"] = "ingredient"
    remove: bool = False


def _dump(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(exclude_none=True)
    if isinstance(value, list):
        return [_dump(v) for v in value]
    if isinstance(value, dict):
        return {k: _dump(v) for k, v in value.items()}
    return value


INSTRUCTIONS = f"""Kitchen Agent: plant Mahlzeiten, Einkäufe und Vorrat eines Haushalts. API {API_VERSION}.
{GUIDE}"""


def build_server(
    default_kitchen: Kitchen | None = None,
    *,
    tenant_manager: TenantManager | None = None,
    oauth_provider: KitchenOAuthProvider | None = None,
    auth_settings: AuthSettings | None = None,
) -> MCPServer:
    mcp = MCPServer(
        name="kitchen-agent",
        title="Kitchen Agent",
        version=API_VERSION,
        instructions=INSTRUCTIONS,
        auth_server_provider=oauth_provider,
        auth=auth_settings,
    )
    read = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
    write = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)

    def current() -> Kitchen:
        k = _active_kitchen.get()
        if k is not None:
            return k
        if tenant_manager is not None:
            tok = get_access_token()
            if tok and tok.subject:
                return tenant_manager.get(tok.subject)
        if default_kitchen is not None:
            return default_kitchen
        raise KitchenError("unauthorized", "Kein Haushalt ausgewählt.")

    def guarded(fn: Callable[..., dict[str, Any]]) -> Callable[..., Any]:
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
            def _invoke() -> dict[str, Any]:
                k = current()
                result = fn(*args, **kwargs)
                today = k.today()
                result["today"] = f"{today.isoformat()} ({k.day_label(today).split('(')[-1].rstrip(')')})"
                return result

            try:
                return await anyio.to_thread.run_sync(_invoke)
            except KitchenError as err:
                payload = {"error": {"code": err.code, "message": err.message, "details": err.details},
                           "ask_user": err.ask_user, "next_actions": err.next_actions}
                raise ToolError(json.dumps(payload, ensure_ascii=False, default=str)) from err
            except ToolError:
                raise
            except Exception as err:
                log.exception("tool %s failed", getattr(fn, "__name__", repr(fn)))
                raise ToolError(json.dumps({"error": {"code": "internal_error", "message": f"{type(err).__name__}: {err}"}},
                                           ensure_ascii=False)) from err
        return wrapper

    @mcp.tool(annotations=read)
    @guarded
    def get_kitchen_status() -> dict[str, Any]:
        """Überblick: was heute und demnächst ansteht. Rufe dies zu Beginn JEDES Gesprächs über Essen, Einkauf oder Vorrat auf.
        Liefert nächste Mahlzeiten, offene Einkäufe, bald Ablaufendes, Reste, Rückfragen (ask_user) und einen Kurzleitfaden.
        Folge danach next_actions. Nicht für Details zum Vorrat (get_pantry) oder zur Einkaufsliste (get_shopping_list)."""
        return current().get_kitchen_status()

    @mcp.tool(annotations=write)
    @guarded
    def plan_meals(
        days: Annotated[int | None, Field(description="Anzahl Tage, Standard 7")] = None,
        start: Annotated[str | None, Field(description="Erster Tag, z. B. 'morgen', 'Montag'; Standard heute (nachmittags: morgen)")] = None,
        meal_types: Annotated[list[str] | None, Field(description="z. B. ['Abendessen'] oder ['Mittagessen','Abendessen']")] = None,
        meals: Annotated[list[Meal] | None, Field(description="Feste Wünsche oder deine Rezeptvorschläge; Rest wählt der Server")] = None,
        budget_eur: Annotated[float | None, Field(description="Höchstbetrag für den Einkauf dieses Plans")] = None,
        max_stores: Annotated[int | None, Field(description="Höchstens so viele Läden pro Einkauf")] = None,
        stores: Annotated[list[str] | None, Field(description="Nur in diesen Läden einkaufen")] = None,
        shopping_days: Annotated[list[str] | None, Field(description="Einkaufstage; ohne Angabe plant der Server sie")] = None,
        servings: Annotated[float | None, Field(description="Portionen pro Mahlzeit, falls abweichend vom Haushalt")] = None,
        batch_cooking: Annotated[list[BatchPrep] | None, Field(description="Meal-Prep / Vorkochen: z. B. Sonntag 4 Portionen für Mo–Do Mittagessen")] = None,
        meal_macro_budgets: Annotated[dict[str, MealMacroBudget] | None, Field(description="Makro-Budgets pro Mahlzeitentyp, z. B. {'Mittagessen': {'min_protein_g': 40, 'max_kcal': 700}}")] = None,
    ) -> dict[str, Any]:
        """Erstellt einen Wochen-/Mahlzeitenplan als ENTWURF inkl. Einkaufsliste mit Angeboten, Packungsgrößen und Kosten.
        Nutze dies bei 'Plan mir die Woche', 'Was essen wir die nächsten Tage', oder Meal-Prep ('Sonntag für Mo–Do vorkochen').
        Der Server nutzt Vorrat und Reste zuerst, beachtet Allergien, Budget und Makro-Budgets pro Mahlzeit und rechnet alle Mengen
        und Preise. Fehlen gespeicherte Rezepte, schlage selbst Gerichte vor und übergib sie in meals mit Zutaten. Zeige den
        Vorschlag (Gerichte je Tag, Einkauf je Laden, Summe) und rufe confirm_plan ERST nach Zustimmung auf. Für Änderungen: revise_plan."""
        return current().plan_meals({"days": days, "start": start, "meal_types": meal_types, "meals": _dump(meals),
                                     "budget_eur": budget_eur, "max_stores": max_stores, "stores": stores,
                                     "shopping_days": shopping_days, "servings": servings,
                                     "batch_cooking": _dump(batch_cooking), "meal_macro_budgets": _dump(meal_macro_budgets)})

    @mcp.tool(annotations=write)
    @guarded
    def revise_plan(
        proposal_id: Annotated[str | None, Field(description="proposal_id aus plan_meals/revise_plan; leer = neuester Plan")] = None,
        replace_meals: Annotated[list[Meal] | None, Field(description="Termine ersetzen (date nötig); recipe 'auto' = anderes Gericht wählen, 'Reste', 'nichts'")] = None,
        meals: Annotated[list[Meal] | None, Field(description="Zusätzliche Wünsche in freie Termine")] = None,
        days: int | None = None,
        start: str | None = None,
        meal_types: list[str] | None = None,
        budget_eur: float | None = None,
        max_stores: Annotated[int | None, Field(description="z. B. 1 für 'nur ein Laden'")] = None,
        stores: Annotated[list[str] | None, Field(description="Nur diese Läden; leere Liste = alle erlaubten")] = None,
        shopping_days: list[str] | None = None,
        servings: float | None = None,
        batch_cooking: Annotated[list[BatchPrep] | None, Field(description="Meal-Prep / Vorkochen ergänzen")] = None,
        meal_macro_budgets: Annotated[dict[str, MealMacroBudget] | None, Field(description="Makro-Budgets pro Mahlzeitentyp anpassen")] = None,
    ) -> dict[str, Any]:
        """Ändert einen Planvorschlag oder einen bereits bestätigten Plan: 'Dienstag lieber vegetarisch', 'nur ein Laden',
        'Reste am Donnerstag', 'billiger'. Rechnet Bedarf, Einkauf und Kosten neu und liefert eine neue proposal_id.
        Andere Tage bleiben unverändert. Danach Ergebnis zeigen und nach Zustimmung confirm_plan aufrufen
        (auch bei bereits bestätigten Plänen, damit Einkaufsliste und Reservierungen angepasst werden)."""
        return current().revise_plan({"proposal_id": proposal_id, "replace_meals": _dump(replace_meals), "meals": _dump(meals),
                                      "days": days, "start": start, "meal_types": meal_types, "budget_eur": budget_eur,
                                      "max_stores": max_stores, "stores": stores, "shopping_days": shopping_days, "servings": servings,
                                      "batch_cooking": _dump(batch_cooking), "meal_macro_budgets": _dump(meal_macro_budgets)})

    @mcp.tool(annotations=write)
    @guarded
    def confirm_plan(proposal_id: Annotated[str, Field(description="proposal_id des Vorschlags, dem der Nutzer zugestimmt hat")]) -> dict[str, Any]:
        """Bestätigt einen Planvorschlag, nachdem der Nutzer zugestimmt hat ('passt', 'ja, so machen'). Legt Mahlzeiten,
        Einkaufsliste und Reservierungen im Vorrat an. Prüft Allergien und Regeln und lehnt Verstöße ab.
        Nicht ohne Zustimmung des Nutzers aufrufen. Danach: get_shopping_list bei Bedarf."""
        return current().confirm_plan(proposal_id)

    @mcp.tool(annotations=read)
    @guarded
    def get_shopping_list(
        store: Annotated[str | None, Field(description="Nur dieser Laden, z. B. 'Lidl'")] = None,
        date: Annotated[str | None, Field(description="Nur dieser Einkaufstag")] = None,
    ) -> dict[str, Any]:
        """Zeigt die Einkaufsliste je Laden, nach Abschnitten sortiert, mit Packungen, Preisen und Angeboten.
        Nutze dies bei 'Was muss ich kaufen?', 'Was hole ich bei Lidl?'. Zum Ändern: update_shopping_list."""
        return current().get_shopping_list(store, date)

    @mcp.tool(annotations=write)
    @guarded
    def update_shopping_list(
        add: Annotated[list[str | Item] | None, Field(description="z. B. ['Milch', '2 Packungen Haferflocken']")] = None,
        remove: Annotated[list[str] | None, Field(description="Namen, die von der Liste sollen")] = None,
        store: Annotated[str | None, Field(description="Laden, auf dessen Liste es soll")] = None,
        date: str | None = None,
    ) -> dict[str, Any]:
        """Setzt Dinge auf die Einkaufsliste oder streicht sie: 'Setz Milch auf die Liste', 'Klopapier mit drauf',
        'Brot brauche ich nicht'. Der Server sucht Angebote und Packungsgrößen und ergänzt bald nötige Haushaltsartikel
        selbst. Streichen eines solchen Artikels heißt 'noch genug da'. Nicht für geplante Gerichte (plan_meals)."""
        return current().update_shopping_list(_dump(add), remove, store, date)

    @mcp.tool(annotations=write)
    @guarded
    def record_purchase(
        rest_of_list_bought: Annotated[bool | None, Field(description="true = alles Übrige von der Liste gekauft (Standard, wenn bought leer)")] = None,
        missing: Annotated[list[str] | None, Field(description="Was es nicht gab / nicht gekauft wurde")] = None,
        bought: Annotated[list[str | BoughtItem] | None, Field(description="Abweichungen oder Extras mit Menge/Preis, z. B. Kassenbon-Positionen")] = None,
        store: str | None = None,
        date: Annotated[str | None, Field(description="Einkaufstag, Standard heute")] = None,
        total_eur: Annotated[float | None, Field(description="Summe laut Kassenbon")] = None,
    ) -> dict[str, Any]:
        """Bucht einen Einkauf: 'War einkaufen, alles außer Feta', 'Hähnchen 1,2 kg für 11,90 €', oder Positionen eines
        Kassenbon-Fotos, auch Drogerie- und Haushaltsartikel. Gleicht mit der Einkaufsliste ab, legt alles in den Vorrat
        (mit geschätztem MHD), speichert Preise.
        Fehlt etwas für geplante Gerichte, kommt eine Rückfrage (Ersatz, tauschen, ohne). Nicht für Dinge, die schon
        zu Hause waren (update_pantry)."""
        return current().record_purchase({"rest_of_list_bought": rest_of_list_bought, "missing": missing, "bought": _dump(bought),
                                          "store": store, "date": date, "total_eur": total_eur})

    @mcp.tool(annotations=write)
    @guarded
    def record_cooking(
        recipe: Annotated[str | None, Field(description="Was gekocht wurde; leer = die heute geplante Mahlzeit")] = None,
        date: str | None = None,
        meal_type: str | None = None,
        servings_cooked: Annotated[float | None, Field(description="Gekochte Portionen, falls anders als geplant")] = None,
        servings_eaten: float | None = None,
        leftover_servings: Annotated[float | None, Field(description="Übrige Portionen → werden als Reste gespeichert")] = None,
        rating: Annotated[int | None, Field(ge=1, le=5, description="Nur wenn der Nutzer eine Bewertung äußert")] = None,
        comment: str | None = None,
        ingredients: Annotated[list[str | Item] | None, Field(description="Nur bei ungeplanten, unbekannten Gerichten: verbrauchte Zutaten")] = None,
    ) -> dict[str, Any]:
        """Bucht eine gekochte oder gegessene Mahlzeit: 'Curry gekocht, zwei Portionen übrig', 'Hab gestern das geplante
        Essen gekocht', 'Reste gegessen'. Direkt aufrufen, ohne Rückfrage: ohne recipe nimmt der Server die geplante
        Mahlzeit des Tages (date wörtlich, z. B. 'gestern'). Zieht Zutaten vom Vorrat ab (reservierte zuerst) und legt
        übrige Portionen als Reste an, die der Planer später einplant. Nicht für ausgelassene Mahlzeiten (skip_meal)."""
        return current().record_cooking({"recipe": recipe, "date": date, "meal_type": meal_type, "servings_cooked": servings_cooked,
                                         "servings_eaten": servings_eaten, "leftover_servings": leftover_servings, "rating": rating,
                                         "comment": comment, "ingredients": _dump(ingredients)})

    @mcp.tool(annotations=write)
    @guarded
    def skip_meal(
        date: Annotated[str | None, Field(description="Tag der geplanten Mahlzeit, Standard heute")] = None,
        meal_type: str | None = None,
        recipe: Annotated[str | None, Field(description="Name des geplanten Gerichts, falls der Tag unklar ist")] = None,
        move_to: Annotated[str | None, Field(description="Statt auslassen auf diesen Tag verschieben (tauscht bei Bedarf)")] = None,
        move_to_meal_type: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Lässt eine geplante Mahlzeit aus oder verschiebt sie: 'Samstag essen wir auswärts', 'Curry lieber morgen'.
        Gibt reservierte Zutaten frei, nimmt nicht mehr Benötigtes von der Einkaufsliste und schlägt Verwertung vor."""
        return current().skip_meal({"date": date, "meal_type": meal_type, "recipe": recipe, "move_to": move_to,
                                    "move_to_meal_type": move_to_meal_type, "reason": reason})

    @mcp.tool(annotations=read)
    @guarded
    def get_pantry(
        query: Annotated[str | None, Field(description="Suchtext, z. B. 'Käse'")] = None,
        location: Annotated[str | None, Field(description="Kühlschrank, Tiefkühler oder Vorrat")] = None,
        expiring_within_days: Annotated[int | None, Field(description="Nur was in so vielen Tagen abläuft")] = None,
    ) -> dict[str, Any]:
        """Zeigt den Vorrat, bald Ablaufendes zuerst, mit Lagerort, Reservierungen für geplante Gerichte und Resten,
        dazu Haushaltsartikel mit geschätzter Reichweite. Nutze dies bei 'Was haben wir noch?', 'Was läuft bald ab?',
        'Haben wir Eier?', 'Wie lange reicht das Klopapier?'."""
        return current().get_pantry(query, location, expiring_within_days)

    @mcp.tool(annotations=write)
    @guarded
    def update_pantry(
        items: Annotated[list[PantryItem], Field(description="Änderungen am Vorrat")],
        stocktake_location: Annotated[str | None, Field(description="Inventur: alles an diesem Ort, das nicht in items steht, ist aufgebraucht")] = None,
    ) -> dict[str, Any]:
        """Ändert den Vorrat ohne Einkauf oder Kochen: 'Wir haben noch 6 Eier' (set), 'Hab 200 g Käse gegessen' (use),
        'Milch ist schlecht' (discard), 'Hähnchen eingefroren' (move nach Tiefkühler), 'Salz ist fast leer' oder
        'Spülmittel ist alle' (level; kommt dann von selbst auf die Liste), 'Eine Packung Klopapier hält bei uns 3 Wochen'
        (lasts_days). Einkäufe mit record_purchase, Gekochtes mit record_cooking buchen."""
        return current().update_pantry(_dump(items), stocktake_location)

    @mcp.tool(annotations=read)
    @guarded
    def find_recipes(
        query: Annotated[str | None, Field(description="Name, Stichwort oder Zutat")] = None,
        ingredients: Annotated[list[str] | None, Field(description="Soll diese Zutaten verwenden, z. B. ['Zucchini']")] = None,
        use_expiring: Annotated[bool, Field(description="Nur Rezepte, die bald Ablaufendes verwerten")] = False,
        max_minutes: int | None = None,
    ) -> dict[str, Any]:
        """Sucht gespeicherte Rezepte, passend zu Vorrat, bald Ablaufendem, Angeboten und Haushaltsregeln:
        'Was mache ich mit Zucchini?', 'Was Schnelles für heute?'. Findet sich nichts, liefert es Hinweise (Ablaufendes,
        Regeln), damit du selbst Gerichte vorschlagen kannst. Gefällt dem Nutzer ein Vorschlag: save_recipe oder plan_meals."""
        return current().find_recipes(query, ingredients, use_expiring, max_minutes)

    @mcp.tool(annotations=write)
    @guarded
    def save_recipe(recipe: Recipe) -> dict[str, Any]:
        """Speichert ein Rezept dauerhaft: 'Speicher dir das Rezept', oder ein Gericht, das dem Nutzer gefallen hat.
        Zutaten mit Mengen für `servings` Portionen angeben; der Server ordnet Zutaten zu, rechnet in Grundeinheiten
        um und fragt bei Mehrdeutigem nach (z. B. Sahne → Schlagsahne oder Kochsahne). Gleicher Name ersetzt das Rezept."""
        return current().save_recipe(_dump(recipe))

    @mcp.tool(annotations=write)
    @guarded
    def manage_household(
        members: Annotated[list[Member] | None, Field(description="Personen im Haushalt")] = None,
        restrictions: Annotated[list[Restriction] | None, Field(description="Allergien, Ernährungsform, Ausschlüsse – harte Regeln")] = None,
        nutrition_targets: Annotated[list[Target] | None, Field(description="Tagesziele, z. B. protein min 140")] = None,
        stores: Annotated[list[StorePref] | None, Field(description="Läden, in denen eingekauft wird oder nicht")] = None,
        preferences: Annotated[list[Preference] | None, Field(description="Weiche Vorlieben/Abneigungen")] = None,
        weekly_budget_eur: float | None = None,
        max_stores_per_trip: int | None = None,
        default_meal_types: Annotated[list[str] | None, Field(description="Welche Mahlzeiten normalerweise geplant werden")] = None,
        stores_answered: Annotated[bool | None, Field(description="true, wenn der Nutzer keine Läden festlegen will")] = None,
    ) -> dict[str, Any]:
        """Haushaltsprofil ändern oder lesen: 'Ich vertrage keine Laktose', 'Wir sind zu zweit', 'kein Aldi mehr',
        'Ich will 150 g Protein am Tag', 'Ich mag keine Pilze', 'Budget 70 € pro Woche'. Bei neuen Angaben direkt mit
        den Änderungen aufrufen (nicht vorher leer lesen). Ohne Argumente: Profil anzeigen."""
        return current().manage_household({k: v for k, v in {
            "members": _dump(members), "restrictions": _dump(restrictions), "nutrition_targets": _dump(nutrition_targets),
            "stores": _dump(stores), "preferences": _dump(preferences), "weekly_budget_eur": weekly_budget_eur,
            "max_stores_per_trip": max_stores_per_trip, "default_meal_types": default_meal_types,
            "stores_answered": stores_answered}.items() if v is not None})

    @mcp.tool(annotations=read)
    @guarded
    def find_offers(
        query: Annotated[str | None, Field(description="Produkt/Kategorie, z. B. 'Hähnchen', 'Skyr', 'Fisch'")] = None,
        stores: list[str] | None = None,
        min_protein_g_per_100g: float | None = None,
        max_price_eur: float | None = None,
        for_shopping_list: Annotated[bool, Field(description="Nur Angebote zu Posten auf der Einkaufsliste")] = False,
        sort_by: Literal["protein_per_euro", "discount", "price", "protein", "expiry"] = "protein_per_euro",
        limit: Annotated[int, Field(ge=1, le=50)] = 12,
        respect_restrictions: Annotated[bool | None, Field(description="Allergien/Diät ausfiltern (Standard: true ohne query, sonst Warnung)")] = None,
    ) -> dict[str, Any]:
        """Durchsucht aktuelle Supermarkt-Angebote (Muskelmarkt, täglich aktualisiert): 'Was ist diese Woche günstig?',
        'Proteinreiche Angebote bei Lidl'. Berücksichtigt standardmäßig Allergien, Diät und gemiedene Läden und liefert
        Rabatt-% sowie Protein pro Euro. Beim Planen fließen Angebote automatisch ein."""
        return current().find_offers(query, stores, min_protein_g_per_100g, max_price_eur, for_shopping_list, sort_by, limit, respect_restrictions)

    @mcp.tool(annotations=read)
    @guarded
    def get_insights(
        topic: Literal["overview", "spending", "prices", "cooking", "nutrition", "waste"] = "overview",
        days: Annotated[int, Field(ge=1, le=366)] = 30,
        ingredient: Annotated[str | None, Field(description="Für Preisverlauf einer Zutat")] = None,
    ) -> dict[str, Any]:
        """Auswertungen: 'Was habe ich diesen Monat ausgegeben?', 'Was koche ich am häufigsten?', 'Wie viel werfe ich weg?',
        'Wo ist Skyr am günstigsten?'."""
        return current().get_insights(topic, days, ingredient)

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False))
    @guarded
    def undo_last_action() -> dict[str, Any]:
        """Macht die letzte gespeicherte Änderung rückgängig: 'Mach das rückgängig', 'Das war falsch'. Wirkt auf das
        jeweils letzte Kommando, mehrfach aufrufbar; das Ergebnis nennt, was zurückgenommen wurde. Wurde die gemeinte
        Änderung gar nicht gespeichert, nicht aufrufen, sondern das kurz sagen."""
        return current().undo_last_action()

    @mcp.tool(annotations=read)
    @guarded
    def get_proactive_digest(
        expiry_days: Annotated[int, Field(ge=0, le=14, description="Warnfenster für bald ablaufende Lebensmittel in Tagen")] = 2,
        include_offers: Annotated[bool, Field(description="Passende Wochenangebote einbeziehen")] = True,
        offer_limit: Annotated[int, Field(ge=1, le=20, description="Maximale Anzahl Angebots-Highlights")] = 5,
    ) -> dict[str, Any]:
        """Erzeugt einen kompakten proaktiven Tages-/Wochen-Digest: bald ablaufende Lebensmittel, heutige Mahlzeiten,
        Auftau-Erinnerungen für morgen, fällige Haushaltsartikel und passende Wochenangebote – inkl. fertiger Nachricht
        für Telegram oder Home Assistant."""
        return current().get_proactive_digest(expiry_days=expiry_days, include_offers=include_offers, offer_limit=offer_limit)

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True))
    @guarded
    def import_recipe(
        url: Annotated[str | None, Field(description="URL eines Rezepts (z. B. Chefkoch, Foodblog mit schema.org JSON-LD)")] = None,
        html_or_jsonld: Annotated[str | None, Field(description="Optional: direkt eingefügtes HTML oder JSON-LD statt URL-Abruf")] = None,
        save: Annotated[bool, Field(description="true = direkt im Rezeptbuch speichern (Standard); false = nur als standardisiertes JSON auslesen")] = True,
        name_override: Annotated[str | None, Field(description="Optional abweichender Rezeptname")] = None,
        servings_override: Annotated[float | None, Field(description="Optional abweichende Portionszahl")] = None,
    ) -> dict[str, Any]:
        """Importiert ein Rezept von einer URL (schema.org JSON-LD) als standardisiertes JSON mit Zutaten, Portionen,
        Zeiten und Nährwerten und speichert es auf Wunsch direkt im Haushalt."""
        return current().import_recipe(url=url, html_or_jsonld=html_or_jsonld, save=save,
                                       name_override=name_override, servings_override=servings_override)

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True))
    @guarded
    def lookup_product(
        barcode: Annotated[str | None, Field(description="EAN/UPC-Barcode (8–14 Ziffern), z. B. '4008400404127'")] = None,
        query: Annotated[str | None, Field(description="Produktname für Suche bei OpenFoodFacts, falls kein Barcode bekannt")] = None,
        limit: Annotated[int, Field(ge=1, le=15, description="Maximale Treffer bei Textsuche")] = 5,
        save_to_catalog: Annotated[bool, Field(description="true = exakte Nährwerte, Packungsgröße und Allergene im Katalog speichern")] = False,
        ingredient_name: Annotated[str | None, Field(description="Optionaler Katalogname beim Speichern")] = None,
    ) -> dict[str, Any]:
        """Schlägt ein konkretes Produkt über Barcode oder Namen bei OpenFoodFacts nach und liefert echte Nährwerte
        pro 100 g, Packungsgröße und Allergene – auf Wunsch direkt zum Speichern im Katalog."""
        return current().lookup_product(barcode=barcode, query=query, limit=limit,
                                        save_to_catalog=save_to_catalog, ingredient_name=ingredient_name)

    # --- MCP Resources -----------------------------------------------------------------------
    def _resource_json(fn: Callable[[], dict[str, Any]]) -> Callable[[], Any]:
        @functools.wraps(fn)
        async def wrapper() -> str:
            def _invoke() -> str:
                k = current()
                result = fn()
                today = k.today()
                result["today"] = f"{today.isoformat()} ({k.day_label(today).split('(')[-1].rstrip(')')})"
                return json.dumps(result, ensure_ascii=False, default=str)
            return await anyio.to_thread.run_sync(_invoke)
        return wrapper

    @mcp.resource("kitchen://status", name="kitchen_status", title="Kitchen Status",
                  description="Live household status: upcoming meals, open shopping trips, expiring items, leftovers, and restock nudges.",
                  mime_type="application/json")
    @_resource_json
    def resource_status() -> dict[str, Any]:
        return current().get_kitchen_status()

    @mcp.resource("kitchen://shopping-list", name="shopping_list", title="Shopping List",
                  description="Live open shopping lists grouped by store and supermarket section.",
                  mime_type="application/json")
    @_resource_json
    def resource_shopping_list() -> dict[str, Any]:
        return current().get_shopping_list()

    @mcp.resource("kitchen://pantry/expiring", name="pantry_expiring", title="Expiring Pantry Items",
                  description="Live pantry items expiring within the next 3 days.",
                  mime_type="application/json")
    @_resource_json
    def resource_pantry_expiring() -> dict[str, Any]:
        return current().get_pantry(expiring_within_days=3)

    @mcp.resource("kitchen://plan/current", name="current_plan", title="Current Meal Plan",
                  description="Active confirmed (or latest draft) meal plan with scheduled slots and batch-cooking links.",
                  mime_type="application/json")
    @_resource_json
    def resource_current_plan() -> dict[str, Any]:
        return current().get_current_plan()

    @mcp.resource("kitchen://digest", name="proactive_digest", title="Proactive Digest",
                  description="Proactive daily digest: expiry alerts, tonight's meals, thaw reminders, restock nudges, and offer highlights.",
                  mime_type="application/json")
    @_resource_json
    def resource_digest() -> dict[str, Any]:
        return current().get_proactive_digest()

    @mcp.prompt(name="woche_planen", title="Woche planen")
    def woche_planen() -> str:
        return "Plane mir die nächste Woche (Abendessen). Nutze zuerst, was weg muss, und achte auf Angebote."

    @mcp.prompt(name="einkauf_erfassen", title="Einkauf erfassen")
    def einkauf_erfassen() -> str:
        return "Ich war einkaufen. Frag mich kurz, ob alles von der Liste da war, und buche es."

    @mcp.prompt(name="was_koche_ich_heute", title="Was koche ich heute?")
    def was_koche_ich_heute() -> str:
        return "Was koche ich heute? Schau in den Plan und den Vorrat."

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request):  # type: ignore[no-untyped-def]
        from starlette.responses import JSONResponse
        return JSONResponse({"ok": True, "api_version": API_VERSION})

    async def _digest_http(request):  # type: ignore[no-untyped-def]
        from starlette.responses import JSONResponse
        k: Kitchen | None = _active_kitchen.get()
        if k is None and tenant_manager is not None:
            auth = request.headers.get("authorization", "")
            if auth.startswith("Bearer "):
                bearer = auth[7:].strip()
                house = tenant_manager.resolve_token(bearer)
                if house is not None:
                    k = await anyio.to_thread.run_sync(tenant_manager.get, house)
                elif oauth_provider is not None:
                    tok = await oauth_provider.load_access_token(bearer)
                    if tok and tok.subject:
                        k = await anyio.to_thread.run_sync(tenant_manager.get, tok.subject)
        if k is None:
            k = default_kitchen
        if k is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            expiry_days = int(request.query_params.get("expiry_days", "2"))
        except ValueError:
            expiry_days = 2
        include_offers = request.query_params.get("include_offers", "1").lower() not in ("0", "false", "no")
        try:
            offer_limit = int(request.query_params.get("offer_limit", "5"))
        except ValueError:
            offer_limit = 5
        kitchen_ref = k
        result = await anyio.to_thread.run_sync(
            lambda: kitchen_ref.get_proactive_digest(
                expiry_days=expiry_days,
                include_offers=include_offers,
                offer_limit=offer_limit,
            )
        )
        return JSONResponse(result)

    @mcp.custom_route("/digest", methods=["GET"])
    async def digest_route(request):  # type: ignore[no-untyped-def]
        return await _digest_http(request)

    @mcp.custom_route("/api/digest", methods=["GET"])
    async def api_digest_route(request):  # type: ignore[no-untyped-def]
        return await _digest_http(request)

    if oauth_provider is not None:
        _sec_headers = {
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'",
            "X-Frame-Options": "DENY",
            "Cache-Control": "no-store",
        }

        @mcp.custom_route("/login", methods=["GET", "POST"])
        async def login_route(request):  # type: ignore[no-untyped-def]
            from starlette.responses import HTMLResponse, RedirectResponse
            if request.method == "GET":
                req_id = request.query_params.get("req", "")
                pending = oauth_provider.get_pending(req_id)
                if pending is None:
                    return HTMLResponse("Authorization request expired. Please reconnect from your AI app.", status_code=400, headers=_sec_headers)
                body = render_login_page(req_id=req_id, csrf=pending["csrf"], public_signup=oauth_provider.public_signup)
                return HTMLResponse(body, headers=_sec_headers)

            ip = (
                request.headers.get("cf-connecting-ip")
                or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
                or (request.client.host if request.client else "unknown")
            )
            if not oauth_provider.check_rate_limit(ip):
                return HTMLResponse("Too many attempts. Please wait a few minutes.", status_code=429, headers=_sec_headers)
            form = await request.form()
            req_id = str(form.get("req") or "")
            csrf = str(form.get("csrf") or "")
            act = str(form.get("action") or "login")
            username = str(form.get("username") or "")
            password = str(form.get("password") or "")
            invite_code = str(form.get("invite_code") or "")
            pending = oauth_provider.get_pending(req_id)
            if pending is None:
                return HTMLResponse("Authorization request expired. Please reconnect from your AI app.", status_code=400, headers=_sec_headers)

            if act == "register":
                subject, err = await anyio.to_thread.run_sync(
                    lambda: oauth_provider.register_user(username, password, invite_code=invite_code)
                )
                if err or subject is None:
                    body = render_login_page(req_id=req_id, csrf=pending["csrf"], public_signup=oauth_provider.public_signup,
                                             error=err or "Registration failed.", mode="register", username=username)
                    return HTMLResponse(body, status_code=400, headers=_sec_headers)
            else:
                subject = await anyio.to_thread.run_sync(oauth_provider.authenticate_user, username, password)
                if subject is None:
                    body = render_login_page(req_id=req_id, csrf=pending["csrf"], public_signup=oauth_provider.public_signup,
                                             error="Invalid household name or password.", mode="login", username=username)
                    return HTMLResponse(body, status_code=401, headers=_sec_headers)

            redirect_url = await anyio.to_thread.run_sync(oauth_provider.complete_authorization, req_id, csrf, subject)
            return RedirectResponse(redirect_url, status_code=302, headers=_sec_headers)

    return mcp


def build_http_app(
    *,
    host: str = "127.0.0.1",
    db_path: Path = DEFAULT_DB,
    tenants_dir: Path | None = None,
    token_to_house: dict[str, str] | None = None,
    issuer_url: str | None = None,
    invite_codes: list[str] | None = None,
    public_signup: bool = False,
    max_households: int = 500,
    offers_file: Path | None = None,
    auto_refresh: bool = True,
) -> tuple[Any, TenantManager | None, Kitchen | None]:
    """Build the Streamable HTTP ASGI app (OAuth 2.1 multi-tenant, static-token multi-tenant, or single-tenant)."""
    if issuer_url:
        tdir = tenants_dir or (db_path.parent / "households")
        issuer = issuer_url.rstrip("/")
        oauth_provider = KitchenOAuthProvider(
            tdir / "auth.sqlite3",
            issuer_url=issuer,
            invite_codes=invite_codes,
            public_signup=public_signup,
            max_households=max_households,
        )
        manager = TenantManager(
            tenants_dir=tdir,
            token_to_house=token_to_house or {},
            offers_file=offers_file,
            auto_refresh=auto_refresh,
            oauth_provider=oauth_provider,
        )
        auth_settings = AuthSettings(
            issuer_url=issuer,  # type: ignore[arg-type]
            resource_server_url=f"{issuer}/mcp",  # type: ignore[arg-type]
            validate_token_resource=True,
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=["kitchen"], default_scopes=["kitchen"]
            ),
            revocation_options=RevocationOptions(enabled=True),
        )
        server = build_server(None, tenant_manager=manager, oauth_provider=oauth_provider, auth_settings=auth_settings)
        app = _oauth_session_guard(server.streamable_http_app(host=host), oauth_provider, manager.sessions)
        return app, manager, None
    if token_to_house:
        single_default = set(token_to_house.values()) == {"default"} and tenants_dir is None
        tdir = tenants_dir or (db_path.parent / "households")
        manager = TenantManager(
            tenants_dir=tdir,
            token_to_house=token_to_house,
            default_db=db_path if "default" in token_to_house.values() else None,
            offers_db=db_path if single_default else None,
            offers_file=offers_file,
            auto_refresh=auto_refresh,
        )
        server = build_server(None)
        app = _tenant_gate(server.streamable_http_app(host=host), manager)
        return app, manager, None
    kitchen = Kitchen(db_path, offers_file=offers_file, auto_refresh=auto_refresh)
    server = build_server(kitchen)
    return server.streamable_http_app(host=host), None, kitchen


def _oauth_session_guard(app: Any, oauth_provider: KitchenOAuthProvider, sessions: SessionRegistry) -> Any:
    """Bind MCP session IDs to the OAuth subject that created them, blocking cross-user session reuse."""

    async def guarded_app(scope, receive, send):  # type: ignore[no-untyped-def]
        if scope["type"] != "http" or scope.get("path") != "/mcp":
            await app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in (scope.get("headers") or [])}
        auth = headers.get(b"authorization", b"").decode("latin1")
        subject: str | None = None
        if auth.startswith("Bearer "):
            tok = await oauth_provider.load_access_token(auth[7:].strip())
            if tok and tok.subject:
                subject = tok.subject
        req_sid = headers.get(b"mcp-session-id", b"").decode("latin1").strip()
        if req_sid and subject:
            owner = sessions.get(req_sid)
            if owner is not None and owner != subject:
                await send({"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": b'{"error":"forbidden"}'})
                return
            if scope.get("method") == "DELETE":
                sessions.delete(req_sid)

        async def tracked_send(message):  # type: ignore[no-untyped-def]
            if subject and message["type"] == "http.response.start":
                for k, v in message.get("headers") or ():
                    if k.lower() == b"mcp-session-id":
                        sid = v.decode("latin1").strip()
                        if sid:
                            sessions.bind(sid, subject)
            await send(message)

        await app(scope, receive, tracked_send)

    return guarded_app


def _tenant_gate(app: Any, manager: TenantManager) -> Any:
    """Multi-tenant secret gate for HTTP mode; /healthz stays open for uptime checks.

    Each household has its own secret token, accepted either as `Authorization: Bearer <token>`
    or as a URL path prefix `https://host/<token>/mcp` (for ChatGPT/claude.ai connectors).
    MCP session IDs are bound to the tenant that created them.
    """
    sessions = manager.sessions

    async def reject(send, status: int, code: str) -> None:  # type: ignore[no-untyped-def]
        body = json.dumps({"error": code}).encode()
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})

    async def gated(scope, receive, send):  # type: ignore[no-untyped-def]
        if scope["type"] != "http" or scope.get("path") == "/healthz":
            await app(scope, receive, send)
            return

        path = scope.get("path") or ""
        headers = {k.lower(): v for k, v in (scope.get("headers") or [])}
        house: str | None = None

        # 1. Secret URL prefix: /<token>/mcp
        segments = path.split("/", 2)
        if len(segments) >= 2 and segments[1]:
            house = manager.resolve_token(segments[1])
            if house is not None:
                inner = "/" + segments[2] if len(segments) == 3 else "/"
                scope = dict(scope, path=inner, raw_path=inner.encode())

        # 2. Authorization: Bearer <token>
        if house is None:
            auth = headers.get(b"authorization", b"").decode("latin1")
            if auth.startswith("Bearer "):
                house = manager.resolve_token(auth[7:].strip())

        if house is None:
            await reject(send, 401, "unauthorized")
            return

        # 3. Verify MCP session belongs to this tenant (and clean up on DELETE)
        req_sid = headers.get(b"mcp-session-id", b"").decode("latin1").strip()
        if req_sid:
            owner = sessions.get(req_sid)
            if owner is not None and owner != house:
                await reject(send, 403, "forbidden")
                return
            if scope.get("method") == "DELETE":
                sessions.delete(req_sid)

        async def tracked_send(message):  # type: ignore[no-untyped-def]
            if message["type"] == "http.response.start":
                for k, v in message.get("headers") or ():
                    if k.lower() == b"mcp-session-id":
                        sid = v.decode("latin1").strip()
                        if sid:
                            sessions.bind(sid, house)
            await send(message)

        kitchen = await anyio.to_thread.run_sync(manager.get, house)
        token_ctx = _active_kitchen.set(kitchen)
        try:
            await app(scope, receive, tracked_send)
        finally:
            _active_kitchen.reset(token_ctx)

    return gated


def _load_token_map(args: argparse.Namespace) -> dict[str, str]:
    raw_tenants = args.tenants or os.environ.get("KITCHEN_TENANTS", "")
    if os.environ.get("KITCHEN_TENANTS_FILE"):
        raw_tenants = Path(os.environ["KITCHEN_TENANTS_FILE"]).read_text(encoding="utf-8")
    token_map = parse_tenants(raw_tenants) if raw_tenants.strip() else {}
    single_token = os.environ.get("KITCHEN_TOKEN")
    if os.environ.get("KITCHEN_TOKEN_FILE"):
        single_token = Path(os.environ["KITCHEN_TOKEN_FILE"]).read_text(encoding="utf-8").strip()
    if single_token:
        if single_token in token_map:
            raise ValueError("KITCHEN_TOKEN duplicates a token in KITCHEN_TENANTS")
        token_map[single_token] = "default"
    return token_map


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kitchen Agent MCP server")
    parser.add_argument("--transport", choices=["stdio", "http"], default=os.environ.get("KITCHEN_TRANSPORT", "stdio"))
    parser.add_argument("--db", type=Path, default=Path(os.environ.get("KITCHEN_DB", DEFAULT_DB)))
    parser.add_argument("--tenants-dir", type=Path,
                        default=Path(os.environ["KITCHEN_TENANTS_DIR"]) if os.environ.get("KITCHEN_TENANTS_DIR") else None,
                        help="Directory for per-household SQLite files and shared offers.sqlite3")
    parser.add_argument("--tenants", default=None,
                        help="Multi-tenant map: 'house1=token1,house2=token2' or JSON '{\"house1\":\"token1\"}'")
    parser.add_argument("--issuer-url", default=os.environ.get("KITCHEN_ISSUER_URL"),
                        help="Public base URL (e.g. https://kitchen.example.com) to enable MCP OAuth 2.1 login")
    parser.add_argument("--invite-code", default=os.environ.get("KITCHEN_INVITE_CODE"),
                        help="Comma-separated invite code(s) for family & friends OAuth signup")
    parser.add_argument("--public-signup", action="store_true", default=os.environ.get("KITCHEN_PUBLIC_SIGNUP") == "1",
                        help="Allow anyone to create a household via OAuth without an invite code")
    parser.add_argument("--max-households", type=int, default=int(os.environ.get("KITCHEN_MAX_HOUSEHOLDS", "500")),
                        help="Maximum number of OAuth households on this server")
    parser.add_argument("--household", default=os.environ.get("KITCHEN_HOUSEHOLD"),
                        help="Household id for stdio mode (stored in --tenants-dir)")
    parser.add_argument("--offers", type=Path, default=Path(os.environ["KITCHEN_OFFERS_FILE"]) if os.environ.get("KITCHEN_OFFERS_FILE") else None,
                        help="Optional Muskelmarkt export to seed the offer cache")
    parser.add_argument("--no-refresh", action="store_true", default=os.environ.get("KITCHEN_NO_REFRESH") == "1",
                        help="Do not fetch offers from the web (tests)")
    parser.add_argument("--host", default=os.environ.get("KITCHEN_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("KITCHEN_PORT", "8000")))
    parser.add_argument("--inventory-db", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    logging.basicConfig(level=os.environ.get("KITCHEN_LOG", "INFO"), stream=sys.stderr,
                        format='{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}')

    if args.transport == "stdio":
        if args.household:
            tdir = args.tenants_dir or (args.db.parent / "households")
            manager = TenantManager(tenants_dir=tdir, token_to_house={}, offers_file=args.offers, auto_refresh=not args.no_refresh)
            kitchen = manager.get(args.household)
        else:
            kitchen = Kitchen(args.db, offers_file=args.offers, auto_refresh=not args.no_refresh)
        build_server(kitchen).run("stdio")
        return 0

    import uvicorn
    token_map = _load_token_map(args)
    raw_invites = args.invite_code or ""
    if os.environ.get("KITCHEN_INVITE_CODE_FILE"):
        raw_invites = Path(os.environ["KITCHEN_INVITE_CODE_FILE"]).read_text(encoding="utf-8")
    invite_codes = [c.strip() for c in re.split(r"[,\n]+", raw_invites) if c.strip()]
    app, _, _ = build_http_app(
        host=args.host,
        db_path=args.db,
        tenants_dir=args.tenants_dir,
        token_to_house=token_map or None,
        issuer_url=args.issuer_url,
        invite_codes=invite_codes,
        public_signup=args.public_signup,
        max_households=args.max_households,
        offers_file=args.offers,
        auto_refresh=not args.no_refresh,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
