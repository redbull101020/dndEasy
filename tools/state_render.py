"""Render a compact semantic V4 intent into a candidate transaction package."""

from __future__ import annotations

if __name__ == "__main__":
    # Compatibility entry. The supported command starts trusted.py directly.
    import subprocess
    import sys
    from pathlib import Path
    raise SystemExit(subprocess.call([sys.executable, "-I", "-B", "-S", "-X", "utf8",
                                    str(Path(__file__).resolve().parents[1] / "trusted.py"),
                                    "state_render", *sys.argv[1:]]))

from cli_errors import Parser, failure
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from protocol import WORKSHOPS, validate_intent
from runtime_model import CAMPAIGN_ID, STATUS_ACTIONS, allowed_target, pause_action, section_ranges
from transaction_rules import (
    check_mechanic,
    expected_effect_event,
    item_curse_status,
    precheck_reroll,
    prepared_manifest,
    read_existing,
    recorded_rolls,
    roll_audit,
    transaction_folder,
    validate_inventory_operation,
    write_durable,
)
from transaction_store import load_json, operation_status, read_bounded, read_json, serialized_writer, tx_path
from v4_core import (
    ADVENTURE_SECTIONS,
    CHARACTER_ID,
    CHARACTER_SECTIONS,
    EQUIPMENT_SLOTS,
    RECENT_CONTEXT_MAX_CHARS,
    SAVE_SECTIONS,
    ValidationError,
    _sections,
    catalog_definition,
    currency_events,
    dm_private_sections,
    field,
    format_item_grants,
    identified_projection,
    inventory_events,
    parse_equipment,
    parse_item_effect_ledger,
    parse_item_truth_registry,
    parse_items,
    parse_reward_item_truths,
    reward_grants,
    timestamp,
    validate,
)


TOP_LEVEL_FIELDS = {
    "schema_version", "expected_configuration_revision", "expected_save_revision", "reason",
    "transition", "mutations", "mechanic", "new_items", "item_truths",
}
REQUIRED_FIELDS = {
    "schema_version", "expected_configuration_revision", "expected_save_revision", "reason",
    "transition", "mutations",
}
SCENE_FIELDS = {"Location", "Situation", "Visible entities", "Immediate dangers"}
COMBAT_FIELDS = {"Status", "Round", "Turn", "Initiative", "Participants", "Situation"}
CHARACTER_FIELD_ALLOWLIST = {
    "Abilities and Proficiencies": {
        "Strength", "Dexterity", "Constitution", "Intelligence", "Wisdom", "Charisma",
        "Proficiency bonus", "Saving throws", "Skills", "Passive Perception", "Languages",
        "Other proficiencies",
    },
    "Combat": {
        "AC", "Initiative modifier", "Speed", "HP (current / max)", "Temporary HP",
        "Hit Dice (current / max)", "Death saves", "Exhaustion", "Senses", "Damage resistances",
        "Damage immunities", "Damage vulnerabilities", "Condition immunities",
    },
    "Spells": {
        "Spellcasting", "Spellcasting ability", "Spell save DC", "Spell attack bonus", "Spell slots",
        "Cantrips", "Known/prepared spells", "Concentration",
    },
}
NEW_ITEM_REQUIRED_FIELDS = {
    "id", "name", "identification", "enchanted", "cursed", "curse_status", "binding",
    "removal_rule", "category", "stackable", "equippable", "slot", "description",
    "rules_effect", "state_effect", "behavior_effect", "modifiers", "suggested_interaction",
}
NEW_ITEM_FIELDS = NEW_ITEM_REQUIRED_FIELDS | {"quantity"}
ITEM_TRUTH_FIELDS = {
    "id", "name", "enchanted", "cursed", "binding", "removal_mode", "removal_rule",
    "removal_check", "removal_dc", "removal_scope", "category", "stackable", "equippable",
    "slot", "description", "rules_effect", "state_effect", "behavior_effect", "modifiers",
    "suggested_interaction", "basis", "base_dc", "knowledge", "effects", "attempts",
}
ITEM_EFFECT_FIELDS = {
    "id", "trigger", "trigger_detail", "frequency", "resolution", "save_check", "dc",
    "automatic_effect", "success_effect", "failure_effect", "automatic_hint", "success_hint",
    "failure_hint", "activates_curse",
}
IDENTIFICATION_ATTEMPT_FIELDS = {
    "tx", "actor", "approach", "mode", "check", "modifier", "dc", "resolution", "roll",
    "outcome", "reroll_of",
}


