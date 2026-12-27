"""MCP facade: intent tools, resources, prompts, and CLI entry point over stdio or Streamable HTTP."""

from __future__ import annotations

import argparse
import functools
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Annotated, Any, Callable, Literal

import anyio
from pydantic import Field

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .auth import KitchenOAuthProvider
from .db import KitchenError
from .http import (
    SessionRegistry,
    TenantManager,
    active_kitchen as _active_kitchen,
    build_http_app_with_factory,
    parse_tenants,
    register_http_routes,
)
from .schemas import (
    BatchPrep,
    BoughtItem,
    Equipment,
    Item,
    Meal,
    MealMacroBudget,
    Member,
    PantryItem,
    Preference,
    Recipe,
    Restriction,
    StorePref,
    Target,
    dump_model as _dump,
)
from .status import GUIDE, Kitchen

DEFAULT_DB = Path.home() / ".local" / "share" / "muskelagent" / "kitchen.sqlite3"
API_VERSION = "2.0"
log = logging.getLogger("kitchen")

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
        equipment: Annotated[list[str] | None, Field(description="Nur Rezepte für dieses Gerät/Kochgeschirr, z. B. ['Airfryer']")] = None,
    ) -> dict[str, Any]:
        """Sucht gespeicherte Rezepte, passend zu Vorrat, bald Ablaufendem, Angeboten, Küchenausstattung und Haushaltsregeln:
        'Was mache ich mit Zucchini?', 'Was Schnelles für den Airfryer?'. Findet sich nichts, liefert es Hinweise (Ablaufendes,
        Regeln, Ausstattung), damit du selbst Gerichte vorschlagen kannst. Gefällt dem Nutzer ein Vorschlag: save_recipe oder plan_meals."""
        return current().find_recipes(query, ingredients, use_expiring, max_minutes, equipment=equipment)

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
        equipment: Annotated[list[Equipment] | None, Field(description="Küchenausstattung: Pfannen, Töpfe, Airfryer, Reiskocher oder have=false für fehlende Geräte (z. B. kein Backofen)")] = None,
        weekly_budget_eur: float | None = None,
        max_stores_per_trip: int | None = None,
        default_meal_types: Annotated[list[str] | None, Field(description="Welche Mahlzeiten normalerweise geplant werden")] = None,
        stores_answered: Annotated[bool | None, Field(description="true, wenn der Nutzer keine Läden festlegen will")] = None,
    ) -> dict[str, Any]:
        """Haushaltsprofil ändern oder lesen: 'Ich vertrage keine Laktose', 'Wir sind zu zweit', 'kein Aldi mehr',
        'Ich will 150 g Protein am Tag', 'Ich habe einen Airfryer, 2 Töpfe und eine 28cm Pfanne, aber keinen Backofen',
        'Budget 70 € pro Woche'. Bei neuen Angaben direkt mit den Änderungen aufrufen (nicht vorher leer lesen). Ohne Argumente: Profil anzeigen."""
        return current().manage_household({k: v for k, v in {
            "members": _dump(members), "restrictions": _dump(restrictions), "nutrition_targets": _dump(nutrition_targets),
            "stores": _dump(stores), "preferences": _dump(preferences), "equipment": _dump(equipment),
            "weekly_budget_eur": weekly_budget_eur, "max_stores_per_trip": max_stores_per_trip,
            "default_meal_types": default_meal_types, "stores_answered": stores_answered}.items() if v is not None})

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

    # --- MCP Prompts -------------------------------------------------------------------------
    @mcp.prompt(name="woche_planen", title="Woche planen")
    def woche_planen() -> str:
        return "Plane mir die nächste Woche (Abendessen). Nutze zuerst, was weg muss, und achte auf Angebote."

    @mcp.prompt(name="einkauf_erfassen", title="Einkauf erfassen")
    def einkauf_erfassen() -> str:
        return "Ich war einkaufen. Frag mich kurz, ob alles von der Liste da war, und buche es."

    @mcp.prompt(name="was_koche_ich_heute", title="Was koche ich heute?")
    def was_koche_ich_heute() -> str:
        return "Was koche ich heute? Schau in den Plan und den Vorrat."

    register_http_routes(
        mcp,
        api_version=API_VERSION,
        default_kitchen=default_kitchen,
        tenant_manager=tenant_manager,
        oauth_provider=oauth_provider,
    )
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
    return build_http_app_with_factory(
        build_server,
        host=host,
        db_path=db_path,
        tenants_dir=tenants_dir,
        token_to_house=token_to_house,
        issuer_url=issuer_url,
        invite_codes=invite_codes,
        public_signup=public_signup,
        max_households=max_households,
        offers_file=offers_file,
        auto_refresh=auto_refresh,
    )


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


__all__ = [
    "API_VERSION",
    "DEFAULT_DB",
    "SessionRegistry",
    "TenantManager",
    "build_http_app",
    "build_server",
    "main",
    "parse_tenants",
]


if __name__ == "__main__":
    raise SystemExit(main())
