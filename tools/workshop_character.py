"""Build a newly approved character without writing campaign data.

Callers supply the template's non-derived fields and optional section bodies.
Only an explicit transfer of prior HP carries wounds into the new sheet.
An unidentified item must already have a matching Item Truth in SAVE.md.
The caller validates the entire candidate party before committing the sheet.
"""
from __future__ import annotations

import re
from pathlib import Path

from runtime_model import CAMPAIGN_ID, CHARACTER_ID, canonical_number, require, timestamp
from transaction_rules import save_truths
from transaction_store import digest, read_bounded, read_existing
from v4_core import (CHARACTER_SECTIONS, MODIFIER_KEYS, PLAYER_CHARACTER_HP_BONUS_PER_LEVEL,
                     REVIEWED_OPERATIONAL_SHA256, _read, _safe_path, _validate_character,
                     parse_equipment, parse_items)


TEMPLATE = "workshops/CHARACTER_TEMPLATE.md"
IMPORTED_HP = "Imported HP (current / max)"
SECTIONS = frozenset({
    "Resources", "Conditions and Effects", "Equipment", "Inventory", "Currency", "Features", "Relationships",
})
BASE_FIELDS = {key.capitalize(): key for key in MODIFIER_KEYS[:6]}
BASE_FIELDS.update({"AC": "ac", "Initiative modifier": "initiative", "Speed": "speed"})
REQUIRED_FIELDS = frozenset({
    "Controller", "Name", "Ancestry/species", "Background", "Class and level", "Public goal",
    "Secret goal", "Secret goal visibility", "Base Strength", "Base Dexterity", "Base Constitution",
    "Base Intelligence", "Base Wisdom", "Base Charisma", "Base AC", "Base initiative modifier",
    "Base speed", "Rules max HP", "Proficiency bonus", "Passive Perception", "Hit Dice (current / max)",
    "Opening GP",
})
OPTIONAL_FIELDS = frozenset({
    "Pronouns", "XP", "Saving throws", "Skills", "Languages", "Other proficiencies",
    "Temporary HP", "Death saves", "Exhaustion", "Senses", "Damage resistances", "Damage immunities",
    "Damage vulnerabilities", "Condition immunities", "Combat options", "Spellcasting", "Spellcasting ability",
    "Spell save DC", "Spell attack bonus", "Spell slots", "Cantrips", "Known/prepared spells", "Concentration",
})
FIELD_LINE = re.compile(r"(?m)^- ([^:\n]+): .*$")


def _current_hp(maximum: int, imported: str | None, relative: str) -> int:
    if imported is None:
        return maximum
    match = re.fullmatch(r"([0-9]+) / ([0-9]+)", imported)
    require(match, f"Invalid {IMPORTED_HP}: {relative}")
    current, prior_max = (canonical_number(value, IMPORTED_HP, relative) for value in match.groups())
    missing = prior_max - current
    require(prior_max > 0 and 0 <= missing <= maximum, f"Cannot preserve imported missing HP: {relative}")
    return maximum - missing


def _currency(body: str, opening: str) -> str:
    coins = {"CP": "0", "SP": "0", "EP": "0", "GP": opening, "PP": "0"}
    seen = set()
    for line in body.splitlines():
        match = re.fullmatch(r"- (CP|SP|EP|GP|PP): (0|[1-9][0-9]*)", line)
        require(match and match[1] not in seen, "Invalid or duplicate starting currency")
        seen.add(match[1])
        coins[match[1]] = match[2]
    require(coins["GP"] == opening, "GP must match Opening GP")
    return "\n".join(f"- {key}: {value}" for key, value in coins.items())


def _check_sections(sections: dict[str, str], reserved: set[str]) -> None:
    require(isinstance(sections, dict) and sections.keys() <= SECTIONS, "Unexpected new character section")
    for heading, body in sections.items():
        require(isinstance(body, str) and body.strip() and not re.search(r"[\r\x85\u2028\u2029]", body),
                f"Invalid new character section: {heading}")
        inventory = heading == "Inventory" and body.strip() != "none"
        for line in body.split("\n"):
            if line.lstrip().startswith("#"):
                require(heading == "Inventory" and re.fullmatch(r"### Item [a-z0-9-]+", line),
                        f"Unexpected heading in {heading}")
            elif inventory and line.strip():
                require(re.fullmatch(r"- [^:]+: .+", line), "Unexpected inventory text")
            key = re.match(r"- ([^:]+):", line.lstrip())
            if key and key[1] in reserved:
                require(heading == "Inventory" and key[1] == "Name", f"Reserved field in {heading}")
            if key and key[1] in {"CP", "SP", "EP", "GP", "PP"}:
                require(heading == "Currency", "Currency outside the Currency section")


