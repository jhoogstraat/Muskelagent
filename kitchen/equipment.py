"""Kitchen equipment vocabulary: canonical cookware/appliance names, synonyms, categories, and recipe inference."""

from __future__ import annotations

import re
from typing import Iterable

from .catalog import norm

EquipmentCategory = str  # "appliance" | "cookware" | "bakeware" | "tool"

# (canonical_name, category, synonyms)
CANONICAL_EQUIPMENT: tuple[tuple[str, EquipmentCategory, tuple[str, ...]], ...] = (
    # Appliances
    ("Backofen", "appliance", ("ofen", "oven", "umluftofen", "herdbackofen", "baking oven")),
    ("Airfryer", "appliance", ("heißluftfritteuse", "heissluftfritteuse", "air fryer", "heißluft fritteuse")),
    ("Mikrowelle", "appliance", ("microwave", "mikro")),
    ("Reiskocher", "appliance", ("rice cooker", "ricecooker")),
    ("Stabmixer", "appliance", ("pürierstab", "puerierstab", "handmixer stab", "immersion blender", "stick blender")),
    ("Standmixer", "appliance", ("mixer", "blender", "hochleistungsmixer", "smoothiemaker", "smoothie maker")),
    ("Handrührgerät", "appliance", ("handrührer", "handmixer", "hand mixer", "rührgerät")),
    ("Küchenmaschine", "appliance", ("thermomix", "food processor", "multizerkleinerer", "zerkleinerer")),
    ("Slow Cooker", "appliance", ("crockpot", "crock pot", "schongarer")),
    ("Schnellkochtopf", "appliance", ("instant pot", "instantpot", "pressure cooker", "dampfdrucktopf")),
    ("Dampfgarer", "appliance", ("steamer",)),
    ("Kontaktgrill", "appliance", ("optigrill", "tischgrill", "paninigrill", "panini grill", "grill")),
    ("Sandwichmaker", "appliance", ("sandwich maker", "sandwichtoaster")),
    ("Toaster", "appliance", ()),
    ("Wasserkocher", "appliance", ("kettle",)),
    ("Waffeleisen", "appliance", ("waffle maker", "waffle iron")),
    ("Sous-vide-Garer", "appliance", ("sous vide", "sous-vide", "sous vide stick")),
    # Cookware
    ("Pfanne", "cookware", ("bratpfanne", "pan", "frying pan", "skillet")),
    ("Gusseisenpfanne", "cookware", ("gusseisen pfanne", "cast iron", "cast iron skillet")),
    ("Grillpfanne", "cookware", ("grill pan",)),
    ("Topf", "cookware", ("kochtopf", "pot", "saucepan", "stieltopf")),
    ("Schmortopf", "cookware", ("dutch oven", "bräter", "braeter", "gusseisentopf")),
    ("Wok", "cookware", ("wokpfanne",)),
    # Bakeware
    ("Auflaufform", "bakeware", ("baking dish", "casserole dish", "gratinform", "ofenform")),
    ("Backblech", "bakeware", ("blech", "baking sheet", "sheet pan")),
    ("Springform", "bakeware", ("kuchenform", "springform pan")),
    ("Kastenform", "bakeware", ("loaf pan", "brotform")),
    ("Muffinform", "bakeware", ("muffinblech", "muffin tin", "muffin pan")),
    # Tools
    ("Küchenwaage", "tool", ("waage", "kitchen scale", "scale")),
    ("Sieb", "tool", ("nudelsieb", "colander", "strainer")),
    ("Reibe", "tool", ("käsereibe", "grater")),
    ("Mörser", "tool", ("moerser", "mortar")),
    ("Nudelholz", "tool", ("teigrolle", "rolling pin")),
)

_SYNONYM_MAP: dict[str, tuple[str, EquipmentCategory]] = {}
for _canon, _cat, _syns in CANONICAL_EQUIPMENT:
    _SYNONYM_MAP[norm(_canon)] = (_canon, _cat)
    for _syn in _syns:
        _SYNONYM_MAP[norm(_syn)] = (_canon, _cat)

# Patterns for conservative auto-inference of required appliances/bakeware from recipe instructions/tags
_INFER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Backofen", re.compile(r"\b(backofen|vorheizen|umluft|ober-/unterhitze|ober- und unterhitze|überbacken|im ofen|in den ofen|\d{3}\s*°?\s*c\b.*\bbacken|\bpreheat\b.*\boven\b)", re.IGNORECASE)),
    ("Airfryer", re.compile(r"\b(airfryer|air fryer|heißluftfritteuse|heissluftfritteuse)\b", re.IGNORECASE)),
    ("Mikrowelle", re.compile(r"\b(mikrowelle|microwave)\b", re.IGNORECASE)),
    ("Reiskocher", re.compile(r"\b(reiskocher|rice cooker)\b", re.IGNORECASE)),
    ("Stabmixer", re.compile(r"\b(stabmixer|pürierstab|puerierstab|pürieren|puerieren|immersion blender)\b", re.IGNORECASE)),
    ("Standmixer", re.compile(r"\b(standmixer|hochleistungsmixer|smoothie[- ]?maker|\bblender\b)\b", re.IGNORECASE)),
    ("Auflaufform", re.compile(r"\b(auflaufform|gratinform|ofenform|baking dish|casserole dish)\b", re.IGNORECASE)),
    ("Backblech", re.compile(r"\b(backblech|baking sheet|sheet pan)\b", re.IGNORECASE)),
    ("Wok", re.compile(r"\b(wok|wokpfanne)\b", re.IGNORECASE)),
    ("Slow Cooker", re.compile(r"\b(slow cooker|crockpot|crock pot|schongarer)\b", re.IGNORECASE)),
    ("Schnellkochtopf", re.compile(r"\b(schnellkochtopf|instant pot|pressure cooker)\b", re.IGNORECASE)),
    ("Kontaktgrill", re.compile(r"\b(kontaktgrill|optigrill|paninigrill)\b", re.IGNORECASE)),
    ("Waffeleisen", re.compile(r"\b(waffeleisen|waffle maker)\b", re.IGNORECASE)),
)


def canonicalize_equipment(name: str, category: str | None = None) -> tuple[str, EquipmentCategory]:
    """Return (canonical_display_name, category) for an equipment name."""
    raw = " ".join(name.strip().split())
    if not raw:
        return "", category or "cookware"
    key = norm(raw)
    hit = _SYNONYM_MAP.get(key)
    if hit is not None:
        return hit[0], category or hit[1]
    return raw, category or "cookware"


def normalize_equipment_list(items: Iterable[str] | None) -> list[str]:
    """Deduplicate and canonicalize a list of equipment names."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in items or ():
        canon, _ = canonicalize_equipment(str(raw))
        if not canon:
            continue
        k = norm(canon)
        if k not in seen:
            seen.add(k)
            out.append(canon)
    return out


def infer_equipment(instructions: str | None = None, tags: Iterable[str] | None = None) -> list[str]:
    """Conservatively infer required appliances/bakeware from recipe instructions and tags."""
    blob = " ".join(part for part in [instructions or "", " ".join(tags or ())] if part)
    if not blob.strip():
        return []
    found: list[str] = []
    seen: set[str] = set()
    for canon, pattern in _INFER_PATTERNS:
        if pattern.search(blob):
            k = norm(canon)
            if k not in seen:
                seen.add(k)
                found.append(canon)
    return found
