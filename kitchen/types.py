"""Shared TypedDict contracts for core domain records and MCP response envelopes."""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict


class ActionHint(TypedDict):
    tool: str
    when: str
    args: NotRequired[dict[str, Any]]
    requires_user_consent: NotRequired[bool]


class Envelope(TypedDict):
    summary: str
    data: NotRequired[Any]
    next_actions: list[ActionHint]
    ask_user: list[dict[str, Any]]
    warnings: list[str]
    display_hint: NotRequired[str]
    today: NotRequired[str]


class NutritionPer100g(TypedDict, total=False):
    kcal: float | None
    protein_g: float | None
    carbs_g: float | None
    fat_g: float | None


class IngredientRecord(TypedDict, total=False):
    id: str
    name: str
    synonyms: tuple[str, ...]
    category: str | None
    section: str | None
    base_unit: Literal["g", "ml", "pc"]
    g_per_piece: float | None
    density_g_per_ml: float | None
    shelf_life_days: float | None
    opened_shelf_life_days: float | None
    freezer_days: float | None
    storage: str
    allergens: tuple[str, ...]
    animal: str | None
    kcal: float | None
    protein_g: float | None
    carbs_g: float | None
    fat_g: float | None
    nutrient_source: str | None
    price_cents: float | None
    pack_qty: float | None
    is_staple: int
    is_supply: int
    is_builtin: int
    details_known: int
    restock_days: float | None
    restock_per_person: int


class LotRecord(TypedDict, total=False):
    id: str
    ingredient_id: str | None
    kind: Literal["raw", "prepared"]
    recipe_id: str | None
    label: str | None
    qty: float
    reserved: float
    staple_level: str | None
    location: str
    status: str
    best_before_on: str | None
    is_estimated_bb: int
    opened_on: str | None
    added_on: str


class OfferRecord(TypedDict, total=False):
    id: str
    source: str
    store: str
    name: str
    price_cents: int | None
    regular_price_cents: int | None
    unit_price_cents: int | None
    unit_price_unit: str | None
    pack_amount: float | None
    pack_unit: str | None
    valid_from: str | None
    valid_until: str | None
    nutrition: dict[str, Any]
    categories: list[str]
    ingredient_id: str | None