def _modifiers(root: Path, sections: dict[str, str], relative: str) -> tuple[dict, dict]:
    items = parse_items(sections.get("Inventory", "none").strip(), relative)
    equipped = parse_equipment(sections.get("Equipment", "none").strip(), items, relative)
    totals = dict.fromkeys(MODIFIER_KEYS, 0)
    truths = {}
    if any(item["identification"] == "unidentified" for item in items.values()):
        raw = read_existing(root, "SAVE.md")
        require(raw is not None, "Missing SAVE.md")
        truths = save_truths(raw)
    for item_id, item in items.items():
        modifiers = item["modifiers"]
        if modifiers is None:
            truth = truths.get(item_id)
            require(truth is not None and truth["knowledge"] == "unidentified" and
                    item["enchanted"] in {"unknown", truth["enchanted"]} and
                    all(item[key] == truth[key] for key in ("category", "stackable", "equippable", "slot")),
                    f"Missing or incompatible Item Truth: {item_id}")
            modifiers = truth["modifiers"]
        if item_id in equipped:
            for key, value in modifiers.items():
                totals[key] += value
    return totals, truths


def build_character(root: Path, actor: str, campaign_id: str, updated_at: str, starting_level: int | None,
                    fields: dict[str, str], sections: dict[str, str]) -> str:
    """Render revision one. A replacement may have its own approved level."""
    from state_render import replace_section

    require(isinstance(actor, str) and CHARACTER_ID.fullmatch(actor), "Invalid new character ID")
    require(isinstance(campaign_id, str) and CAMPAIGN_ID.fullmatch(campaign_id), "Invalid Campaign ID")
    relative = f"characters/{actor}.md"
    require(isinstance(updated_at, str) and len(updated_at.splitlines()) == 1, "Invalid character timestamp")
    timestamp(updated_at, "Updated at", relative)
    require(isinstance(fields, dict) and fields.keys() <= REQUIRED_FIELDS | OPTIONAL_FIELDS | {IMPORTED_HP},
            "Unexpected or derived new character field")
    missing = REQUIRED_FIELDS - fields.keys()
    require(not missing, "Missing new character fields: " + ", ".join(sorted(missing)))
    for key, value in fields.items():
        require(isinstance(value, str) and value == value.strip() and 0 < len(value) <= 8192 and
                value != "not-set" and len(value.splitlines()) == 1, f"Invalid new character field: {key}")
    match = re.fullmatch(r".+\s([1-9][0-9]?)", fields["Class and level"])
    require(match and int(match[1]) <= 20, "Invalid Class and level")
    level = int(match[1])
    require(starting_level is None or type(starting_level) is int and level == starting_level,
            "Character level differs from the agreed starting level")

    raw = read_bounded(_safe_path(root, TEMPLATE))
    require(digest(raw) == REVIEWED_OPERATIONAL_SHA256[TEMPLATE], "Character template fingerprint mismatch")
    template = raw.decode("utf-8").replace("# Character pc-01\n", f"# Character {actor}\n", 1)
    reserved = set(FIELD_LINE.findall(template)) | {"Reward marker ID", "Award", "Event", "Effect Event"}
    _check_sections(sections, reserved | {IMPORTED_HP})
    totals, truths = _modifiers(root, sections, relative)
    bonus = PLAYER_CHARACTER_HP_BONUS_PER_LEVEL * level
    base_hp = canonical_number(fields["Rules max HP"], "Rules max HP", relative, maximum=1_000_000) + bonus
    hp = base_hp + totals["max-hp"]
    values = dict.fromkeys(OPTIONAL_FIELDS, "none")
    values.update({"XP": "0", "Temporary HP": "0", "Exhaustion": "0"})
    values.update(fields)
    current = _current_hp(hp, values.pop(IMPORTED_HP, None), relative)
    values.update({"Campaign ID": campaign_id, "Character ID": actor, "Character revision": "1",
                   "Character status": "ready", "Updated at": updated_at,
                   "Player character HP bonus": str(bonus), "Base max HP": str(base_hp),
                   "HP (current / max)": f"{current} / {hp}"})
    for label, key in BASE_FIELDS.items():
        base = fields["Base " + (label.lower() if key in {"initiative", "speed"} else label)]
        require(re.fullmatch(r"[+-]?[0-9]{1,9}", base), f"Invalid base statistic: {label}")
        adjusted = int(base) + totals[key]
        values[label] = f"{adjusted:+d}" if key == "initiative" else str(adjusted)
    require(values.keys() <= reserved, "Character template lacks a required field")
    sheet = FIELD_LINE.sub(lambda m: f"- {m[1]}: {values[m[1]]}" if m[1] in values else m[0], template)
    bodies = {**sections, "Currency": _currency(sections.get("Currency", ""), fields["Opening GP"])}
    for heading, body in bodies.items():
        sheet = replace_section(sheet, heading, body, CHARACTER_SECTIONS, relative)
    sheet = sheet.rstrip("\n") + "\n"
    _read(root, relative, {relative: sheet.encode("utf-8")})
    _validate_character(sheet, actor, campaign_id, 1, truths, [])
    return sheet
