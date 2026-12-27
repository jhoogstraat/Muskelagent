"""Pydantic input schemas for MCP tools."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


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
    equipment: list[str] | None = Field(None, description="Benötigte Geräte/Kochgeschirr, z. B. ['Backofen', 'Auflaufform'] oder ['Airfryer']")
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


class Equipment(BaseModel):
    name: str = Field(description="Gerät oder Kochgeschirr, z. B. 'Airfryer', 'Pfanne', 'Topf', 'Backofen', 'Reiskocher', 'Stabmixer'")
    have: bool = Field(True, description="true = vorhanden; false = ausdrücklich nicht vorhanden (z. B. kein Backofen)")
    qty: int | None = Field(None, ge=1, description="Optional: Anzahl, z. B. 2 Töpfe")
    note: str | None = Field(None, description="Optional: Größe oder Details, z. B. '28 cm', '5 L', 'Gusseisen'")
    category: Literal["appliance", "cookware", "bakeware", "tool"] | None = Field(None, description="Optional: appliance, cookware, bakeware, tool")
    remove: bool = False


def dump_model(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(exclude_none=True)
    if isinstance(value, list):
        return [dump_model(v) for v in value]
    if isinstance(value, dict):
        return {k: dump_model(v) for k, v in value.items()}
    return value