def compact_json(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def checked_text(value: object, label: str, *, maximum: int = 8192) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or any(token in value for token in ("\r", "\n")):
        raise ValidationError(f"Invalid {label}")
    return value.strip()


def set_field(document: str, key: str, value: object, relative: str) -> str:
    rendered = str(value)
    if "\n" in rendered or "\r" in rendered or len(rendered) > 8192:
        raise ValidationError(f"Invalid field value: {relative}/{key}")
    pattern = rf"(?m)^- {re.escape(key)}:[ \t]*(.*)$"
    start, end = 0, len(document)
    if relative.startswith("characters/") and key in {"GP", "Character revision", "Character status", "Updated at"}:
        section = "Currency" if key == "GP" else "Metadata"
        start, end = section_ranges(document, CHARACTER_SECTIONS, relative)[section]
    elif relative == "SAVE.md" and key in {"Campaign status", "Save revision", "Updated at", "Last transition",
                                          "Workflow stage", "Campaign configuration revision"}:
        start, end = section_ranges(document, SAVE_SECTIONS, relative)["Metadata"]
    updated, count = re.subn(pattern, lambda _: f"- {key}: {rendered}", document[start:end])
    if count != 1:
        raise ValidationError(f"Field {key} occurs {count} times: {relative}")
    return document[:start] + updated + document[end:]


def replace_section(document: str, heading: str, content: str, headings: tuple[str, ...], relative: str) -> str:
    if heading not in headings or not content.strip():
        raise ValidationError(f"Invalid section replacement: {relative}/{heading}")
    start, end = section_ranges(document, headings, relative)[heading]
    suffix = document[end:]
    return document[:start] + "\n" + content.strip() + "\n\n" + suffix.lstrip("\n")


def replace_subsection(section: str, heading: str, content: str, allowed: tuple[str, ...], relative: str) -> str:
    if heading not in allowed or not content.strip():
        raise ValidationError(f"Invalid subsection replacement: {relative}/{heading}")
    start, end = section_ranges(section, allowed, relative, level=3)[heading]
    return section[:start] + "\n" + content.strip() + "\n\n" + section[end:].lstrip("\n")


def append_list_line(section: str, line: str) -> str:
    if section == "none":
        return line
    return section.rstrip() + "\n" + line


def remove_list_line(section: str, line: str) -> str:
    lines = section.splitlines()
    if lines.count(line) != 1:
        raise ValidationError("List entry to remove is missing or duplicated")
    lines.remove(line)
    return "\n".join(lines) if lines else "none"


def format_modifiers(modifiers: object) -> str:
    if modifiers is None:
        return "hidden"
    if not isinstance(modifiers, dict):
        raise ValidationError("Invalid item modifiers")
    if not modifiers:
        return "none"
    return ",".join(f"{key}={int(value):+d}" for key, value in modifiers.items())


def format_item(item: dict[str, object], quantity: int, *, reward: bool = False) -> str:
    item_id = str(item["id"])
    heading = "Reward Item" if reward else "Item"
    lines = [
        f"### {heading} {item_id}",
        f"- Item ID: {item_id}",
        f"- Name: {item['name']}",
        f"- Identification status: {item['identification']}",
        f"- Enchanted: {item['enchanted']}",
        f"- Cursed: {item['cursed']}",
        f"- Curse status: {item['curse_status']}",
        f"- Binding: {item['binding']}",
        f"- Removal rule: {item['removal_rule']}",
        f"- Category: {item['category']}",
    ]
    if not reward:
        lines.append(f"- Quantity: {quantity}")
    lines.extend([
        f"- Stackable: {'yes' if item['stackable'] else 'no'}",
        f"- Equippable: {'yes' if item['equippable'] else 'no'}",
        f"- Slot: {item['slot']}",
        f"- Description: {item['description']}",
        f"- Rules effect: {item['rules_effect']}",
        f"- State effect: {item['state_effect']}",
        f"- Behavior effect: {item['behavior_effect']}",
        f"- Modifiers: {format_modifiers(item['modifiers'])}",
        f"- Suggested interaction: {item['suggested_interaction']}",
    ])
    return "\n".join(lines)


def format_inventory(items: dict[str, dict[str, object]]) -> str:
    if not items:
        return "none"
    return "\n\n".join(format_item(item, int(item["quantity"])) for item in items.values())


def format_equipment(equipment: dict[str, str]) -> str:
    if not equipment:
        return "none"
    ordered = sorted(equipment.items(), key=lambda pair: EQUIPMENT_SLOTS.index(pair[1]))
    return "\n".join(f"- Equipped: {item_id} | slot: {slot}" for item_id, slot in ordered)


def format_inventory_events(events: list[dict[str, object]]) -> str:
    if not events:
        return "none"
    return "\n".join(
        f"- Event: tx={event['tx']}; op={event['op']}; item={event['item']}; "
        f"quantity-change={int(event['change']):+d}; peer={event['peer'] or 'none'}"
        for event in events
    )


def format_currency_events(opening: int | None, events: list[tuple[str, str, int]]) -> str:
    lines = [f"- Opening GP: {'not-set' if opening is None else opening}",
             f"- Event history: {'listed' if events else 'none'}"]
    lines.extend(f"- Event: tx={tx}; kind={kind}; gp={amount:+d}" for tx, kind, amount in events)
    return "\n".join(lines)


def format_attempt(attempt: dict[str, object]) -> str:
    modifier = "none" if attempt["modifier"] is None else f"{int(attempt['modifier']):+d}"
    dc = "none" if attempt["dc"] is None else str(attempt["dc"])
    reroll = attempt["reroll_of"] or "none"
    return (f"- Attempt: tx={attempt['tx']}; actor={attempt['actor']}; approach={attempt['approach']}; "
            f"mode={attempt['mode']}; check={attempt['check']}; modifier={modifier}; dc={dc}; "
            f"resolution={attempt['resolution']}; roll={attempt['roll']}; outcome={attempt['outcome']}; "
            f"reroll-of={reroll}")


def format_truth(truth: dict[str, object]) -> str:
    effects = truth["effects"]
    attempts = truth["attempts"]
    if not isinstance(effects, dict) or not isinstance(attempts, list):
        raise ValidationError("Invalid Item Truth collections")
    lines = [
        f"#### Item Truth {truth['id']}",
        f"- Item ID: {truth['id']}",
        f"- Name: {truth['name']}",
        f"- Enchanted: {truth['enchanted']}",
        f"- Cursed: {truth['cursed']}",
        f"- Binding: {truth['binding']}",
        f"- Removal mode: {truth['removal_mode']}",
        f"- Removal rule: {truth['removal_rule']}",
        f"- Removal check: {truth['removal_check']}",
        f"- Removal DC: {'none' if truth['removal_dc'] is None else truth['removal_dc']}",
        f"- Removal scope: {truth['removal_scope']}",
        f"- Category: {truth['category']}",
        f"- Stackable: {'yes' if truth['stackable'] else 'no'}",
        f"- Equippable: {'yes' if truth['equippable'] else 'no'}",
        f"- Slot: {truth['slot']}",
        f"- Description: {truth['description']}",
        f"- Rules effect: {truth['rules_effect']}",
        f"- State effect: {truth['state_effect']}",
        f"- Behavior effect: {truth['behavior_effect']}",
        f"- Modifiers: {format_modifiers(truth['modifiers'])}",
        f"- Suggested interaction: {truth['suggested_interaction']}",
        f"- Identification basis: {truth['basis']}",
        f"- Base DC: {truth['base_dc']}",
        f"- Knowledge status: {truth['knowledge']}",
        f"- Effect roster: {'listed' if effects else 'none'}",
        f"- Attempt history: {'listed' if attempts else 'none'}",
    ]
    lines.extend("- Effect: " + json.dumps(effect, ensure_ascii=False, separators=(",", ":"))
                 for effect in effects.values())
    lines.extend(format_attempt(attempt) for attempt in attempts)
    return "\n".join(lines)


def format_truths(truths: dict[str, dict[str, object]]) -> str:
    return "\n\n".join(format_truth(truth) for truth in truths.values()) if truths else "none"


def format_effect_events(events: list[dict[str, object]]) -> str:
    if not events:
        return "none"
    return "\n".join(
        f"- Effect Event: tx={event['tx']}; op={event['op']}; actor={event['actor']}; "
        f"item={event['item']}; effect={event['effect']}; trigger={event['trigger']}; "
        f"outcome={event['outcome']}; resolution={event['resolution']}; roll={event['roll']}"
        for event in events
    )


def update_dm_state(save_text: str, *, truths: dict[str, dict[str, object]] | None = None,
                    effects: list[dict[str, object]] | None = None) -> str:
    save = _sections(save_text, "Save", SAVE_SECTIONS, "SAVE.md")
    dm = save["DM Private State"]
    headings = ("Item Truth Registry", "Item Effect Ledger", "Secret Facts", "Clocks", "NPC Intentions", "Plans")
    if truths is not None:
        dm = replace_subsection(dm, "Item Truth Registry", format_truths(truths), headings, "SAVE.md")
    if effects is not None:
        dm = replace_subsection(dm, "Item Effect Ledger", format_effect_events(effects), headings, "SAVE.md")
    return replace_section(save_text, "DM Private State", dm, SAVE_SECTIONS, "SAVE.md")


def roster_ids(save_text: str) -> list[str]:
    return re.findall(r"(?m)^- Character: (pc-[a-z0-9-]+) \| revision: [0-9]+ \| sha256: [0-9a-f]{64}$", save_text)


def character_sections(text: str, actor: str) -> dict[str, str]:
    return _sections(text, f"Character {actor}", CHARACTER_SECTIONS, f"characters/{actor}.md")


def update_character_section(text: str, actor: str, heading: str, content: str) -> str:
    return replace_section(text, heading, content, CHARACTER_SECTIONS, f"characters/{actor}.md")


def apply_modifier_delta(text: str, actor: str, modifiers: dict[str, int], direction: int) -> str:
    sections = character_sections(text, actor)
    ability_fields = {
        "strength": "Strength", "dexterity": "Dexterity", "constitution": "Constitution",
        "intelligence": "Intelligence", "wisdom": "Wisdom", "charisma": "Charisma",
    }
    for key, label in ability_fields.items():
        if key in modifiers:
            current = int(field(sections["Abilities and Proficiencies"], label, f"characters/{actor}.md"))
            text = set_field(text, label, current + direction * int(modifiers[key]), f"characters/{actor}.md")
    combat_fields = {"ac": "AC", "initiative": "Initiative modifier", "speed": "Speed"}
    for key, label in combat_fields.items():
        if key in modifiers:
            current = int(field(character_sections(text, actor)["Combat"], label, f"characters/{actor}.md"))
            value = current + direction * int(modifiers[key])
            text = set_field(text, label, f"{value:+d}" if key == "initiative" else value, f"characters/{actor}.md")
    if "max-hp" in modifiers:
        combat = character_sections(text, actor)["Combat"]
        current, maximum = (int(value) for value in field(combat, "HP (current / max)", f"characters/{actor}.md").split(" / "))
        maximum += direction * int(modifiers["max-hp"])
        if maximum < 1:
            raise ValidationError("Equipment would reduce maximum HP below one")
        text = set_field(text, "HP (current / max)", f"{min(current, maximum)} / {maximum}", f"characters/{actor}.md")
    return text


def append_inventory_event(events: list[dict[str, object]], transaction_id: str, operation: dict) -> None:
    events.append({"tx": transaction_id, "op": operation["op"], "item": operation["item"],
                   "change": operation["quantity_change"], "peer": operation["peer"]})


def normalized_new_items(intent: dict) -> dict[str, dict[str, object]]:
    raw = intent.get("new_items", [])
    if not isinstance(raw, list):
        raise ValidationError("new_items must be a list")
    result: dict[str, dict[str, object]] = {}
    for candidate in raw:
        if (not isinstance(candidate, dict) or not NEW_ITEM_REQUIRED_FIELDS <= set(candidate) or
                set(candidate) - NEW_ITEM_FIELDS or not isinstance(candidate.get("id"), str) or
                candidate["id"] in result):
            raise ValidationError("Invalid or duplicate new item")
        item_id = candidate["id"]
        parsed = parse_items(format_item(candidate, int(candidate.get("quantity", 1))), "intent.json")
        result[item_id] = parsed[item_id]
    return result


def normalized_new_truths(intent: dict) -> dict[str, dict[str, object]]:
    raw = intent.get("item_truths", [])
    if not isinstance(raw, list):
        raise ValidationError("item_truths must be a list")
    if not raw:
        return {}
    for candidate in raw:
        if (not isinstance(candidate, dict) or set(candidate) != ITEM_TRUTH_FIELDS or
                not isinstance(candidate["effects"], dict) or not isinstance(candidate["attempts"], list)):
            raise ValidationError("Invalid item_truths entry")
        if any(not isinstance(effect, dict) or set(effect) != ITEM_EFFECT_FIELDS
               for effect in candidate["effects"].values()):
            raise ValidationError("Invalid item truth effect shape")
        if any(not isinstance(attempt, dict) or set(attempt) != IDENTIFICATION_ATTEMPT_FIELDS
               for attempt in candidate["attempts"]):
            raise ValidationError("Invalid item truth attempt shape")
    body = "\n\n".join(format_truth(candidate) for candidate in raw)
    wrapped = ("### Item Truth Registry\n\n" + body + "\n\n### Item Effect Ledger\n\nnone\n\n"
               "### Secret Facts\n\nnone\n\n### Clocks\n\nnone\n\n### NPC Intentions\n\nnone\n\n### Plans\n\nnone")
    return parse_item_truth_registry(wrapped, "intent.json")


def global_item_catalog(characters: dict[str, str]) -> dict[str, dict[str, object]]:
    result: dict[str, dict[str, object]] = {}
    for actor, text in characters.items():
        items = parse_items(character_sections(text, actor)["Inventory"], f"characters/{actor}.md")
        for item_id, item in items.items():
            if item_id in result and catalog_definition(result[item_id]) != catalog_definition(item):
                raise ValidationError("Existing item catalog is inconsistent")
            result[item_id] = item
    return result


def refresh_curse_statuses(characters: dict[str, str], item_id: str, truth: dict[str, object],
                           effects: list[dict[str, object]]) -> set[str]:
    """Reproject only visible statuses, never reveal or re-equip an item."""
    changed = set()
    for actor, text in characters.items():
        items = parse_items(character_sections(text, actor)["Inventory"], f"characters/{actor}.md")
        item = items.get(item_id)
        if item is None or item["identification"] != "identified":
            continue
        status = item_curse_status(item_id, actor, truth, effects)
        if item["curse_status"] != status:
            item["curse_status"] = status
            characters[actor] = update_character_section(text, actor, "Inventory", format_inventory(items))
            changed.add(actor)
    return changed


def apply_inventory_operations(transaction_id: str, operations: list[dict], characters: dict[str, str],
                               truths: dict[str, dict[str, object]], new_items: dict[str, dict[str, object]]) -> set[str]:
    catalog = global_item_catalog(characters)
    catalog.update(new_items)
    changed: set[str] = set()
    for actor in dict.fromkeys(str(operation["actor"]) for operation in operations):
        if actor not in characters:
            raise ValidationError("Inventory operation references unknown actor")
        relative = f"characters/{actor}.md"
        text = characters[actor]
        sections = character_sections(text, actor)
        items = parse_items(sections["Inventory"], relative)
        equipment = parse_equipment(sections["Equipment"], items, relative)
        events = inventory_events(sections["Inventory Events"], relative)
        for operation in [candidate for candidate in operations if candidate["actor"] == actor]:
            item_id, action, delta = operation["item"], operation["op"], int(operation["quantity_change"])
            if action in {"acquire", "transfer-in"} and item_id not in items:
                if item_id not in catalog:
                    raise ValidationError(f"Inventory addition lacks item definition: {item_id}")
                items[item_id] = dict(catalog[item_id])
                items[item_id]["quantity"] = 0
            if item_id not in items:
                raise ValidationError(f"Inventory operation references unowned item: {item_id}")
            if action == "equip":
                modifiers = items[item_id]["modifiers"]
                if modifiers is None:
                    if item_id not in truths:
                        raise ValidationError("Unidentified equipment lacks Item Truth")
                    modifiers = truths[item_id]["modifiers"]
                equipment[item_id] = str(items[item_id]["slot"])
                text = apply_modifier_delta(text, actor, modifiers, 1)
            elif action == "unequip":
                modifiers = items[item_id]["modifiers"]
                if modifiers is None:
                    if item_id not in truths:
                        raise ValidationError("Unidentified equipment lacks Item Truth")
                    modifiers = truths[item_id]["modifiers"]
                if item_id not in equipment:
                    raise ValidationError("Cannot unequip inactive item")
                del equipment[item_id]
                text = apply_modifier_delta(text, actor, modifiers, -1)
            items[item_id]["quantity"] = int(items[item_id]["quantity"]) + delta
            if int(items[item_id]["quantity"]) < 0:
                raise ValidationError("Inventory quantity would become negative")
            if int(items[item_id]["quantity"]) == 0:
                if item_id in equipment:
                    raise ValidationError("Cannot remove an equipped item")
                del items[item_id]
            append_inventory_event(events, transaction_id, operation)
        text = update_character_section(text, actor, "Inventory", format_inventory(items))
        text = update_character_section(text, actor, "Equipment", format_equipment(equipment))
        text = update_character_section(text, actor, "Inventory Events", format_inventory_events(events))
        characters[actor] = text
        changed.add(actor)
    return changed


def replace_scene_field(save_text: str, scene_id: str, key: str, value: str) -> str:
    save = _sections(save_text, "Save", SAVE_SECTIONS, "SAVE.md")
    scenes = save["Current Scenes"]
    marker = re.search(rf"(?m)^### Scene {re.escape(scene_id)}$", scenes)
    if marker is None:
        raise ValidationError("Unknown scene")
    start = marker.start()
    following = re.search(r"(?m)^### Scene ", scenes[marker.end():])
    end = marker.end() + following.start() if following else len(scenes)
    block = scenes[start:end]
    updated = set_field(block, key, value, "SAVE.md")
    scenes = scenes[:start] + updated + scenes[end:]
    return replace_section(save_text, "Current Scenes", scenes, SAVE_SECTIONS, "SAVE.md")


def apply_mutations(save_text: str, characters: dict[str, str], mutations: object) -> tuple[str, set[str], str | None]:
    if not isinstance(mutations, list) or len(mutations) > 64:
        raise ValidationError("mutations must be a list with at most 64 entries")
    changed: set[str] = set()
    close_stage: str | None = None
    for mutation in mutations:
        if not isinstance(mutation, dict) or not isinstance(mutation.get("op"), str):
            raise ValidationError("Invalid mutation")
        operation = mutation["op"]
        if operation in {"scene-set", "recent-context-set"}:
            expected = {"op", "scene", "value"} | ({"field"} if operation == "scene-set" else set())
            if set(mutation) != expected:
                raise ValidationError("Invalid scene mutation shape")
            key = mutation.get("field", "Recent context")
            if key not in SCENE_FIELDS | {"Recent context"}:
                raise ValidationError("Scene field is not allowlisted")
            if (key == "Recent context" and isinstance(mutation.get("value"), str) and
                    len(mutation["value"]) > RECENT_CONTEXT_MAX_CHARS):
                raise ValidationError(
                    f"Recent context exceeds {RECENT_CONTEXT_MAX_CHARS} characters: SAVE.md"
                )
            maximum = RECENT_CONTEXT_MAX_CHARS if key == "Recent context" else 8192
            save_text = replace_scene_field(save_text, checked_text(mutation["scene"], "scene ID", maximum=64),
                                            str(key), checked_text(mutation["value"], "scene value", maximum=maximum))
        elif operation in {"hp-delta", "temporary-hp-set"}:
            required = {"op", "actor", "value"}
            if set(mutation) != required or type(mutation["value"]) is not int:
                raise ValidationError("Invalid HP mutation")
            actor = str(mutation["actor"])
            if actor not in characters:
                raise ValidationError("Unknown mutation actor")
            text = characters[actor]
            combat = character_sections(text, actor)["Combat"]
            if operation == "hp-delta":
                current, maximum = (int(value) for value in field(combat, "HP (current / max)", f"characters/{actor}.md").split(" / "))
                current = max(0, min(maximum, current + int(mutation["value"])))
                text = set_field(text, "HP (current / max)", f"{current} / {maximum}", f"characters/{actor}.md")
            else:
                if int(mutation["value"]) < 0:
                    raise ValidationError("Temporary HP cannot be negative")
                text = set_field(text, "Temporary HP", mutation["value"], f"characters/{actor}.md")
            characters[actor] = text
            changed.add(actor)
        elif operation == "character-death":
            if (set(mutation) != {"op", "actor"} or not isinstance(mutation["actor"], str) or
                    mutation["actor"] not in characters):
                raise ValidationError("Invalid character death")
            actor = mutation["actor"]
            relative = f"characters/{actor}.md"
            sections = character_sections(characters[actor], actor)
            if (field(sections["Metadata"], "Character status", relative) != "ready" or
                    not field(sections["Combat"], "HP (current / max)", relative).startswith("0 / ")):
                raise ValidationError("Death requires a ready character at zero HP")
            characters[actor] = set_field(characters[actor], "Character status", "dead", relative)
            changed.add(actor)
        elif operation == "character-field-set":
            if set(mutation) != {"op", "actor", "section", "field", "value"}:
                raise ValidationError("Invalid character-field-set mutation")
            actor, section, key = str(mutation["actor"]), str(mutation["section"]), str(mutation["field"])
            if actor not in characters or key not in CHARACTER_FIELD_ALLOWLIST.get(section, set()):
                raise ValidationError("Character field is not allowlisted")
            characters[actor] = set_field(characters[actor], key, checked_text(mutation["value"], "character field"),
                                          f"characters/{actor}.md")
            changed.add(actor)
        elif operation == "resource-set":
            if set(mutation) != {"op", "actor", "resource", "value"}:
                raise ValidationError("Invalid resource-set mutation")
            actor = str(mutation["actor"])
            if actor not in characters:
                raise ValidationError("Unknown resource actor")
            name = checked_text(mutation["resource"], "resource name", maximum=100)
            value_text = checked_text(mutation["value"], "resource value", maximum=500)
            if ":" in name:
                raise ValidationError("Invalid resource name")
            sections = character_sections(characters[actor], actor)
            resources = sections["Resources"]
            line_value = f"- {name}: {value_text}"
            if resources == "none":
                resources = line_value
            elif re.search(rf"(?m)^- {re.escape(name)}: ", resources):
                resources = re.sub(rf"(?m)^- {re.escape(name)}: .*$", lambda _: line_value, resources)
            else:
                resources += "\n" + line_value
            characters[actor] = update_character_section(characters[actor], actor, "Resources", resources)
            changed.add(actor)
        elif operation in {"condition-add", "condition-remove"}:
            if set(mutation) != {"op", "actor", "condition"}:
                raise ValidationError("Invalid condition mutation")
            actor = str(mutation["actor"])
            if actor not in characters:
                raise ValidationError("Unknown condition actor")
            entry = "- " + checked_text(mutation["condition"], "condition", maximum=1000).removeprefix("- ")
            conditions = character_sections(characters[actor], actor)["Conditions and Effects"]
            if operation == "condition-add":
                if entry in conditions.splitlines():
                    raise ValidationError("Condition is already present")
                conditions = append_list_line(conditions, entry)
            else:
                conditions = remove_list_line(conditions, entry)
            characters[actor] = update_character_section(characters[actor], actor, "Conditions and Effects", conditions)
            changed.add(actor)
        elif operation in STATUS_ACTIONS:
            save_text = set_field(save_text, "Campaign status", STATUS_ACTIONS[operation][1], "SAVE.md")
        elif operation == "combat-end":
            if set(mutation) != {"op"}:
                raise ValidationError("Invalid combat end")
            save_text = replace_section(save_text, "Active Combat", "- Status: inactive", SAVE_SECTIONS, "SAVE.md")
        elif operation == "active-combat-set":
            if set(mutation) != {"op", "field", "value"} or mutation["field"] not in COMBAT_FIELDS:
                raise ValidationError("Invalid active-combat-set mutation")
            save = _sections(save_text, "Save", SAVE_SECTIONS, "SAVE.md")
            combat = save["Active Combat"]
            key, value_text = str(mutation["field"]), checked_text(mutation["value"], "combat value")
            if key == "Status" and value_text == "inactive":
                combat = "- Status: inactive"
            elif re.search(rf"(?m)^- {re.escape(key)}: ", combat):
                combat = re.sub(rf"(?m)^- {re.escape(key)}: .*$", lambda _: f"- {key}: {value_text}", combat)
            else:
                combat += f"\n- {key}: {value_text}"
            save_text = replace_section(save_text, "Active Combat", combat, SAVE_SECTIONS, "SAVE.md")
        elif operation == "world-consequence-add":
            if set(mutation) != {"op", "value"}:
                raise ValidationError("Invalid world consequence mutation")
            save = _sections(save_text, "Save", SAVE_SECTIONS, "SAVE.md")
            world = save["Active World State"]
            headings = ("Facts", "Important NPCs", "Consequences", "Operational Notes")
            start, end = section_ranges(world, headings, "SAVE.md", level=3)["Consequences"]
            body = world[start:end].strip()
            body = append_list_line(body, "- Consequence: " + checked_text(mutation["value"], "world consequence"))
            world = replace_subsection(world, "Consequences", body, headings, "SAVE.md")
            save_text = replace_section(save_text, "Active World State", world, SAVE_SECTIONS, "SAVE.md")
        elif operation == "workflow-stage-set":
            if set(mutation) != {"op", "value"} or mutation["value"] not in {"between-adventures", "complete"}:
                raise ValidationError("Invalid workflow-stage-set mutation")
            close_stage = str(mutation["value"])
        else:
            raise ValidationError(f"Unknown semantic mutation: {operation}")
    return save_text, changed, close_stage


def generic_transition(transition: object) -> str:
    if not isinstance(transition, dict) or not transition or len(transition) > 12:
        raise ValidationError("Invalid structured transition")
    ordered: list[str] = []
    for key, value in transition.items():
        if not isinstance(key, str) or re.fullmatch(r"[a-z][a-z0-9-]{0,62}", key) is None:
            raise ValidationError("Invalid transition key")
        text = str(value)
        if not text or len(text) > 1000 or any(token in text for token in (";", "=", "\r", "\n")):
            raise ValidationError("Invalid transition value")
        ordered.append(f"{key}={text}")
    return "; ".join(ordered)


def audited_transition(text: str, record: dict, transaction_id: str) -> str:
    fields = dict(part.strip().split("=", 1) for part in text.split(";"))
    for key, expected in roll_audit(record, transaction_id).items():
        if key in fields and fields[key] != expected:
            raise ValidationError(f"Transition {key} conflicts with recorded roll")
        fields[key] = expected
    return "; ".join(f"{key}={value}" for key, value in fields.items())


def append_currency(text: str, actor: str, events_to_add: list[tuple[str, str, int]], final_gp: int) -> str:
    sections = character_sections(text, actor)
    opening, events = currency_events(sections["Currency Events"], f"characters/{actor}.md")
    events.extend(events_to_add)
    text = update_character_section(text, actor, "Currency Events", format_currency_events(opening, events))
    return set_field(text, "GP", final_gp, f"characters/{actor}.md")


def identification_attempt(mechanic: dict, transaction_id: str, rolls: list[dict], *, reroll_of: str | None = None,
                           origin_mechanic: dict | None = None) -> dict[str, object]:
    if reroll_of is not None:
        assert origin_mechanic is not None
        return {"tx": transaction_id, "actor": mechanic["actor"], "approach": origin_mechanic["approach"],
                "mode": "check", "check": origin_mechanic["check"], "modifier": origin_mechanic["modifier"],
                "dc": origin_mechanic["dc"], "resolution": mechanic["resolution"], "roll": rolls[0]["id"],
                "outcome": mechanic["outcome"], "reroll_of": reroll_of}
    if mechanic["mode"] == "automatic":
        return {"tx": transaction_id, "actor": mechanic["actor"], "approach": mechanic["approach"],
                "mode": "automatic", "check": "none", "modifier": None, "dc": None,
                "resolution": "none", "roll": "none", "outcome": "success", "reroll_of": None}
    return {"tx": transaction_id, "actor": mechanic["actor"], "approach": mechanic["approach"],
            "mode": "check", "check": mechanic["check"], "modifier": mechanic["modifier"],
            "dc": mechanic["dc"], "resolution": mechanic["resolution"], "roll": rolls[0]["id"],
            "outcome": mechanic["outcome"], "reroll_of": None}


def apply_identification(transaction_id: str, mechanic: dict, rolls: list[dict], save_text: str,
                         characters: dict[str, str], *, reroll_of: str | None = None,
                         origin_mechanic: dict | None = None) -> tuple[str, set[str], str]:
    actor, item_id, outcome = mechanic["actor"], mechanic["item"], mechanic.get("outcome", "success")
    save = _sections(save_text, "Save", SAVE_SECTIONS, "SAVE.md")
    truths = parse_item_truth_registry(save["DM Private State"])
    effects = parse_item_effect_ledger(save["DM Private State"])
    if item_id not in truths or truths[item_id]["knowledge"] != "unidentified":
        raise ValidationError("Identification lacks unresolved Item Truth")
    attempt = identification_attempt(mechanic, transaction_id, rolls, reroll_of=reroll_of,
                                     origin_mechanic=origin_mechanic)
    truths[item_id]["attempts"].append(attempt)
    if outcome == "success":
        truths[item_id]["knowledge"] = "identified"
    owners = []
    for owner, text in characters.items():
        if item_id in parse_items(character_sections(text, owner)["Inventory"], f"characters/{owner}.md"):
            owners.append(owner)
    if actor not in owners:
        raise ValidationError("Identification actor does not own the item")
    changed_owners = owners if outcome == "success" else [actor]
    for owner in changed_owners:
        text = characters[owner]
        sections = character_sections(text, owner)
        items = parse_items(sections["Inventory"], f"characters/{owner}.md")
        equipment = parse_equipment(sections["Equipment"], items, f"characters/{owner}.md")
        events = inventory_events(sections["Inventory Events"], f"characters/{owner}.md")
        if outcome == "success":
            quantity = int(items[item_id]["quantity"])
            items[item_id] = identified_projection(truths[item_id], item_curse_status(item_id, owner, truths[item_id], effects))
            items[item_id]["quantity"] = quantity
        events.append({"tx": transaction_id, "op": f"identify-{outcome}", "item": item_id,
                       "change": 0, "peer": None})
        text = update_character_section(text, owner, "Inventory", format_inventory(items))
        text = update_character_section(text, owner, "Equipment", format_equipment(equipment))
        text = update_character_section(text, owner, "Inventory Events", format_inventory_events(events))
        characters[owner] = text
    save_text = update_dm_state(save_text, truths=truths)
    if reroll_of is not None:
        transition = (f"origin-tx={reroll_of}; resolution={mechanic['resolution']}; old-roll={origin_mechanic['_old_roll']}; "
                      f"roll={rolls[0]['id']}; paid-reroll=used; reroll-cost=10 GP; actor={actor}; "
                      f"item={item_id}; identification={outcome}")
    elif mechanic["mode"] == "automatic":
        transition = f"actor={actor}; item={item_id}; identification=success; automatic={mechanic['approach']}"
    else:
        transition = (f"actor={actor}; item={item_id}; identification={outcome}; resolution={mechanic['resolution']}; "
                      f"roll={rolls[0]['id']}; paid-reroll={'available' if outcome == 'failure' else 'unavailable'}" +
                      (f"; origin-tx={transaction_id}" if outcome == "failure" else ""))
    return save_text, set(changed_owners), transition


def apply_adventure_close(transaction_id: str, mechanic: dict, save_text: str, characters: dict[str, str],
                          root: Path, close_stage: str | None) -> tuple[str, set[str], str]:
    adventure_id, outcome = mechanic["adventure_id"], mechanic["result"]
    relative = f"adventures/{adventure_id}.md"
    adventure_data = read_existing(root, relative)
    if adventure_data is None:
        raise ValidationError("Active adventure document is missing")
    adventure_text = adventure_data.decode("utf-8")
    adventure = _sections(adventure_text, f"Adventure {adventure_id}", ADVENTURE_SECTIONS, relative)
    participants = [item.strip() for item in field(adventure["Metadata"], "Participants", relative).split(",")]
    grants = reward_grants(adventure["Rewards"], participants, relative)
    reward_items = parse_items(adventure["Reward Items"], relative, reward=True)
    reward_truths = parse_reward_item_truths(adventure["Reward Item Truths"], relative)
    save = _sections(save_text, "Save", SAVE_SECTIONS, "SAVE.md")
    truths = parse_item_truth_registry(save["DM Private State"])
    changed: set[str] = set()
    for actor in participants:
        grant = grants[(outcome, actor)]
        text = characters[actor]
        sections = character_sections(text, actor)
        currencies = {match.group(1): int(match.group(2)) for match in
                      re.finditer(r"(?m)^- (CP|SP|EP|GP|PP): (0|[1-9][0-9]*)$", sections["Currency"])}
        text = append_currency(text, actor, [(transaction_id, "adventure-reward", int(grant["gp"]))],
                               currencies["GP"] + int(grant["gp"]))
        xp = field(character_sections(text, actor)["Identity"], "XP", f"characters/{actor}.md")
        if xp != "not-applicable":
            text = set_field(text, "XP", int(xp) + int(grant["xp"]), f"characters/{actor}.md")
        current = character_sections(text, actor)
        items = parse_items(current["Inventory"], f"characters/{actor}.md")
        events = inventory_events(current["Inventory Events"], f"characters/{actor}.md")
        for item_id, quantity in grant["items"].items():
            if item_id in items:
                items[item_id]["quantity"] = int(items[item_id]["quantity"]) + int(quantity)
            else:
                items[item_id] = dict(reward_items[item_id])
                items[item_id]["quantity"] = int(quantity)
            events.append({"tx": transaction_id, "op": "reward", "item": item_id,
                           "change": int(quantity), "peer": None})
            if item_id in reward_truths and item_id not in truths:
                truths[item_id] = reward_truths[item_id]
        text = update_character_section(text, actor, "Inventory", format_inventory(items))
        text = update_character_section(text, actor, "Inventory Events", format_inventory_events(events))
        awards = character_sections(text, actor)["Awards"]
        award = (f"- Award: adventure={adventure_id}; result={outcome}; gp={grant['gp']}; xp={grant['xp']}; "
                 f"items={format_item_grants(grant['items'])}; markers={','.join(grant['markers']) or 'none'}")
        text = update_character_section(text, actor, "Awards", append_list_line(awards, award))
        features = character_sections(text, actor)["Features"]
        for marker in grant["markers"]:
            features = append_list_line(features, f"- Reward marker ID: {marker}")
        text = update_character_section(text, actor, "Features", features)
        characters[actor] = text
        changed.add(actor)
    save_text = update_dm_state(save_text, truths=truths)
    save_text = set_field(save_text, "Active adventure", "none", "SAVE.md")
    save_text = set_field(save_text, "Active adventure sha256", "none", "SAVE.md")
    next_stage = close_stage or "between-adventures"
    save_text = set_field(save_text, "Workflow stage", next_stage, "SAVE.md")
    if next_stage == "complete":
        save_text = set_field(save_text, "Campaign status", "ended", "SAVE.md")
    new_revision = int(field(_sections(save_text, "Save", SAVE_SECTIONS, "SAVE.md")["Metadata"],
                             "Save revision", "SAVE.md")) + 1
    ledger = _sections(save_text, "Save", SAVE_SECTIONS, "SAVE.md")["Adventure Ledger"]
    entry = (f"- Adventure: {adventure_id} | result: {outcome} | reward: granted | "
             f"save-revision: {new_revision} | sha256: {sha256(adventure_data)}")
    save_text = replace_section(save_text, "Adventure Ledger", append_list_line(ledger, entry), SAVE_SECTIONS, "SAVE.md")
    return save_text, changed, f"adventure={adventure_id}; result={outcome}; reward=granted"


def load_intent(root: Path, folder: Path) -> tuple[dict, bytes]:
    path = tx_path(root, folder, "intent.json")
    if not path.is_file():
        raise ValidationError("Missing intent.json")
    raw = read_bounded(path, 1024 * 1024)
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValidationError("UTF-8 BOM is forbidden in intent.json")
    intent = load_json(raw, "intent.json")
    if (not isinstance(intent, dict) or not REQUIRED_FIELDS <= set(intent) or
            set(intent) - TOP_LEVEL_FIELDS or intent["schema_version"] != 1):
        raise ValidationError("Invalid intent shape")
    if (type(intent["expected_configuration_revision"]) is not int or
            type(intent["expected_save_revision"]) is not int or
            not isinstance(intent["reason"], str) or not 1 <= len(intent["reason"]) <= 1000):
        raise ValidationError("Invalid intent revisions or reason")
    if "mechanic" in intent and not isinstance(intent["mechanic"], dict):
        raise ValidationError("Invalid intent mechanic")
    validate_intent(intent)
    return intent, raw


def render_record(root: Path, folder: Path, name: str) -> dict | None:
    path = tx_path(root, folder, name)
    if not path.exists():
        return None
    record = read_json(path, 64 * 1024)
    if (set(record) - {"campaign_id"} != {"transaction", "intent_sha256", "rendered_at", "files"} or
            ("campaign_id" in record and (not isinstance(record["campaign_id"], str) or
                                          not CAMPAIGN_ID.fullmatch(record["campaign_id"]))) or
            record["transaction"] != folder.name or not isinstance(record["rendered_at"], str) or
            not isinstance(record["intent_sha256"], str) or
            not re.fullmatch(r"[0-9a-f]{64}", record["intent_sha256"])):
        raise ValidationError(f"Invalid render manifest for transaction {folder.name}: {name}")
    timestamp(record["rendered_at"], "rendered_at", name)
    files = record["files"]
    mandatory = {"proposal.json", "new/SAVE.md"}
    if not isinstance(files, dict) or not mandatory <= files.keys() or len(files) > 25:
        raise ValidationError("Invalid render manifest files")
    for relative, expected in files.items():
        if relative not in mandatory and not (relative.startswith("new/") and allowed_target(relative[4:])):
            raise ValidationError(f"Invalid render output path: {relative}")
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise ValidationError(f"Invalid render output hash: {relative}")
    return record


def check_output(root: Path, folder: Path, name: str, prior: dict | None, pending: dict | None) -> Path:
    """An interrupted replace can leave either the previous or the planned bytes."""
    old = prior["files"].get(name) if prior else None
    new = pending["files"].get(name) if pending else None
    path = tx_path(root, folder, name)
    if path.exists():
        actual = sha256(read_bounded(path))
        if actual not in {old, new}:
            raise ValidationError(f"Previously rendered output was changed manually or is unowned: {name}")
    elif old and (not pending or new):
        raise ValidationError(f"Previously rendered output is missing: {name}")
    temp = tx_path(root, folder, name + ".tmp-v4")
    if temp.exists() and (not new or sha256(read_bounded(temp)) != new):
        raise ValidationError(f"Unowned temporary render output preserved: {name}")
    return path


def render_history(root: Path, folder: Path, intent_hash: str) -> tuple[dict | None, dict | None]:
    prior = render_record(root, folder, "render.json")
    plan = render_record(root, folder, "render-pending.json")
    temp = render_record(root, folder, "render-pending.json.tmp-v4")
    if plan and temp:
        raise ValidationError("Conflicting pending render records")
    pending = plan or temp
    if pending and pending["intent_sha256"] != intent_hash:
        raise ValidationError("Interrupted render requires its original intent")
    temp_receipt = tx_path(root, folder, "render.json.tmp-v4")
    if temp_receipt.exists() and (not plan or read_bounded(temp_receipt, 64 * 1024) != compact_json(plan)):
        raise ValidationError("Unowned temporary render manifest preserved")
    if prior:
        for name in prior["files"]:
            check_output(root, folder, name, prior, plan)
        # A manifest alone cannot authorize deleting a character outside the
        # original proposal. The proposal is replaced only after stale removal.
        raw = read_bounded(tx_path(root, folder, "proposal.json"), 1024 * 1024)
        if sha256(raw) == prior["files"]["proposal.json"]:
            targets = load_json(raw, "proposal.json").get("targets")
            expected = ["SAVE.md"] + sorted(name[4:] for name in prior["files"]
                                             if name.startswith("new/") and name != "new/SAVE.md")
            if targets != expected:
                raise ValidationError("Prior render outputs do not match the transaction proposal")
        elif not plan or any(tx_path(root, folder, name).exists()
                             for name in prior["files"].keys() - plan["files"].keys()):
            raise ValidationError("Cannot establish ownership of stale render outputs")
    return prior, pending


def persist_render(root: Path, folder: Path, outputs: dict[str, bytes], manifest: dict,
                   prior: dict | None, pending: dict | None) -> None:
    if pending and manifest != pending:
        raise ValidationError("Interrupted render no longer produces identical bytes")
    plan_path = tx_path(root, folder, "render-pending.json")
    recorded = pending if plan_path.exists() else None
    stale = prior["files"].keys() - outputs.keys() if prior else set()
    # Check every old and new destination before changing any of them.
    for name in stale | outputs.keys():
        check_output(root, folder, name, prior, recorded)
    encoded = compact_json(manifest)
    if not recorded:
        write_durable(plan_path, encoded, resume=bool(pending))
    for name in sorted(stale):
        path = check_output(root, folder, name, prior, recorded)
        if path.exists():
            path.unlink()
    for name, data in outputs.items():
        path = check_output(root, folder, name, prior, recorded)
        write_durable(path, data, resume=bool(recorded))
    write_durable(tx_path(root, folder, "render.json"), encoded, resume=bool(recorded))
    plan_path = tx_path(root, folder, "render-pending.json")
    if read_bounded(plan_path, 64 * 1024) != encoded:
        raise ValidationError("Pending render changed during write")
    plan_path.unlink()


def apply_inventory_mechanic(transaction_id: str, mechanic: dict, rolls: list[dict], save_text: str,
                             characters: dict[str, str], truths: dict, effects: list[dict],
                             new_items: dict) -> tuple[str, set[str], str | None]:
    kind = mechanic["type"]
    changed: set[str] = set()
    transition_text = None
    if kind == "inventory-change":
        operations = [validate_inventory_operation(operation) for operation in mechanic.get("operations", [])]
        changed |= apply_inventory_operations(transaction_id, operations, characters, truths, new_items)
        for item_id in {op["item"] for op in operations if op["op"] in {"transfer-in", "acquire"}}:
            if item_id in truths:
                changed |= refresh_curse_statuses(characters, item_id, truths[item_id], effects)
    elif kind == "item-effect":
        operations = [validate_inventory_operation(operation) for operation in mechanic.get("inventory_operations", [])]
        changed |= apply_inventory_operations(transaction_id, operations, characters, truths, new_items)
        truth = truths.get(mechanic.get("item"))
        if truth is None or mechanic.get("effect") not in truth["effects"]:
            raise ValidationError("Item effect references unknown truth/effect")
        effect = truth["effects"][mechanic["effect"]]
        roll_id = "none" if mechanic["mode"] == "automatic" else rolls[0]["id"]
        effects.append(expected_effect_event(transaction_id, "trigger", mechanic["actor"], mechanic["item"],
                                              mechanic["effect"], mechanic["trigger"], mechanic["outcome"],
                                              mechanic["resolution"], roll_id))
        if effect["activates_curse"] and item_curse_status(mechanic["item"], mechanic["actor"], truth, effects[:-1]) == "latent":
            effects.append(expected_effect_event(transaction_id, "activate", mechanic["actor"], mechanic["item"],
                                                  mechanic["effect"], mechanic["trigger"], "active",
                                                  mechanic["resolution"], roll_id))
        save_text = update_dm_state(save_text, effects=effects)
        changed |= refresh_curse_statuses(characters, mechanic["item"], truth, effects)
        transition_text = (f"actor={mechanic['actor']}; item={mechanic['item']}; item-effect={mechanic['effect']}; "
                           f"trigger={mechanic['trigger']}; outcome={mechanic['outcome']}; visibility=dm" +
                           (f"; resolution={mechanic['resolution']}; roll={roll_id}" if mechanic["mode"] == "save" else ""))
    return save_text, changed, transition_text


def remove_curse(transaction_id: str, mechanic: dict, rolls: list[dict], save_text: str,
                 characters: dict[str, str], truths: dict, effects: list[dict]) -> tuple[str, set[str], str]:
    changed: set[str] = set()
    truth = truths.get(mechanic.get("item"))
    if truth is None:
        raise ValidationError("Curse removal references unknown item")
    roll_id = "none" if mechanic["mode"] == "automatic" else rolls[0]["id"]
    resolution = "none" if mechanic["mode"] == "automatic" else mechanic["resolution"]
    if mechanic["outcome"] == "success":
        operation = "end" if truth["removal_scope"] == "actor" else "cleanse"
        effects.append(expected_effect_event(transaction_id, operation, mechanic["actor"], mechanic["item"],
                                              "curse", "rule", "ended" if operation == "end" else "removed",
                                              resolution, roll_id))
        save_text = update_dm_state(save_text, effects=effects)
        changed |= refresh_curse_statuses(characters, mechanic["item"], truth, effects)
    changed.add(mechanic["actor"])
    if mechanic["mode"] == "check":
        transition_text = (f"actor={mechanic['actor']}; item={mechanic['item']}; curse-removal={mechanic['outcome']}; "
                           f"mode=check; resolution={resolution}; roll={roll_id}; paid-reroll=unavailable")
    else:
        transition_text = (f"actor={mechanic['actor']}; item={mechanic['item']}; curse-removal=success; "
                           f"mode=automatic; automatic={mechanic['approach']}")
    return save_text, changed, transition_text


def apply_reroll(root: Path, transaction_id: str, mechanic: dict, rolls: list[dict],
                 save_text: str, characters: dict[str, str]) -> tuple[str, set[str], str]:
    actor, origin_id = mechanic["actor"], mechanic["origin_transaction"]
    before_gp, current_gp, old_roll = precheck_reroll(root, origin_id, actor, mechanic["resolution"])
    identification = mechanic["type"] == "item-identification-reroll"
    delta = 0 if identification else mechanic["new_outcome_gp_effect"]
    characters[actor] = append_currency(characters[actor], actor, [
        (transaction_id, "origin-reversal", before_gp - current_gp),
        (transaction_id, "reroll-fee", -10),
        (transaction_id, "reroll-outcome", delta),
    ], before_gp - 10 + delta)
    if identification:
        origin = prepared_manifest(root, transaction_folder(root, origin_id))
        original = origin["proposal"].get("mechanic")
        if (not isinstance(original, dict) or original.get("type") != "item-identification" or
                original.get("mode") != "check" or original.get("outcome") != "failure" or
                not {"approach", "check", "modifier", "dc"} <= original.keys()):
            raise ValidationError("Identification reroll needs a failed identification check")
        return apply_identification(transaction_id, mechanic, rolls, save_text, characters,
                                    reroll_of=origin_id, origin_mechanic={**original, "_old_roll": old_roll})
    transition = (f"origin-tx={origin_id}; resolution={mechanic['resolution']}; "
                  f"old-roll={old_roll}; roll={rolls[0]['id']}; paid-reroll=used; reroll-cost=10 GP")
    return save_text, {actor}, transition


def apply_mechanic(root: Path, transaction_id: str, mechanic: dict | None, rolls: list[dict],
                   save_text: str, characters: dict[str, str], truths: dict, effects: list[dict],
                   new_items: dict, close_stage: str | None) -> tuple[str, set[str], str | None]:
    if close_stage is not None and (mechanic or {}).get("type") != "adventure-close":
        raise ValidationError("workflow-stage-set requires adventure-close")
    if mechanic is None:
        return save_text, set(), None
    kind = mechanic["type"]
    if "actor" in mechanic and mechanic["actor"] not in characters:
        raise ValidationError("Unknown mechanic actor")
    if not rolls and (kind in {"paid-reroll", "item-identification-reroll"} or
                      mechanic.get("mode") in {"check", "save"}):
        raise ValidationError("This mechanic requires a recorded roll")
    if kind in {"inventory-change", "item-effect"}:
        return apply_inventory_mechanic(transaction_id, mechanic, rolls, save_text, characters,
                                        truths, effects, new_items)
    if kind == "item-identification":
        return apply_identification(transaction_id, mechanic, rolls, save_text, characters)
    if kind in {"item-identification-reroll", "paid-reroll"}:
        return apply_reroll(root, transaction_id, mechanic, rolls, save_text, characters)
    if kind == "item-curse-removal":
        return remove_curse(transaction_id, mechanic, rolls, save_text, characters, truths, effects)
    if kind == "adventure-close":
        meta = _sections(save_text, "Save", SAVE_SECTIONS, "SAVE.md")["Metadata"]
        if field(meta, "Active adventure", "SAVE.md") != mechanic["adventure_id"]:
            raise ValidationError("Only the active adventure may be closed")
        return apply_adventure_close(transaction_id, mechanic, save_text, characters, root, close_stage)
    raise ValidationError("Renderer does not support this mechanic")


def build_candidate(root: Path, folder: Path, intent: dict, save_text: str, stage: str,
                    record: dict | None, rendered_at: str) -> tuple[dict[str, bytes], dict]:
    transaction_id = folder.name
    rolls = record["rolls"] if record else []
    characters = {
        actor: read_existing(root, f"characters/{actor}.md").decode("utf-8")
        for actor in roster_ids(save_text)
    }
    original_characters = dict(characters)
    save = _sections(save_text, "Save", SAVE_SECTIONS, "SAVE.md")
    truths = parse_item_truth_registry(save["DM Private State"])
    effects = parse_item_effect_ledger(save["DM Private State"])
    new_items = normalized_new_items(intent)
    new_truths = normalized_new_truths(intent)
    for item_id in set(new_truths) & set(truths):
        raise ValidationError(f"Intent attempts to replace existing Item Truth: {item_id}")
    truths.update(new_truths)
    if new_truths:
        save_text = update_dm_state(save_text, truths=truths)

    mechanic = intent.get("mechanic")
    save_text, changed, close_stage = apply_mutations(save_text, characters, intent["mutations"])
    status_action = pause_action(intent, field(save["Metadata"], "Campaign status", "SAVE.md"), stage, bool(rolls))
    if stage == "playable" and not status_action:
        save_text = set_field(save_text, "Workflow stage", "playing", "SAVE.md")
    save_text, affected, transition_text = apply_mechanic(
        root, transaction_id, mechanic, rolls, save_text, characters, truths, effects, new_items, close_stage)
    changed |= affected

    if status_action:
        transition_text = "kind=" + status_action
    if transition_text is None:
        transition_text = generic_transition(intent["transition"])
    if record:
        transition_text = audited_transition(transition_text, record, transaction_id)
    save_text = set_field(save_text, "Save revision", intent["expected_save_revision"] + 1, "SAVE.md")
    save_text = set_field(save_text, "Updated at", rendered_at, "SAVE.md")
    save_text = set_field(save_text, "Last transition", transition_text, "SAVE.md")

    for actor in changed:
        if actor not in characters:
            raise ValidationError("Changed actor is missing")
        before = character_sections(original_characters[actor], actor)
        revision = int(field(before["Metadata"], "Character revision", f"characters/{actor}.md")) + 1
        characters[actor] = set_field(characters[actor], "Character revision", revision, f"characters/{actor}.md")
        characters[actor] = set_field(characters[actor], "Updated at", rendered_at, f"characters/{actor}.md")
        new_hash = sha256(characters[actor].encode("utf-8"))
        pattern = rf"(?m)^- Character: {re.escape(actor)} \| revision: [0-9]+ \| sha256: [0-9a-f]{{64}}$"
        replacement = f"- Character: {actor} | revision: {revision} | sha256: {new_hash}"
        save_text, count = re.subn(pattern, replacement, save_text)
        if count != 1:
            raise ValidationError("Character roster update failed")

    overlays: dict[str, bytes] = {"SAVE.md": save_text.encode("utf-8")}
    overlays.update({f"characters/{actor}.md": characters[actor].encode("utf-8") for actor in changed})
    fast = (stage == "playing" and
            (mechanic or {}).get("type") not in {"adventure-close", "inventory-change", "item-effect"} and
            not any(mutation["op"] == "character-death" for mutation in intent["mutations"]))
    validate(root, turn=fast, overrides=overlays, check_transactions=False)

    targets = ["SAVE.md"] + sorted(relative for relative in overlays if relative != "SAVE.md")
    proposal: dict[str, object] = {
        "expected_configuration_revision": intent["expected_configuration_revision"],
        "expected_save_revision": intent["expected_save_revision"],
        "targets": targets,
        "rolls": rolls,
        "reason": intent["reason"],
    }
    if mechanic is not None:
        proposal["mechanic"] = mechanic
    if new_items or new_truths:
        kind = mechanic.get("type") if isinstance(mechanic, dict) else None
        operation_key = "inventory_operations" if kind == "item-effect" else "operations"
        operations = mechanic.get(operation_key, []) if kind in {"inventory-change", "item-effect"} else []
        added = {
            operation.get("item") for operation in operations
            if isinstance(operation, dict) and operation.get("op") in {"acquire", "transfer-in"}
        }
        if not set(new_items) <= added or not set(new_truths) <= set(new_items):
            raise ValidationError("New item definitions must belong to this acquisition")
    check_mechanic(root, folder, proposal, overlays)
    return overlays, proposal


@serialized_writer
def render(root: Path, transaction_id: str, *, expected_intent_sha256: str | None = None) -> dict[str, object]:
    folder = transaction_folder(root, transaction_id)
    if operation_status(root, folder) not in {None, "rolled"}:
        raise ValidationError("Renderer may only update an open or rolled transaction")
    intent, intent_raw = load_intent(root, folder)
    intent_hash = sha256(intent_raw)
    if expected_intent_sha256 is not None and intent_hash != expected_intent_sha256:
        raise ValidationError("Transaction ID conflict: intent changed while waiting for the writer")
    prior, pending = render_history(root, folder, intent_hash)
    baseline_save = read_existing(root, "SAVE.md")
    if baseline_save is None:
        raise ValidationError("Current SAVE.md is missing")
    stage = field(_sections(baseline_save.decode("utf-8"), "Save", SAVE_SECTIONS, "SAVE.md")["Metadata"],
                  "Workflow stage", "SAVE.md")
    baseline = validate(root, turn=stage in {"playable", "playing"}, check_transactions=False)
    if (baseline["configuration_revision"] != intent["expected_configuration_revision"] or
            baseline["save_revision"] != intent["expected_save_revision"]):
        raise ValidationError("FAIL: stale context")
    record = recorded_rolls(root, folder)
    pause_action(intent, baseline["campaign_status"], stage, bool(record))
    action = None
    if any(m["op"] in WORKSHOPS for m in intent["mutations"]):
        from workshop_render import build, workshop
        action = workshop(intent)
        if record:
            raise ValidationError("Workshop approvals cannot consume dice")
    if record and (record["configuration_revision"] != intent["expected_configuration_revision"] or
                   record["save_revision"] != intent["expected_save_revision"]):
        raise ValidationError("Durable rolls were recorded against another context")
    if prior and prior["intent_sha256"] == intent_hash and not pending:
        return {"status": "rendered", "transaction": transaction_id, "files": prior["files"],
                "idempotent": True}
    rendered_at = pending["rendered_at"] if pending else datetime.now(timezone.utc).isoformat(timespec="seconds")
    if action:
        overlays = build(root, baseline, intent, action, rendered_at, campaign_id=(pending or {}).get("campaign_id"))
        validate(root, overrides=overlays, check_transactions=False)
        proposal = {"expected_configuration_revision": intent["expected_configuration_revision"],
                    "expected_save_revision": intent["expected_save_revision"],
                    "targets": ["SAVE.md"] + sorted(overlays.keys() - {"SAVE.md"}),
                    "rolls": [], "reason": intent["reason"]}
    else:
        overlays, proposal = build_candidate(root, folder, intent, baseline_save.decode("utf-8"), stage, record, rendered_at)
    outputs = {"proposal.json": compact_json(proposal)}
    outputs.update({f"new/{relative}": data for relative, data in overlays.items()})
    render_manifest = {
        "transaction": transaction_id,
        "intent_sha256": intent_hash,
        "rendered_at": rendered_at,
        "files": {relative: sha256(data) for relative, data in sorted(outputs.items())},
    }
    if action and action["op"] == "campaign-initialize":
        # Reuse the generated ID when resuming an interrupted render.
        render_manifest["campaign_id"] = field(overlays["SAVE.md"].decode(), "Campaign ID", "SAVE.md")
    persist_render(root, folder, outputs, render_manifest, prior, pending)
    intent_size = len(intent_raw)
    candidate_size = sum(len(data) for relative, data in overlays.items())
    return {"status": "rendered", "transaction": transaction_id, "files": render_manifest["files"],
            "intent_bytes": intent_size, "candidate_bytes": candidate_size,
            "write_ratio": round(intent_size / candidate_size, 6) if candidate_size else 0.0,
            "idempotent": False}


def main() -> int:
    parser = Parser(description=__doc__)
    parser.add_argument("transaction_id", nargs="?")
    parser.add_argument("--preview", action="store_true", help="Check a workshop request from stdin without writing")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    arguments = parser.parse_args()
    try:
        if arguments.preview == (arguments.transaction_id is not None):
            parser.error("Choose a transaction ID or --preview")
        root = arguments.root.resolve(strict=True)
        if arguments.preview:
            from workshop_render import preview, read_request
            result = preview(root, read_request(sys.stdin.buffer))
        else:
            result = render(root, arguments.transaction_id)
    except (ValidationError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError,
            OverflowError, RecursionError) as error:
        return failure(error, tx=arguments.transaction_id, operation="render")
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return 0
