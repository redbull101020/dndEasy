"""One approved advancement, based on a fully validated, existing character sheet."""
from __future__ import annotations

import re
from pathlib import Path

from protocol import validate_intent
from runtime_model import field, require
from state_render import (apply_modifier_delta, character_sections, checked_text,
                          set_field, update_character_section)
from transaction_store import JSON_LIMIT, read_json, tx_path
from v4_core import PLAYER_CHARACTER_HP_BONUS_PER_LEVEL
from workshop_character import BASE_FIELDS


BASE = {"Base " + (label.lower() if key in {"initiative", "speed"} else label): key
        for label, key in BASE_FIELDS.items()}
CHOICES = {
    "Abilities and Proficiencies": {"Saving throws", "Skills", "Passive Perception", "Languages",
                                    "Other proficiencies"},
    "Combat": {"Senses", "Damage resistances", "Damage immunities", "Damage vulnerabilities",
               "Condition immunities"},
    "Actions and Attacks": {"Combat options"},
    "Spells": {"Spellcasting", "Spellcasting ability", "Spell save DC", "Spell attack bonus",
               "Spell slots", "Cantrips", "Known/prepared spells"},
}
SECTIONS = {label: section for section, labels in CHOICES.items() for label in labels}
SECTIONS.update(dict.fromkeys(BASE, "Base Statistics"))


def _summary(sheet: dict[str, str], path: str) -> dict:
    base, combat = sheet["Base Statistics"], sheet["Combat"]
    current, maximum = map(int, field(combat, "HP (current / max)", path).split(" / "))
    return {
        "character_revision": int(field(sheet["Metadata"], "Character revision", path)),
        "level": int(field(sheet["Identity"], "Class and level", path).split()[-1]),
        "rules_max_hp": int(field(base, "Rules max HP", path)),
        "player_hp_bonus": int(field(base, "Player character HP bonus", path)),
        "base_max_hp": int(field(base, "Base max HP", path)),
        "current_hp": current, "max_hp": maximum, "missing_hp": maximum - current,
        "hit_dice": field(combat, "Hit Dice (current / max)", path),
        "proficiency_bonus": int(field(sheet["Abilities and Proficiencies"], "Proficiency bonus", path)),
    }


def advance(text: str, action: dict, now: str) -> tuple[str, dict]:
    actor = action["actor"]
    path = f"characters/{actor}.md"
    sheet = character_sections(text, actor)
    require(field(sheet["Metadata"], "Character status", path) == "ready", "Only a ready character can level up")
    before = _summary(sheet, path)
    level = action["target_level"]
    require(level == before["level"] + 1 and level <= 20, "Expected the next level, up to level 20")
    # The agreed ordinary maximum already includes class, Constitution and any
    # table-specific rules. Only the PC bonus and equipment are applied here.
    rules = action["rules_max_hp"]
    bonus = PLAYER_CHARACTER_HP_BONUS_PER_LEVEL * level
    require(before["rules_max_hp"] < rules <= 1_000_000 - bonus, "Invalid advancement of Rules max HP")
    base = rules + bonus
    # Both sides are fully validated against the true equipped modifiers.
    # Carry their net value once without revealing any hidden item's properties.
    maximum = base + (before["max_hp"] - before["base_max_hp"])
    current = maximum - before["missing_hp"]
    dice, pool = before["hit_dice"].split(" / ")
    total, sides = pool.split("d")
    identity = field(sheet["Identity"], "Class and level", path)
    choices = action.get("fields", {})
    require(choices.keys() <= SECTIONS.keys(), "Unsupported level-up field")
    updates = {
        "Updated at": now, "Character revision": before["character_revision"] + 1,
        "Class and level": re.sub(r"[0-9]+$", str(level), identity),
        "Rules max HP": rules, "Player character HP bonus": bonus, "Base max HP": base,
        "HP (current / max)": f"{current} / {maximum}",
        "Hit Dice (current / max)": f"{int(dice) + 1} / {int(total) + 1}d{sides}",
        "Proficiency bonus": before["proficiency_bonus"] + int(level in (5, 9, 13, 17)),
    }
    deltas = {}
    previous = {}
    for key, raw in choices.items():
        value = checked_text(raw, key)
        require(value == raw and value != "not-set" and len(value.splitlines()) == 1,
                "Invalid level-up choice")
        previous[key] = field(sheet[SECTIONS[key]], key, path)
        if key in BASE:
            require(re.fullmatch(r"[+-]?[0-9]{1,9}", value), "Invalid base statistic")
            deltas[BASE[key]] = int(value) - int(previous[key])
        updates[key] = value
    for key, value in updates.items():
        text = set_field(text, key, value, path)
    if deltas:
        text = apply_modifier_delta(text, actor, deltas, 1)
    additions = action.get("new_features", [])
    if additions:
        features = [] if sheet["Features"] == "none" else sheet["Features"].splitlines()
        for item in additions:
            require(checked_text(item, "feature") == item and len(item.splitlines()) == 1 and
                    not item.startswith(("#", "-")) and item not in ("none", "not-set"), "Invalid new feature")
            line = "- Feature: " + item
            require(line not in features, "Duplicate feature")
            features.append(line)
        text = update_character_section(text, actor, "Features", "\n".join(features))
    after = _summary(character_sections(text, actor), path)
    return text, {"actor": actor, "before": before, "after": after,
                  "fields": {key: {"before": previous[key], "after": value} for key, value in choices.items()},
                  "new_features": additions}


def check_approval(root: Path, folder: Path, baseline: dict, proposal: dict, outputs: dict[str, bytes]) -> None:
    """Do not let a hand-written proposal mix a level with rewards or other edits."""
    from workshop_render import build, workshop
    path = tx_path(root, folder, "intent.json")
    require(path.is_file() and not proposal["rolls"] and "mechanic" not in proposal,
            "Level-up requires a separate approved workshop request")
    intent = read_json(path, JSON_LIMIT)
    validate_intent(intent)
    action = workshop(intent)
    require(action and action["op"] == "character-level-up", "Expected approved character-level-up")
    stamp = field(outputs["SAVE.md"].decode("utf-8"), "Updated at", "SAVE.md")
    require(outputs == build(root, baseline, intent, action, stamp), "Level-up differs from the approved changes")
