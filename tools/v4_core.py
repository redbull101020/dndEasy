"""Read-only validation of a fresh v4 campaign and its linked documents."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import stat
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit


from transaction_store import read_bounded, unfinished_transaction
from runtime_model import (ADVENTURE_ID, CAMPAIGN_ID, CHARACTER_ID, DIGEST, FORMAT_VERSION,
                           MAX_TEXT_BYTES, RECENT_CONTEXT_MAX_CHARS, REPARSE, STAGES,
                           ValidationError, _sections, allowed_target, canonical_number, field, require, section_bodies, timestamp)


BASE_FILES = ("CAMPAIGN.md", "SAVE.md", "AGENTS.md", "PROJECT_INSTRUCTIONS.md")
BASE_DIRS = ("characters", "adventures", "transactions", "workshops", "references", "journal", "backups", "tools")
REVIEWED_OPERATIONAL_SHA256 = {
    "tools/diagnostics.py": "e2fe1a1237e15f1a7e9f8fd19c9f3f15b8acf92965a67fd33e54d89baf0fa8d1",
    "tools/level_up.py": "9a2e5668d7b0033520ea9df0bec18d3136e3f1280d4779cd3e0a045efa091c6c",
    "tools/workshop_character.py": "3f0ee341fce2855f98c4d0f94f9b5a624a7e14177c3daa9d52ad634c2f15e2cf",
    "tools/workshop_render.py": "616f33ef72b06ed4e112b89b8be66162dc70499335465c681ae4c5cbcbeb945a",
    "SETUP_GUIDE.md": "3e9d034cb1d58c80807803e052567be0fe55933c950159cea77e3ff578089bc2",
    "tools/cli_errors.py": "ed3a564d9c7d7135a3b33024f7f0e882a4f80810892566561b75b1b37da2c1d5",
    "tools/runtime_model.py": "dd31d7401e4a8539f3588474e22be904246e9c28c74fc99bbcd1f6f3fc18ab56",
    "tools/protocol.py": "4af6a1ceabc05fe5fc9e07c9dca57bf909da1d282c3b6017182a338706bf7d00",
    "tools/snapshot.py": "40f384896b27048bc68db4b0feccd3fdd7441f26886c69bdd3998af47aed4b63",
    "tools/transaction_store.py": "b35f74a223e394445e05540fa38e59368cb305bbe54ded2f6ee50209ff04ba36",
    "tools/transaction_rules.py": "69c8c241a4a363e64a9858eb9c73f9d063d4f5d0037585b1925c54151feffe16",
    "tools/transaction_checks.py": "cdec2102cd7dfc89caafbd38b89b2488cd83d615832e690a44bc43b8b314680c",
    "AGENTS.md": "601f03d63942f77ade2407856fd4d336d83f1550327f9b46e110d61c7bdadf35",
    "PROJECT_INSTRUCTIONS.md": "d55b56bf7ca39b0aa39c4ce26ae85de04a588df08c68441d6f5bcc9d622b5bdc",
    "workshops/COORDINATOR_GUIDE.md": "9886925e7e3cfdc48d3fa76fc323c732ce97ac024bbc295b79dfe15882865da5",
    "workshops/LORE_GUIDE.md": "a0e9ae67410ef1bd242639f78833a8ab9b8c0a76e32fbc3d5175227b92150559",
    "workshops/CHARACTER_GUIDE.md": "1ef999502323d29fc8da53c985baf21bb9ec80f074547a0b2173f7b6b04c3fa8",
    "workshops/NARRATIVE_GUIDE.md": "5dcdd90f3afc275abfda5a55663db87342641a806b92ed16fe73dffe62dcf2f7",
    "workshops/LORE_TEMPLATE.md": "fbac9df3cb1394b3a9a3ee2ab554c3cb25034e87d43469340575616a6019e8a4",
    "workshops/CHARACTER_TEMPLATE.md": "005b2eef436718d5e8ea0acdfcafef26ae5d9741f149a26351b75f4c2d5899c6",
    "workshops/STORY_TEMPLATE.md": "ec87e194a29885c7ab909610870c27f3a82b350e03d5e0d4efb839967eb6443b",
    "workshops/ADVENTURE_TEMPLATE.md": "67aeade5dd6eefa8f165e154c50a19cac1d7a94255741de3a1e7e378eea87e1c",
    "tools/dice.py": "920e879c297238928edfbcf50c69be1d0bff783eb78c0ad63f5a2796648a62f8",
    "tools/state_commit.py": "80737958aa1438e55f817e1c7aad1a77c936bbf8d7e9aa81cf90b4a34eb3fbdd",
    "tools/state_render.py": "cc7a44445c2a75dbdf4b7bad64b7a02c8e2e14a3305ca13eb5150e09255c4b5c",
    "tools/turn_context.py": "30e8253d89b84cf2fdca447c7f4af719a95eefbd5c5a69820cf047533de6c025",
    "tools/validate_runtime.py": "e8779fe628b42a7cb3afaa7f52b316c2c1d2d8d0f6972cf02040a84c425cf71a",
    "tools/build_release.py": "fdf8052f09268af51a69ab350e107fe8bb764c11ec598c22b01a9135ff72ec25",
}
CAMPAIGN_SECTIONS = (
    "Metadata", "Rules Baseline", "Campaign Premise", "Play Style", "Narrative Direction",
    "Party Setup", "Character Creation", "World and Rules Tracking", "Roll Policy",
    "House Rules", "Persistent Rulings", "Player Preferences", "Content Boundaries",
)
SAVE_SECTIONS = (
    "Metadata", "Player Characters", "Current Scenes", "Adventure Ledger", "Active Combat",
    "Active Quests", "Active World State", "DM Private State",
)
CHARACTER_SECTIONS = (
    "Metadata", "Identity", "Goals", "Base Statistics", "Abilities and Proficiencies", "Combat", "Resources",
    "Conditions and Effects", "Equipment", "Inventory", "Inventory Events", "Currency", "Currency Events",
    "Awards", "Features", "Actions and Attacks", "Spells", "Relationships",
)
LORE_SECTIONS = ("Metadata", "Player Introduction", "World Constants", "History and Factions", "Locations and Hooks", "DM Spoilers")
STORY_SECTIONS = ("Metadata", "Player Introduction", "Campaign Goal", "Flexible Beats", "Possible Endings", "DM Spoilers")
ADVENTURE_SECTIONS = ("Metadata", "Player Introduction", "Objective and Pressure", "Closure", "Rewards",
                      "Reward Items", "Reward Item Truths", "DM Scenario")
REWARD_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
EVENT_KIND = {"ordinary", "origin-reversal", "reroll-fee", "reroll-outcome", "adventure-reward"}
ITEM_CATEGORIES = {"armor", "weapon", "clothing", "accessory", "consumable", "tool", "quest", "material", "misc"}
EQUIPMENT_SLOTS = (
    "head", "neck", "shoulders", "torso", "back", "hands", "waist", "legs", "feet", "ring",
    "main-hand", "off-hand", "two-hands",
)
MODIFIER_KEYS = (
    "strength", "dexterity", "constitution", "intelligence", "wisdom", "charisma",
    "ac", "initiative", "speed", "max-hp",
)
PLAYER_CHARACTER_HP_BONUS_PER_LEVEL = 2
INVENTORY_OPERATIONS = {
    "acquire", "reward", "discard", "transfer-in", "transfer-out", "use", "equip", "unequip",
    "identify-success", "identify-failure",
}
UNKNOWN_ITEM_EFFECT = "неизвестно до опознания"
UNKNOWN_REMOVAL_RULE = "неизвестно до опознания"
ITEM_EFFECT_TRIGGERS = {"acquire", "equip", "use", "unequip", "possess", "scene-start", "turn-start", "rule"}
ITEM_EFFECT_FREQUENCIES = {"once", "once-per-actor", "repeatable"}
ITEM_EFFECT_OPERATIONS = {"activate", "trigger", "end", "cleanse"}


def id_list(value: str, relative: str) -> tuple[str, ...]:
    if value == "none":
        return ()
    values = tuple(value.split(","))
    require(bool(values) and len(values) == len(set(values)) and
            all(REWARD_ID.fullmatch(item) is not None for item in values), f"Invalid reward IDs: {relative}")
    return values


def item_grants(value: str, relative: str) -> dict[str, int]:
    if value == "none":
        return {}
    result: dict[str, int] = {}
    for entry in value.split(","):
        match = re.fullmatch(r"([a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?):([1-9][0-9]*)", entry)
        require(match is not None and match.group(1) not in result, f"Invalid item grant: {relative}")
        result[match.group(1)] = canonical_number(match.group(2), "Item grant quantity", relative, maximum=1_000_000_000)
    return result


def format_item_grants(items: dict[str, int]) -> str:
    return ",".join(f"{item}:{quantity}" for item, quantity in items.items()) or "none"


def signed_number(value: str, key: str, relative: str, *, maximum: int = 1_000_000) -> int:
    require(re.fullmatch(r"[+-](?:0|[1-9][0-9]*)", value) is not None, f"Invalid {key}: {relative}")
    number = int(value)
    require(abs(number) <= maximum and value == f"{number:+d}", f"Invalid {key}: {relative}")
    return number


def parse_modifiers(value: str, relative: str, *, allow_hidden: bool = False) -> dict[str, int] | None:
    if value == "hidden":
        require(allow_hidden, f"Hidden modifiers are forbidden here: {relative}")
        return None
    if value == "none":
        return {}
    result: dict[str, int] = {}
    for entry in value.split(","):
        match = re.fullmatch(r"([a-z-]+)=([+-](?:0|[1-9][0-9]*))", entry)
        require(match is not None and match.group(1) in MODIFIER_KEYS and match.group(1) not in result,
                f"Invalid item modifier: {relative}")
        result[match.group(1)] = signed_number(match.group(2), "item modifier", relative, maximum=1000)
    require(tuple(result) == tuple(key for key in MODIFIER_KEYS if key in result),
            f"Item modifiers are not in canonical order: {relative}")
    return result


def item_definition(item: dict[str, object]) -> dict[str, object]:
    return {key: value for key, value in item.items() if key != "quantity"}


def catalog_definition(item: dict[str, object]) -> dict[str, object]:
    """Owner-specific curse status is checked against the ledger, not another owner."""
    return {key: value for key, value in item.items() if key not in {"quantity", "curse_status"}}


def parse_items(section: str, relative: str, *, reward: bool = False) -> dict[str, dict[str, object]]:
    if section == "none":
        return {}
    label = "Reward Item" if reward else "Item"
    pattern = rf"(?m)^### {label} ([a-z0-9-]+)$"
    matches = list(re.finditer(pattern, section))
    require(matches and matches[0].start() == 0, f"Invalid item roster: {relative}")
    result: dict[str, dict[str, object]] = {}
    expected_fields = ["Item ID", "Name", "Identification status", "Enchanted", "Cursed", "Curse status",
                       "Binding", "Removal rule", "Category"]
    if not reward:
        expected_fields.append("Quantity")
    expected_fields += ["Stackable", "Equippable", "Slot", "Description", "Rules effect", "State effect",
                        "Behavior effect", "Modifiers", "Suggested interaction"]
    for index, match in enumerate(matches):
        item_id = match.group(1)
        require(REWARD_ID.fullmatch(item_id) is not None and item_id not in result, f"Duplicate/invalid Item ID: {relative}")
        end = matches[index + 1].start() if index + 1 < len(matches) else len(section)
        block = section[match.start():end].strip()
        keys = re.findall(r"(?m)^- ([^:\n]+):", block)
        require(keys == expected_fields, f"Invalid item field order: {relative}/{item_id}")
        require(field(block, "Item ID", relative) == item_id, f"Item heading/ID mismatch: {relative}/{item_id}")
        name = field(block, "Name", relative)
        identification = field(block, "Identification status", relative)
        enchanted = field(block, "Enchanted", relative)
        cursed = field(block, "Cursed", relative)
        curse_status = field(block, "Curse status", relative)
        binding = field(block, "Binding", relative)
        removal_rule = field(block, "Removal rule", relative)
        category = field(block, "Category", relative)
        stackable = field(block, "Stackable", relative)
        equippable = field(block, "Equippable", relative)
        slot = field(block, "Slot", relative)
        require(name != "not-set" and category in ITEM_CATEGORIES, f"Invalid item identity: {relative}/{item_id}")
        require(identification in {"identified", "unidentified"}, f"Invalid identification status: {relative}/{item_id}")
        require(enchanted in {"yes", "no", "unknown"}, f"Invalid enchanted status: {relative}/{item_id}")
        require(cursed in {"yes", "no", "unknown"}, f"Invalid cursed status: {relative}/{item_id}")
        require(curse_status in {"none", "latent", "active", "removed", "unknown"},
                f"Invalid curse state: {relative}/{item_id}")
        require(binding in {"none", "equipped", "possessed", "unknown"},
                f"Invalid item binding: {relative}/{item_id}")
        require(identification != "identified" or enchanted != "unknown", f"Identified item has unknown enchantment: {relative}/{item_id}")
        require(stackable in {"yes", "no"} and equippable in {"yes", "no"}, f"Invalid item flags: {relative}/{item_id}")
        require(slot in {*EQUIPMENT_SLOTS, "none"}, f"Invalid item slot: {relative}/{item_id}")
        for key in ("Description", "Rules effect", "State effect", "Behavior effect", "Suggested interaction"):
            require(field(block, key, relative) != "not-set", f"Missing {key}: {relative}/{item_id}")
        modifiers = parse_modifiers(field(block, "Modifiers", relative), relative,
                                    allow_hidden=identification == "unidentified")
        if identification == "unidentified":
            require(modifiers is None, f"Unidentified item modifiers must be hidden: {relative}/{item_id}")
            require(cursed == curse_status == binding == "unknown" and removal_rule == UNKNOWN_REMOVAL_RULE,
                    f"Unidentified item leaks curse properties: {relative}/{item_id}")
            for key in ("Rules effect", "State effect", "Behavior effect"):
                require(field(block, key, relative) == UNKNOWN_ITEM_EFFECT,
                        f"Unidentified item leaks {key}: {relative}/{item_id}")
        else:
            require(modifiers is not None, f"Identified item modifiers are missing: {relative}/{item_id}")
            require(cursed in {"yes", "no"} and binding in {"none", "equipped", "possessed"},
                    f"Identified item has hidden curse fields: {relative}/{item_id}")
            require((cursed == "no" and curse_status == "none" and binding == "none" and removal_rule == "none") or
                    (cursed == "yes" and curse_status in {"latent", "active", "removed"} and removal_rule != "none"),
                    f"Identified curse fields are inconsistent: {relative}/{item_id}")
        require((equippable == "yes") == (slot != "none"), f"Equippable/slot mismatch: {relative}/{item_id}")
        require(equippable == "yes" or not modifiers, f"Non-equippable item has persistent modifiers: {relative}/{item_id}")
        require(not (stackable == "yes" and equippable == "yes"), f"Equippable item cannot stack: {relative}/{item_id}")
        item: dict[str, object] = {
            "id": item_id, "name": name, "identification": identification, "enchanted": enchanted,
            "cursed": cursed, "curse_status": curse_status, "binding": binding, "removal_rule": removal_rule,
            "category": category, "stackable": stackable == "yes",
            "equippable": equippable == "yes", "slot": slot, "description": field(block, "Description", relative),
            "rules_effect": field(block, "Rules effect", relative), "state_effect": field(block, "State effect", relative),
            "behavior_effect": field(block, "Behavior effect", relative), "modifiers": modifiers,
            "suggested_interaction": field(block, "Suggested interaction", relative),
        }
        if not reward:
            quantity = canonical_number(field(block, "Quantity", relative), "Item quantity", relative, maximum=1_000_000_000)
            require(quantity > 0 and (item["stackable"] or quantity == 1), f"Invalid item quantity: {relative}/{item_id}")
            item["quantity"] = quantity
        result[item_id] = item
    return result


def parse_equipment(section: str, items: dict[str, dict[str, object]], relative: str) -> dict[str, str]:
    if section == "none":
        return {}
    result: dict[str, str] = {}
    for line in section.splitlines():
        match = re.fullmatch(r"- Equipped: ([a-z0-9-]+) \| slot: ([a-z-]+)", line)
        require(match is not None, f"Invalid equipment entry: {relative}")
        item_id, slot = match.groups()
        require(item_id in items and item_id not in result and items[item_id]["equippable"] and
                items[item_id]["slot"] == slot,
                f"Unknown or mismatched equipped item: {relative}/{item_id}")
        result[item_id] = slot
    slots = list(result.values())
    require(len(slots) == len(set(slots)), f"Duplicate equipment slot: {relative}")
    require("two-hands" not in slots or not ({"main-hand", "off-hand"} & set(slots)), f"Two-hand slot conflict: {relative}")
    require(slots == sorted(slots, key=EQUIPMENT_SLOTS.index), f"Equipment slots are not in canonical order: {relative}")
    return result


def inventory_events(section: str, relative: str) -> list[dict[str, object]]:
    if section == "none":
        return []
    events: list[dict[str, object]] = []
    for line in section.splitlines():
        match = re.fullmatch(
            r"- Event: tx=([0-9]{8}); op=([a-z-]+); item=([a-z0-9-]+); quantity-change=([+-](?:0|[1-9][0-9]*)); peer=(none|pc-[a-z0-9-]+)", line)
        require(match is not None and match.group(2) in INVENTORY_OPERATIONS and REWARD_ID.fullmatch(match.group(3)) is not None,
                f"Invalid inventory event: {relative}")
        transaction, operation, item_id, raw_change, raw_peer = match.groups()
        change = signed_number(raw_change, "inventory quantity change", relative, maximum=1_000_000_000)
        peer = None if raw_peer == "none" else raw_peer
        if operation in {"acquire", "reward", "transfer-in"}:
            require(change > 0, f"Inventory addition must be positive: {relative}")
        elif operation in {"discard", "transfer-out"}:
            require(change < 0, f"Inventory removal must be negative: {relative}")
        elif operation == "use":
            require(change <= 0, f"Item use cannot add quantity: {relative}")
        elif operation in {"equip", "unequip", "identify-success", "identify-failure"}:
            require(change == 0, f"Equipment event cannot change quantity: {relative}")
        require((operation in {"transfer-in", "transfer-out"}) == (peer is not None), f"Invalid inventory peer: {relative}")
        events.append({"tx": transaction, "op": operation, "item": item_id, "change": change, "peer": peer})
    identities = [(event["tx"], event["op"], event["item"], event["peer"]) for event in events]
    require(len(identities) == len(set(identities)), f"Duplicate inventory event: {relative}")
    return events


def item_truth_definition(item: dict[str, object]) -> dict[str, object]:
    return {key: value for key, value in item.items() if key not in {"knowledge", "attempts"}}


def parse_item_effect(raw: str, relative: str, item_id: str) -> dict[str, object]:
    try:
        effect = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValidationError(f"Invalid item effect JSON: {relative}/{item_id}") from error
    expected = {
        "id", "trigger", "trigger_detail", "frequency", "resolution", "save_check", "dc",
        "automatic_effect", "success_effect", "failure_effect", "automatic_hint", "success_hint",
        "failure_hint", "activates_curse",
    }
    require(isinstance(effect, dict) and set(effect) == expected,
            f"Invalid item effect shape: {relative}/{item_id}")
    require(isinstance(effect["id"], str) and REWARD_ID.fullmatch(effect["id"]) is not None,
            f"Invalid item effect ID: {relative}/{item_id}")
    require(effect["trigger"] in ITEM_EFFECT_TRIGGERS and effect["frequency"] in ITEM_EFFECT_FREQUENCIES and
            effect["resolution"] in {"automatic", "save"} and type(effect["activates_curse"]) is bool,
            f"Invalid item effect controls: {relative}/{item_id}/{effect['id']}")
    for key in ("trigger_detail", "save_check", "automatic_effect", "success_effect", "failure_effect",
                "automatic_hint", "success_hint", "failure_hint"):
        require(isinstance(effect[key], str) and 1 <= len(effect[key]) <= 2000,
                f"Invalid item effect text: {relative}/{item_id}/{effect['id']}")
    if effect["trigger"] == "rule":
        require(effect["trigger_detail"] != "none", f"Rule trigger needs detail: {relative}/{item_id}/{effect['id']}")
    if effect["resolution"] == "automatic":
        require(effect["save_check"] == "none" and effect["dc"] is None and
                effect["automatic_effect"] != "none" and effect["automatic_hint"] != "none" and
                all(effect[key] == "none" for key in ("success_effect", "failure_effect", "success_hint", "failure_hint")),
                f"Invalid automatic item effect: {relative}/{item_id}/{effect['id']}")
    else:
        require(effect["save_check"] != "none" and type(effect["dc"]) is int and 0 <= effect["dc"] <= 100000 and
                effect["automatic_effect"] == effect["automatic_hint"] == "none" and
                all(effect[key] != "none" for key in ("success_effect", "failure_effect", "success_hint", "failure_hint")),
                f"Invalid saving-throw item effect: {relative}/{item_id}/{effect['id']}")
    return effect


def identified_projection(item: dict[str, object], curse_status: str = "none") -> dict[str, object]:
    return {
        "id": item["id"], "name": item["name"], "identification": "identified",
        "enchanted": item["enchanted"], "cursed": item["cursed"], "curse_status": curse_status,
        "binding": item["binding"], "removal_rule": item["removal_rule"],
        "category": item["category"], "stackable": item["stackable"],
        "equippable": item["equippable"], "slot": item["slot"], "description": item["description"],
        "rules_effect": item["rules_effect"], "state_effect": item["state_effect"],
        "behavior_effect": item["behavior_effect"], "modifiers": item["modifiers"],
        "suggested_interaction": item["suggested_interaction"],
    }


def dm_private_sections(section: str, relative: str = "SAVE.md") -> dict[str, str]:
    headings = ("Item Truth Registry", "Item Effect Ledger", "Secret Facts", "Clocks", "NPC Intentions", "Plans")
    return section_bodies(section, headings, relative, level=3)


def parse_item_truth_registry(dm_private: str, relative: str = "SAVE.md") -> dict[str, dict[str, object]]:
    section = dm_private_sections(dm_private, relative)["Item Truth Registry"]
    if section == "none":
        return {}
    matches = list(re.finditer(r"(?m)^#### Item Truth ([a-z0-9-]+)$", section))
    require(matches and matches[0].start() == 0, f"Invalid Item Truth Registry: {relative}")
    result: dict[str, dict[str, object]] = {}
    fixed_fields = [
        "Item ID", "Name", "Enchanted", "Cursed", "Binding", "Removal mode", "Removal rule",
        "Removal check", "Removal DC", "Removal scope", "Category", "Stackable", "Equippable", "Slot",
        "Description", "Rules effect", "State effect", "Behavior effect", "Modifiers",
        "Suggested interaction", "Identification basis", "Base DC", "Knowledge status", "Effect roster", "Attempt history",
    ]
    attempt_pattern = re.compile(
        r"tx=([0-9]{8}); actor=(pc-[a-z0-9-]+); approach=([a-z0-9-]+); mode=(check|automatic); "
        r"check=([^;]+); modifier=([+-](?:0|[1-9][0-9]*)|none); dc=(0|[1-9][0-9]*|none); "
        r"resolution=(r-[1-9][0-9]*|none); roll=(roll-[1-9][0-9]*|none); "
        r"outcome=(success|failure); reroll-of=(none|[0-9]{8})"
    )
    for index, match in enumerate(matches):
        item_id = match.group(1)
        require(REWARD_ID.fullmatch(item_id) is not None and item_id not in result,
                f"Duplicate/invalid Item Truth ID: {relative}")
        end = matches[index + 1].start() if index + 1 < len(matches) else len(section)
        block = section[match.start():end].strip()
        keys = re.findall(r"(?m)^- ([^:\n]+):", block)
        effect_count = keys.count("Effect")
        attempt_count = keys.count("Attempt")
        require(keys == fixed_fields + ["Effect"] * effect_count + ["Attempt"] * attempt_count,
                f"Invalid Item Truth field order: {relative}/{item_id}")
        require(field(block, "Item ID", relative) == item_id and re.fullmatch(r"item-[0-9]{4,}", item_id) is not None,
                f"Item Truth needs a stable neutral ID: {relative}/{item_id}")
        enchanted, cursed = field(block, "Enchanted", relative), field(block, "Cursed", relative)
        binding, removal_mode = field(block, "Binding", relative), field(block, "Removal mode", relative)
        removal_rule, removal_check = field(block, "Removal rule", relative), field(block, "Removal check", relative)
        removal_dc_raw, removal_scope = field(block, "Removal DC", relative), field(block, "Removal scope", relative)
        category = field(block, "Category", relative)
        stackable, equippable, slot = (field(block, "Stackable", relative), field(block, "Equippable", relative),
                                         field(block, "Slot", relative))
        require(enchanted in {"yes", "no"} and cursed in {"yes", "no"} and category in ITEM_CATEGORIES,
                f"Invalid Item Truth identity: {relative}/{item_id}")
        require(binding in {"none", "equipped", "possessed"} and removal_mode in {"none", "automatic", "check"} and
                removal_scope in {"none", "actor", "item"}, f"Invalid Item Truth curse controls: {relative}/{item_id}")
        if cursed == "no":
            require(binding == removal_mode == removal_rule == removal_check == removal_dc_raw == removal_scope == "none",
                    f"Non-cursed Item Truth has curse controls: {relative}/{item_id}")
            removal_dc = None
        else:
            require(enchanted == "yes" and removal_mode in {"automatic", "check"} and removal_rule != "none" and
                    removal_scope in {"actor", "item"}, f"Cursed Item Truth lacks removal rule: {relative}/{item_id}")
            if removal_mode == "automatic":
                require(removal_check == removal_dc_raw == "none", f"Automatic curse removal has a check: {relative}/{item_id}")
                removal_dc = None
            else:
                require(removal_check != "none" and re.fullmatch(r"0|[1-9][0-9]*", removal_dc_raw) is not None,
                        f"Checked curse removal lacks check/DC: {relative}/{item_id}")
                removal_dc = canonical_number(removal_dc_raw, "Removal DC", relative, maximum=100000)
        require(stackable in {"yes", "no"} and equippable in {"yes", "no"} and slot in {*EQUIPMENT_SLOTS, "none"},
                f"Invalid Item Truth flags: {relative}/{item_id}")
        require((equippable == "yes") == (slot != "none") and not (stackable == "yes" and equippable == "yes"),
                f"Invalid Item Truth equipment shape: {relative}/{item_id}")
        modifiers = parse_modifiers(field(block, "Modifiers", relative), relative)
        require(modifiers is not None and (equippable == "yes" or not modifiers),
                f"Invalid Item Truth modifiers: {relative}/{item_id}")
        for key in ("Name", "Description", "Rules effect", "State effect", "Behavior effect",
                    "Suggested interaction", "Identification basis"):
            require(field(block, key, relative) not in {"not-set", UNKNOWN_ITEM_EFFECT},
                    f"Missing Item Truth {key}: {relative}/{item_id}")
        base_dc = canonical_number(field(block, "Base DC", relative), "Base DC", relative, maximum=100000)
        knowledge = field(block, "Knowledge status", relative)
        effect_roster = field(block, "Effect roster", relative)
        history = field(block, "Attempt history", relative)
        require(knowledge in {"identified", "unidentified"} and effect_roster in {"none", "listed"} and
                history in {"none", "listed"},
                f"Invalid Item Truth knowledge/history: {relative}/{item_id}")
        effects: dict[str, dict[str, object]] = {}
        for raw in re.findall(r"(?m)^- Effect: (.+)$", block):
            effect = parse_item_effect(raw, relative, item_id)
            require(effect["id"] not in effects, f"Duplicate item effect ID: {relative}/{item_id}/{effect['id']}")
            effects[str(effect["id"])] = effect
        require((effect_roster == "none") == (not effects), f"Item Truth effect roster mismatch: {relative}/{item_id}")
        require(cursed == "no" or any(effect["activates_curse"] for effect in effects.values()),
                f"Cursed Item Truth lacks activating effect: {relative}/{item_id}")
        require(cursed == "yes" or not any(effect["activates_curse"] for effect in effects.values()),
                f"Non-cursed Item Truth activates a curse: {relative}/{item_id}")
        attempts: list[dict[str, object]] = []
        for raw in re.findall(r"(?m)^- Attempt: (.+)$", block):
            parsed = attempt_pattern.fullmatch(raw)
            require(parsed is not None, f"Invalid identification attempt: {relative}/{item_id}")
            tx, actor, approach, mode, check, modifier_raw, dc_raw, resolution, roll, outcome, reroll_of = parsed.groups()
            if mode == "automatic":
                require(check == "none" and modifier_raw == dc_raw == resolution == roll == "none" and
                        outcome == "success" and reroll_of == "none", f"Invalid automatic identification: {relative}/{item_id}")
                modifier = dc = None
            else:
                require(check != "none" and modifier_raw != "none" and dc_raw != "none" and
                        resolution != "none" and roll != "none", f"Invalid checked identification: {relative}/{item_id}")
                modifier = signed_number(modifier_raw, "identification modifier", relative, maximum=1000)
                dc = canonical_number(dc_raw, "identification DC", relative, maximum=100000)
            attempts.append({"tx": tx, "actor": actor, "approach": approach, "mode": mode, "check": check,
                             "modifier": modifier, "dc": dc, "resolution": resolution, "roll": roll,
                             "outcome": outcome, "reroll_of": None if reroll_of == "none" else reroll_of})
        require((history == "none") == (not attempts), f"Item Truth attempt history mismatch: {relative}/{item_id}")
        seen_approaches: set[str] = set()
        seen_transactions: dict[str, dict[str, object]] = {}
        identified = False
        for attempt in attempts:
            require(not identified and attempt["tx"] not in seen_transactions,
                    f"Identification attempts continue after success or duplicate tx: {relative}/{item_id}")
            if attempt["reroll_of"] is None:
                require(attempt["approach"] not in seen_approaches,
                        f"Identification approach was repeated: {relative}/{item_id}")
                seen_approaches.add(str(attempt["approach"]))
            else:
                origin = seen_transactions.get(str(attempt["reroll_of"]))
                require(origin is not None and origin["outcome"] == "failure" and origin["approach"] == attempt["approach"] and
                        not any(item["reroll_of"] == attempt["reroll_of"] for item in attempts[:len(seen_transactions)]),
                        f"Invalid identification reroll history: {relative}/{item_id}")
            seen_transactions[str(attempt["tx"])] = attempt
            identified = attempt["outcome"] == "success"
        if attempts:
            require((knowledge == "identified") == identified,
                    f"Item Truth knowledge does not match attempts: {relative}/{item_id}")
        result[item_id] = {
            "id": item_id, "name": field(block, "Name", relative), "enchanted": enchanted, "cursed": cursed,
            "binding": binding, "removal_mode": removal_mode, "removal_rule": removal_rule,
            "removal_check": removal_check, "removal_dc": removal_dc, "removal_scope": removal_scope,
            "category": category, "stackable": stackable == "yes", "equippable": equippable == "yes", "slot": slot,
            "description": field(block, "Description", relative), "rules_effect": field(block, "Rules effect", relative),
            "state_effect": field(block, "State effect", relative), "behavior_effect": field(block, "Behavior effect", relative),
            "modifiers": modifiers, "suggested_interaction": field(block, "Suggested interaction", relative),
            "basis": field(block, "Identification basis", relative), "base_dc": base_dc,
            "knowledge": knowledge, "effects": effects, "attempts": attempts,
        }
    return result


def parse_reward_item_truths(section: str, relative: str) -> dict[str, dict[str, object]]:
    if section == "none":
        return {}
    wrapped = ("### Item Truth Registry\n\n" + section + "\n\n### Item Effect Ledger\n\nnone\n\n"
               "### Secret Facts\n\nnone\n\n### Clocks\n\nnone\n\n### NPC Intentions\n\nnone\n\n### Plans\n\nnone")
    truths = parse_item_truth_registry(wrapped, relative)
    require(all(not truth["attempts"] for truth in truths.values()),
            f"Reward item cannot include identification attempts: {relative}")
    return truths


def parse_item_effect_ledger(dm_private: str, relative: str = "SAVE.md") -> list[dict[str, object]]:
    section = dm_private_sections(dm_private, relative)["Item Effect Ledger"]
    if section == "none":
        return []
    events: list[dict[str, object]] = []
    pattern = re.compile(
        r"- Effect Event: tx=([0-9]{8}); op=(activate|trigger|end|cleanse); actor=(pc-[a-z0-9-]+); "
        r"item=([a-z0-9-]+); effect=([a-z0-9-]+); trigger=([a-z-]+); "
        r"outcome=(automatic|success|failure|active|ended|removed); "
        r"resolution=(r-[1-9][0-9]*|none); roll=(roll-[1-9][0-9]*|none)"
    )
    for line in section.splitlines():
        match = pattern.fullmatch(line)
        require(match is not None, f"Invalid Item Effect Ledger event: {relative}")
        tx, op, actor, item_id, effect_id, trigger, outcome, resolution, roll = match.groups()
        require(trigger in ITEM_EFFECT_TRIGGERS and REWARD_ID.fullmatch(item_id) is not None and
                REWARD_ID.fullmatch(effect_id) is not None, f"Invalid Item Effect Ledger values: {relative}")
        if op == "trigger":
            require(outcome in {"automatic", "success", "failure"} and
                    ((outcome == "automatic" and resolution == roll == "none") or
                     (outcome in {"success", "failure"} and resolution != "none" and roll != "none")),
                    f"Invalid triggered item effect audit: {relative}")
        elif op == "activate":
            require(outcome == "active", f"Invalid curse activation audit: {relative}")
        elif op == "end":
            require(outcome == "ended" and effect_id == "curse" and trigger == "rule",
                    f"Invalid curse end audit: {relative}")
        else:
            require(outcome == "removed" and effect_id == "curse" and trigger == "rule",
                    f"Invalid curse cleanse audit: {relative}")
        events.append({"tx": tx, "op": op, "actor": actor, "item": item_id, "effect": effect_id,
                       "trigger": trigger, "outcome": outcome, "resolution": resolution, "roll": roll})
    identities = [(event["tx"], event["op"], event["actor"], event["item"], event["effect"]) for event in events]
    require(len(identities) == len(set(identities)), f"Duplicate Item Effect Ledger event: {relative}")
    return events


def item_curse_status(item_id: str, actor: str, truth: dict[str, object],
                      events: list[dict[str, object]]) -> str:
    if truth["cursed"] == "no":
        return "none"
    if any(event["item"] == item_id and event["op"] == "cleanse" for event in events):
        return "removed"
    status = "latent"
    for event in events:
        if event["item"] == item_id and event["actor"] == actor and event["op"] in {"activate", "end"}:
            status = "active" if event["op"] == "activate" else "latent"
    return status


def currency_events(section: str, relative: str) -> tuple[int | None, list[tuple[str, str, int]]]:
    opening_value = field(section, "Opening GP", relative)
    opening = None if opening_value == "not-set" else canonical_number(opening_value, "Opening GP", relative, maximum=1_000_000_000)
    history = field(section, "Event history", relative)
    require(history in {"none", "listed"}, f"Invalid currency event history: {relative}")
    lines = re.findall(r"(?m)^- Event: (.+)$", section)
    require((history == "none") == (not lines), f"Currency event history mismatch: {relative}")
    events: list[tuple[str, str, int]] = []
    for line in lines:
        match = re.fullmatch(r"tx=([0-9]{8}); kind=([a-z-]+); gp=([+-](?:0|[1-9][0-9]*))", line)
        require(match is not None and match.group(2) in EVENT_KIND, f"Invalid currency event: {relative}")
        amount = int(match.group(3))
        require(abs(amount) <= 1_000_000_000, f"Excessive currency event: {relative}")
        events.append((match.group(1), match.group(2), amount))
    require(len({(item[0], item[1]) for item in events}) == len(events), f"Duplicate currency event: {relative}")
    return opening, events


def reward_grants(section: str, participants: list[str], relative: str) -> dict[tuple[str, str], dict[str, object]]:
    grants: dict[tuple[str, str], dict[str, object]] = {}
    for raw in re.findall(r"(?m)^- Grant: (.+)$", section):
        match = re.fullmatch(r"(success|failure|abandon) \| (pc-[a-z0-9-]+) \| gp=(0|[1-9][0-9]*) \| xp=(0|[1-9][0-9]*) \| items=([a-z0-9,:-]+) \| markers=([a-z0-9,-]+)", raw)
        require(match is not None, f"Invalid structured grant: {relative}")
        outcome, character_id, gold, xp, items, markers = match.groups()
        require(character_id in participants and (outcome, character_id) not in grants, f"Duplicate/unknown reward recipient: {relative}")
        grants[(outcome, character_id)] = {
            "gp": canonical_number(gold, "Reward GP", relative, maximum=1_000_000_000),
            "xp": canonical_number(xp, "Reward XP", relative, maximum=1_000_000_000),
            "items": item_grants(items, relative), "markers": id_list(markers, relative),
        }
    require(set(grants) == {(outcome, participant) for outcome in ("success", "failure", "abandon")
                            for participant in participants}, f"Incomplete structured reward roster: {relative}")
    return grants


def _safe_path(root: Path, relative: str, *, directory: bool = False, allow_missing: bool = False) -> Path:
    parts = relative.split("/")
    require(all(part and part not in {".", ".."} and "\\" not in part and ":" not in part
                and part == part.rstrip(" .") for part in parts), f"Unsafe path: {relative}")
    current = root
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            require(allow_missing, f"Missing {'directory' if directory else 'file'}: {relative}")
            continue
        require(not stat.S_ISLNK(info.st_mode), f"Symlink is forbidden: {relative}")
        require(not getattr(info, "st_file_attributes", 0) & REPARSE, f"Reparse point is forbidden: {relative}")
        if index < len(parts) - 1 or directory:
            require(stat.S_ISDIR(info.st_mode), f"Missing directory: {relative}")
        else:
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"Unsafe file: {relative}")
    return current


_UNSAFE_TEXT = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069\u200b-\u200d\ufeff]")


def _read(root: Path, relative: str, overrides: dict[str, bytes], *, required: bool = True) -> bytes | None:
    if relative in overrides:
        _safe_path(root, relative, allow_missing=True)
        data = overrides[relative]
    else:
        path = _safe_path(root, relative, allow_missing=not required)
        if not path.is_file():
            return None
        data = read_bounded(path, MAX_TEXT_BYTES)
    require(0 < len(data) <= MAX_TEXT_BYTES, f"Empty or oversized document: {relative}")
    require(not data.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM is forbidden: {relative}")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValidationError(f"Invalid UTF-8: {relative}") from error
    require(_UNSAFE_TEXT.search(text) is None, f"Unsafe control/invisible character: {relative}")
    return data


def _text(root: Path, relative: str, overrides: dict[str, bytes], *, required: bool = True) -> str | None:
    data = _read(root, relative, overrides, required=required)
    return data.decode("utf-8") if data is not None else None


def parse_campaign(text: str) -> tuple[dict[str, str], int]:
    """Read the revision only from Metadata, including when checking historical bytes."""
    sections = _sections(text, "Campaign", CAMPAIGN_SECTIONS, "CAMPAIGN.md")
    key = "Configuration revision"
    revision = canonical_number(field(sections["Metadata"], key, "CAMPAIGN.md"), key, "CAMPAIGN.md")
    return sections, revision


def _check_roll_authority(campaign: dict[str, str], *, writing_settings: bool) -> None:
    method = field(campaign["Character Creation"], "Ability score method", "CAMPAIGN.md").casefold()
    # Older unfinished setups could defer authority for shorthand. Keep them
    # readable, but check the entire choice on every proposed configuration.
    explicit = any(token in method for token in ("roll", "брос", "куб"))
    if explicit or (writing_settings and re.search(
            r"\b(?:(?:[0-9]+\s*[xх×]\s*)?(?:[0-9]+\s*[dдк]\s*[0-9]+|[dдк][0-9]+)"
            r"|random\b|случайн\w*)", method)):
        require(field(campaign["Roll Policy"], "Roll authority", "CAMPAIGN.md") != "not-set",
                "Random abilities need roll authority before creation")


def _validate_source(root: Path, campaign: dict[str, str], turn: bool) -> None:
    section = campaign["Rules Baseline"]
    access = field(section, "Baseline reference access", "CAMPAIGN.md")
    digest = field(section, "Baseline reference SHA-256", "CAMPAIGN.md")
    if access == "not-set":
        require(digest == "not-set", "Unset source must have unset digest")
        return
    if access == "model-knowledge-only (degraded)":
        require(digest == "not-applicable", "Degraded source digest must be not-applicable")
        return
    if access.startswith("local: references/"):
        relative = access.removeprefix("local: ")
        require(DIGEST.fullmatch(digest) is not None, "Local reference needs SHA-256")
        path = _safe_path(root, relative)
        require(0 < path.stat().st_size <= 256 * 1024 * 1024, "Local reference has invalid size")
        if not turn:
            require(hashlib.sha256(path.read_bytes()).hexdigest() == digest, "Local reference SHA-256 mismatch")
        return
    if access.startswith("remote: "):
        url = access.removeprefix("remote: ")
        parsed = urlsplit(url)
        require(parsed.scheme == "https" and parsed.hostname is not None and parsed.port in {None, 443}, "Unsafe source URL")
        require(parsed.username is None and parsed.password is None and "\\" not in url, "Unsafe source URL")
        hostname = parsed.hostname.rstrip(".").lower()
        require(not hostname.endswith((".local", ".internal", ".localhost")) and hostname != "localhost", "Local host forbidden")
        try:
            ip = ipaddress.ip_address(hostname)
        except ValueError:
            require("." in hostname and re.fullmatch(r"[a-z0-9.-]+", hostname) is not None, "Invalid source hostname")
        else:
            require(ip.is_global, "Private IP source forbidden")
        require(digest == "remote-unpinned", "Remote source digest must be remote-unpinned")
        return
    raise ValidationError("Invalid baseline reference access. Use 'local: references/<file>', "
                          "'remote: https://<host>/<path>' or 'model-knowledge-only (degraded)'")


def _validate_character(text: str, character_id: str, campaign_id: str, revision: int,
                        item_truths: dict[str, dict[str, object]],
                        item_effect_events: list[dict[str, object]]) -> dict[str, object]:
    relative = f"characters/{character_id}.md"
    sections = _sections(text, f"Character {character_id}", CHARACTER_SECTIONS, relative)
    metadata = sections["Metadata"]
    require(field(metadata, "Format version", relative) == str(FORMAT_VERSION), f"Invalid character format: {relative}")
    require(field(metadata, "Campaign ID", relative) == campaign_id, f"Character Campaign ID mismatch: {relative}")
    require(field(metadata, "Character ID", relative) == character_id, f"Character ID mismatch: {relative}")
    require(canonical_number(field(metadata, "Character revision", relative), "Character revision", relative) == revision,
            f"Character revision mismatch: {relative}")
    timestamp(field(metadata, "Updated at", relative), "Updated at", relative)
    status = field(metadata, "Character status", relative)
    require(status in {"creating", "ready", "dead", "retired"}, f"Invalid character status: {relative}")
    identity = sections["Identity"]
    controller = field(identity, "Controller", relative)
    name = field(identity, "Name", relative)
    xp_value = field(identity, "XP", relative)
    xp = None if xp_value in {"not-set", "not-applicable"} else canonical_number(xp_value, "XP", relative, maximum=1_000_000_000)
    level_match = re.search(r"(?:^|\s)([1-9][0-9]*)$", field(identity, "Class and level", relative))
    level = int(level_match.group(1)) if level_match else None
    abilities = sections["Abilities and Proficiencies"]
    combat = sections["Combat"]
    items = parse_items(sections["Inventory"], relative)
    equipment = parse_equipment(sections["Equipment"], items, relative)
    item_events = inventory_events(sections["Inventory Events"], relative)
    modifier_totals = {key: 0 for key in MODIFIER_KEYS}
    for item_id in equipment:
        modifiers = items[item_id]["modifiers"]
        if modifiers is None:
            require(item_id in item_truths and item_truths[item_id]["knowledge"] == "unidentified",
                    f"Equipped unidentified item lacks Item Truth: {relative}/{item_id}")
            modifiers = item_truths[item_id]["modifiers"]
        for key, amount in modifiers.items():
            modifier_totals[key] += amount
    base_values: dict[str, int] = {}
    if status != "creating":
        require(controller != "not-set" and name != "not-set" and level is not None and level <= 20,
                f"Incomplete ready character identity: {relative}")
        for key in ("Ancestry/species", "Background"):
            require(field(identity, key, relative) != "not-set", f"Missing {key}: {relative}")
        base_section = sections["Base Statistics"]
        for key, modifier_key in zip(("Strength", "Dexterity", "Constitution", "Intelligence", "Wisdom", "Charisma"),
                                     MODIFIER_KEYS[:6]):
            base = canonical_number(field(base_section, f"Base {key}", relative), f"Base {key}", relative, maximum=30)
            score = canonical_number(field(abilities, key, relative), key, relative, maximum=30)
            require(1 <= base <= 30 and score == base + modifier_totals[modifier_key] and 1 <= score <= 30,
                    f"Equipment-adjusted ability mismatch {key}: {relative}")
            base_values[modifier_key] = base
        bonus = canonical_number(field(abilities, "Proficiency bonus", relative), "Proficiency bonus", relative, maximum=9)
        require(2 <= bonus <= 9, f"Invalid proficiency bonus: {relative}")
        canonical_number(field(abilities, "Passive Perception", relative), "Passive Perception", relative, maximum=50)
        for key in ("Saving throws", "Skills", "Languages", "Other proficiencies"):
            require(field(abilities, key, relative) != "not-set", f"Missing {key}: {relative}")
        base_ac = canonical_number(field(base_section, "Base AC", relative), "Base AC", relative, maximum=1_000_000)
        base_initiative_raw = field(base_section, "Base initiative modifier", relative)
        require(re.fullmatch(r"[+-]?(?:0|[1-9][0-9]*)", base_initiative_raw) is not None,
                f"Invalid Base initiative modifier: {relative}")
        base_initiative = int(base_initiative_raw)
        base_speed = canonical_number(field(base_section, "Base speed", relative), "Base speed", relative, maximum=10000)
        rules_max_hp = canonical_number(field(base_section, "Rules max HP", relative), "Rules max HP", relative, maximum=1_000_000)
        player_hp_bonus = canonical_number(field(base_section, "Player character HP bonus", relative),
                                           "Player character HP bonus", relative, maximum=40)
        base_max_hp = canonical_number(field(base_section, "Base max HP", relative), "Base max HP", relative, maximum=1_000_000)
        require(rules_max_hp >= 1 and player_hp_bonus == PLAYER_CHARACTER_HP_BONUS_PER_LEVEL * level,
                f"Invalid player character HP bonus: {relative}")
        require(base_max_hp == rules_max_hp + player_hp_bonus,
                f"Base max HP does not include exact player bonus: {relative}")
        base_values.update({"ac": base_ac, "initiative": base_initiative, "speed": base_speed, "max-hp": base_max_hp})
    hp = field(combat, "HP (current / max)", relative)
    hp_match = re.fullmatch(r"(0|[1-9][0-9]*) / ([1-9][0-9]*)", hp)
    if status != "creating":
        require(hp_match is not None, f"Invalid HP: {relative}")
        require(int(hp_match.group(1)) <= int(hp_match.group(2)), f"HP exceeds maximum: {relative}")
        require(status != "dead" or int(hp_match.group(1)) == 0, f"Dead character has HP: {relative}")
        ac = canonical_number(field(combat, "AC", relative), "AC", relative, maximum=1_000_000)
        for key in ("Temporary HP", "Exhaustion"):
            canonical_number(field(combat, key, relative), key, relative, maximum=1_000_000)
        initiative_raw = field(combat, "Initiative modifier", relative)
        require(re.fullmatch(r"[+-]?(0|[1-9][0-9]*)", initiative_raw) is not None,
                f"Invalid initiative modifier: {relative}")
        speed = canonical_number(field(combat, "Speed", relative), "Speed", relative, maximum=10000)
        require(ac == base_values["ac"] + modifier_totals["ac"] and
                int(initiative_raw) == base_values["initiative"] + modifier_totals["initiative"] and
                speed == base_values["speed"] + modifier_totals["speed"] and
                int(hp_match.group(2)) == base_values["max-hp"] + modifier_totals["max-hp"],
                f"Equipment-adjusted combat state mismatch: {relative}")
        dice = re.fullmatch(r"(0|[1-9][0-9]*) / ([1-9][0-9]*)d(4|6|8|10|12)",
                            field(combat, "Hit Dice (current / max)", relative))
        require(dice is not None and canonical_number(dice[1], "Hit Dice", relative) <=
                canonical_number(dice[2], "Maximum Hit Dice", relative), f"Invalid Hit Dice: {relative}")
    currency = sections["Currency"]
    gold = 0
    if currency != "none":
        order = ("CP", "SP", "EP", "GP", "PP")
        found: list[str] = []
        for line in currency.splitlines():
            match = re.fullmatch(r"- (CP|SP|EP|GP|PP): (0|[1-9][0-9]*)", line)
            require(match is not None, f"Invalid currency: {relative}")
            found.append(match.group(1))
            canonical_number(match.group(2), "Currency", relative, maximum=1_000_000_000)
            if match.group(1) == "GP":
                gold = int(match.group(2))
        require(len(found) == len(set(found)) and found == sorted(found, key=order.index), f"Currency order/duplicate: {relative}")
    opening_gp, events = currency_events(sections["Currency Events"], relative)
    awards: dict[str, dict[str, object]] = {}
    if sections["Awards"] != "none":
        for award_line in sections["Awards"].splitlines():
            match = re.fullmatch(r"- Award: adventure=([0-9]{4}); result=(success|failure|abandon); gp=(0|[1-9][0-9]*); xp=(0|[1-9][0-9]*); items=([a-z0-9,:-]+); markers=([a-z0-9,-]+)", award_line)
            require(match is not None, f"Invalid award event: {relative}")
            adventure, result, award_gp, award_xp, award_items, markers = match.groups()
            require(adventure not in awards, f"Duplicate adventure award: {relative}")
            awards[adventure] = {"result": result, "gp": int(award_gp), "xp": int(award_xp),
                                 "items": item_grants(award_items, relative), "markers": id_list(markers, relative)}
    if status != "creating":
        for section_name in ("Goals", "Abilities and Proficiencies", "Actions and Attacks", "Spells"):
            require("not-set" not in sections[section_name], f"Incomplete {section_name}: {relative}")
        for key in ("CP", "SP", "EP", "GP", "PP"):
            require(re.search(rf"(?m)^- {key}: (0|[1-9][0-9]*)$", currency) is not None,
                    f"Missing currency {key}: {relative}")
        require(opening_gp is not None and opening_gp + sum(item[2] for item in events) == gold,
                f"Currency event balance mismatch: {relative}")
        require(xp_value != "not-set", f"XP method unresolved: {relative}")
    return {"id": character_id, "status": status, "name": name, "controller": controller,
            "level": level, "gp": gold, "xp": xp, "opening_gp": opening_gp,
            "currency_events": events, "awards": awards, "items": items, "equipment": equipment,
            "reward_markers": set(reward_markers(sections["Features"])),
            "inventory_events": item_events, "base_values": base_values}


def _validate_lore(text: str, campaign_id: str) -> None:
    sections = _sections(text, "Lore", LORE_SECTIONS, "LORE.md")
    metadata = sections["Metadata"]
    require(field(metadata, "Format version", "LORE.md") == str(FORMAT_VERSION), "Invalid lore format")
    require(field(metadata, "Campaign ID", "LORE.md") == campaign_id, "Lore Campaign ID mismatch")
    require(field(metadata, "Document status", "LORE.md") == "ready", "Lore not approved")
    require(canonical_number(field(metadata, "Lore revision", "LORE.md"), "Lore revision", "LORE.md") > 0, "Lore revision must be positive")
    timestamp(field(metadata, "Updated at", "LORE.md"), "Updated at", "LORE.md")
    for name in LORE_SECTIONS[1:]:
        require(sections[name] not in {"", "not-set"}, f"Missing lore {name}")


def _validate_story(text: str, campaign_id: str) -> None:
    sections = _sections(text, "Campaign Story", STORY_SECTIONS, "CAMPAIGN_STORY.md")
    metadata = sections["Metadata"]
    require(field(metadata, "Format version", "CAMPAIGN_STORY.md") == str(FORMAT_VERSION), "Invalid story format")
    require(field(metadata, "Campaign ID", "CAMPAIGN_STORY.md") == campaign_id, "Story Campaign ID mismatch")
    require(field(metadata, "Document status", "CAMPAIGN_STORY.md") == "ready", "Story not approved")
    require(canonical_number(field(metadata, "Story revision", "CAMPAIGN_STORY.md"), "Story revision", "CAMPAIGN_STORY.md") > 0, "Story revision must be positive")
    timestamp(field(metadata, "Updated at", "CAMPAIGN_STORY.md"), "Updated at", "CAMPAIGN_STORY.md")
    start = canonical_number(field(metadata, "Starting level", "CAMPAIGN_STORY.md"), "Starting level", "CAMPAIGN_STORY.md", maximum=20)
    target = canonical_number(field(metadata, "Target ending level", "CAMPAIGN_STORY.md"), "Target ending level", "CAMPAIGN_STORY.md", maximum=20)
    require(1 <= start <= target, "Invalid story level progression")
    count = canonical_number(field(metadata, "Planned adventures", "CAMPAIGN_STORY.md"), "Planned adventures", "CAMPAIGN_STORY.md", maximum=10)
    require(5 <= count <= 10, "Campaign needs 5-10 planned adventures")
    beats = re.findall(r"(?m)^- Beat: (.+)$", sections["Flexible Beats"])
    require(len(beats) == count and all(beat != "not-set" for beat in beats), "Story beat count mismatch")
    for name in ("Player Introduction", "Campaign Goal", "Possible Endings"):
        require(sections[name] not in {"", "not-set"}, f"Missing story {name}")


def _validate_adventure(text: str, adventure_id: str, campaign_id: str,
                        characters: dict[str, dict[str, object]], save_revision: int, *,
                        in_progress: bool = False) -> dict[str, object]:
    relative = f"adventures/{adventure_id}.md"
    sections = _sections(text, f"Adventure {adventure_id}", ADVENTURE_SECTIONS, relative)
    metadata = sections["Metadata"]
    require(field(metadata, "Format version", relative) == str(FORMAT_VERSION), f"Invalid adventure format: {relative}")
    require(field(metadata, "Campaign ID", relative) == campaign_id, f"Adventure Campaign ID mismatch: {relative}")
    require(field(metadata, "Adventure ID", relative) == adventure_id, f"Adventure ID mismatch: {relative}")
    require(field(metadata, "Document status", relative) == "ready", f"Adventure not approved: {relative}")
    require(canonical_number(field(metadata, "Adventure revision", relative), "Adventure revision", relative) > 0, f"Adventure revision must be positive: {relative}")
    timestamp(field(metadata, "Updated at", relative), "Updated at", relative)
    participants = [item.strip() for item in field(metadata, "Participants", relative).split(",")]
    require(participants and len(participants) == len(set(participants)), f"Invalid participants: {relative}")
    # A confirmed death does not rewrite the approved participants or their Grants.
    eligible = {"ready", "dead"} if in_progress else {"ready"}
    require(all(item in characters and characters[item]["status"] in eligible for item in participants),
            f"Unknown participant or ineligible status: {relative}")
    levels = field(metadata, "Participant levels at draft", relative)
    level_entries = re.findall(r"(pc-[a-z0-9-]+)=([1-9][0-9]*)", levels)
    require(", ".join(f"{item}={number}" for item, number in level_entries) == levels,
            f"Invalid participant levels: {relative}")
    require([item for item, _number in level_entries] == participants, f"Participant level roster mismatch: {relative}")
    for name in ("Player Introduction", "Objective and Pressure", "Closure", "Rewards", "Reward Items",
                 "Reward Item Truths", "DM Scenario"):
        require(sections[name] not in {"", "not-set"}, f"Missing adventure {name}: {relative}")
    for key in ("Objective", "Pressure", "Difficulty rationale"):
        require(field(sections["Objective and Pressure"], key, relative) != "not-set", f"Missing {key}: {relative}")
    for key in ("Success", "Failure", "Abandon"):
        require(field(sections["Closure"], key, relative) != "not-set", f"Missing closure {key}: {relative}")
        reward = field(sections["Rewards"], key, relative)
        entries = [entry.strip() for entry in reward.split(";")]
        pairs = [entry.split("=", 1) for entry in entries]
        require(all(len(pair) == 2 and pair[1].strip() not in {"", "not-set"} for pair in pairs) and
                [pair[0].strip() for pair in pairs] == participants,
                f"Missing/order-mismatched per-character reward {key}: {relative}")
    grants = reward_grants(sections["Rewards"], participants, relative)
    reward_items = parse_items(sections["Reward Items"], relative, reward=True)
    reward_truths = parse_reward_item_truths(sections["Reward Item Truths"], relative)
    granted_item_ids = {item_id for grant in grants.values() for item_id in grant["items"]}
    require(set(reward_items) == granted_item_ids, f"Reward item definitions do not match grants: {relative}")
    require(set(reward_truths) <= set(reward_items), f"Reward Item Truth lacks a reward definition: {relative}")
    for item_id, item in reward_items.items():
        truth = reward_truths.get(item_id)
        if item["identification"] == "unidentified":
            require(truth is not None and truth["knowledge"] == "unidentified",
                    f"Unidentified reward lacks Item Truth: {relative}/{item_id}")
        if item["enchanted"] == "yes" or item["cursed"] == "yes":
            require(truth is not None, f"Magical/cursed reward lacks Item Truth: {relative}/{item_id}")
        if truth is not None:
            require(all(item[key] == truth[key] for key in ("id", "category", "stackable", "equippable", "slot")),
                    f"Reward Item Truth physical mismatch: {relative}/{item_id}")
            if item["identification"] == "identified":
                initial_status = "latent" if truth["cursed"] == "yes" else "none"
                require(truth["knowledge"] == "identified" and item_definition(item) == identified_projection(truth, initial_status),
                        f"Identified reward differs from Item Truth: {relative}/{item_id}")
    # Outcomes are mutually exclusive, but all Grants for a given outcome apply together.
    owned = {item_id: item for character in characters.values()
             for item_id, item in character["items"].items()}
    for outcome in ("success", "failure", "abandon"):
        allocated = set()
        for actor in participants:
            for item_id, quantity in grants[outcome, actor]["items"].items():
                if reward_items[item_id]["stackable"]:
                    require(item_id not in owned or owned[item_id]["stackable"],
                            f"Reward conflicts with existing unique item: {relative}/{item_id}")
                    continue
                require(quantity == 1, f"Unique reward item quantity must be one: {relative}/{item_id}")
                require(item_id not in owned and item_id not in allocated,
                        f"Unique reward item already owned or allocated: {relative}/{outcome}/{item_id}")
                allocated.add(item_id)
    drafted_at = canonical_number(field(metadata, "Save revision at draft", relative), "Save revision at draft", relative)
    require(drafted_at <= save_revision, f"Adventure draft is newer than state: {relative}")
    return {"id": adventure_id, "participants": participants, "levels": {item: int(number) for item, number in level_entries},
            "grants": grants, "reward_items": reward_items, "reward_truths": reward_truths}


def _validate_scenes(section: str, characters: dict[str, dict[str, object]], stage: str) -> None:
    focus = field(section, "Focus scene", "SAVE.md")
    scenes = list(re.finditer(r"(?m)^### Scene ([a-z0-9-]+)$", section))
    scene_headers = [m[1] for m in scenes]
    require(1 <= len(scene_headers) <= 24 and len(scene_headers) == len(set(scene_headers)), "Invalid scene roster")
    require(focus in scene_headers, "Focus scene is missing")
    memberships: list[str] = []
    for index, marker in enumerate(scenes):
        end = scenes[index + 1].start() if index + 1 < len(scenes) else len(section)
        block = section[marker.end():end]
        pc_value = field(block, "Player characters", "SAVE.md")
        if pc_value != "none":
            members = [item.strip() for item in pc_value.split(",")]
            require(all(member in characters for member in members), "Scene references unknown character")
            memberships.extend(members)
        for key in ("Location", "Situation", "Visible entities", "Immediate dangers"):
            field(block, key, "SAVE.md")
        recent_context = field(block, "Recent context", "SAVE.md")
        require(len(recent_context) <= RECENT_CONTEXT_MAX_CHARS,
                f"Recent context exceeds {RECENT_CONTEXT_MAX_CHARS} characters: SAVE.md")
    require(len(memberships) == len(set(memberships)), "Character appears in multiple scenes")
    if stage in {"playable", "playing", "between-adventures", "complete"}:
        required = {key for key, value in characters.items() if value["status"] in {"ready", "dead"}}
        require(set(memberships) == required, "Ready/dead characters must each have one scene")


def _check_unfinished_transactions(root: Path) -> None:
    candidate = unfinished_transaction(root)
    require(candidate is None, f"Unfinished transaction: {candidate}")


def _linked_document(root: Path, relative: str, overlay: dict[str, bytes], metadata: str,
                     revision_key: str, digest_key: str) -> str | None:
    revision = canonical_number(field(metadata, revision_key, "SAVE.md"), revision_key, "SAVE.md")
    expected_hash = field(metadata, digest_key, "SAVE.md")
    data = _read(root, relative, overlay, required=False)
    if data is None:
        require(revision == 0 and expected_hash == "none", f"Missing linked document metadata mismatch: {relative}")
        return None
    require(revision > 0 and DIGEST.fullmatch(expected_hash) is not None, f"Missing linked revision/hash: {relative}")
    require(hashlib.sha256(data).hexdigest() == expected_hash, f"Linked SHA-256 mismatch: {relative}")
    revision_match = re.search(rf"(?m)^- {re.escape(revision_key)}: (0|[1-9][0-9]*)$", data.decode("utf-8"))
    require(revision_match is not None and int(revision_match.group(1)) == revision, f"Linked revision mismatch: {relative}")
    return data.decode("utf-8")


def _load_roster(root, overlay, save, save_rev, campaign_id, item_truths, item_effect_events) -> dict:
    roster_section = save["Player Characters"]
    characters: dict[str, dict[str, object]] = {}
    if roster_section != "none":
        lines = roster_section.splitlines()
        # Retired sheets remain linked for award and inventory history. Only the
        # current party is bounded by the configured size; SAVE itself is size limited.
        require(bool(lines), "Invalid character count")
        for line in lines:
            match = re.fullmatch(r"- Character: (pc-[a-z0-9-]+) \| revision: (0|[1-9][0-9]*) \| sha256: ([0-9a-f]{64})", line)
            require(match is not None, "Invalid character roster line")
            character_id, revision_text, expected_hash = match.groups()
            require(CHARACTER_ID.fullmatch(character_id) is not None and character_id not in characters, "Invalid/duplicate Character ID")
            revision = canonical_number(revision_text, "Character revision", "SAVE.md")
            require(revision <= save_rev, "Character revision exceeds Save revision")
            relative = f"characters/{character_id}.md"
            data = _read(root, relative, overlay)
            assert data is not None
            require(hashlib.sha256(data).hexdigest() == expected_hash, f"Character SHA-256 mismatch: {character_id}")
            characters[character_id] = _validate_character(data.decode("utf-8"), character_id, campaign_id, revision,
                                                           item_truths, item_effect_events)
    return characters


def reward_markers(features: str) -> list[str]:
    return re.findall(r"(?m)^- Reward marker ID: ([a-z0-9-]+)$", features)


def check_reward_truth(item_id: str, existing: dict, reward: dict) -> None:
    require(item_truth_definition(existing) == item_truth_definition(reward) and
            existing["knowledge"] == reward["knowledge"],
            f"Adventure reward conflicts with registered Item Truth: {item_id}")


def _preflight_rewards(adventure, characters, item_truths, item_effect_events) -> None:
    """Test each possible payout independently before play starts."""
    for outcome in ("success", "failure", "abandon"):
        inventories = {}
        truths = dict(item_truths)
        for actor in adventure["participants"]:
            sheet = characters[actor]
            grant = adventure["grants"][outcome, actor]
            label = f"{adventure['id']}/{outcome}/{actor}"
            require(sheet["xp"] is not None or grant["xp"] == 0, f"Milestone character cannot receive XP: {label}")
            require((sheet["xp"] or 0) + grant["xp"] <= 1_000_000_000, f"XP reward exceeds limit: {label}")
            require(sheet["gp"] + grant["gp"] <= 1_000_000_000, f"GP reward exceeds limit: {label}")
            require(sheet["reward_markers"].isdisjoint(grant["markers"]), f"Duplicate reward marker: {label}")
            if not grant["items"]:
                continue
            items = inventories[actor] = dict(sheet["items"])
            for item_id, quantity in grant["items"].items():
                reward = adventure["reward_items"][item_id]
                if item_id in adventure["reward_truths"]:
                    truth = adventure["reward_truths"][item_id]
                    if item_id in truths:
                        check_reward_truth(item_id, truths[item_id], truth)
                    else:
                        truths[item_id] = truth
                if item_id in items:
                    require(item_definition(items[item_id]) == reward, f"Reward stack mismatch: {label}/{item_id}")
                    quantity += items[item_id]["quantity"]
                require(quantity <= 1_000_000_000, f"Reward stack exceeds limit: {label}/{item_id}")
                items[item_id] = {**reward, "quantity": quantity}
        if inventories:
            projected = {actor: {"items": inventories.get(actor, sheet["items"])} for actor, sheet in characters.items()}
            _validate_inventory_state(projected, truths, item_effect_events)


def _validate_inventory_state(characters, item_truths, item_effect_events) -> None:
    item_catalog: dict[str, dict[str, object]] = {}
    unique_item_owners: dict[str, str] = {}
    trigger_counts: dict[tuple[str, str], int] = {}
    actor_trigger_counts: dict[tuple[str, str, str], int] = {}
    for event in item_effect_events:
        item_id, effect_id, actor = str(event["item"]), str(event["effect"]), str(event["actor"])
        require(item_id in item_truths and actor in characters, f"Item Effect Ledger references unknown state: {item_id}/{actor}")
        truth = item_truths[item_id]
        if event["op"] == "trigger":
            require(effect_id in truth["effects"], f"Item Effect Ledger references unknown effect: {item_id}/{effect_id}")
            effect = truth["effects"][effect_id]
            require(event["trigger"] == effect["trigger"], f"Item Effect Ledger trigger mismatch: {item_id}/{effect_id}")
            trigger_counts[(item_id, effect_id)] = trigger_counts.get((item_id, effect_id), 0) + 1
            actor_key = (item_id, effect_id, actor)
            actor_trigger_counts[actor_key] = actor_trigger_counts.get(actor_key, 0) + 1
            require(effect["frequency"] != "once" or trigger_counts[(item_id, effect_id)] == 1,
                    f"One-time item effect repeated: {item_id}/{effect_id}")
            require(effect["frequency"] != "once-per-actor" or actor_trigger_counts[actor_key] == 1,
                    f"Per-actor item effect repeated: {item_id}/{effect_id}/{actor}")
        elif event["op"] == "activate":
            require(effect_id in truth["effects"] and truth["effects"][effect_id]["activates_curse"] and
                    any(candidate["tx"] == event["tx"] and candidate["op"] == "trigger" and
                        candidate["actor"] == actor and candidate["item"] == item_id and candidate["effect"] == effect_id
                        for candidate in item_effect_events),
                    f"Curse activation lacks its triggering effect: {item_id}/{effect_id}")
        else:
            require(truth["cursed"] == "yes", f"Curse removal event targets a non-cursed item: {item_id}")
    for character_id, character in characters.items():
        for item_id, item in character["items"].items():
            definition = catalog_definition(item) if item_id in item_truths else item_definition(item)
            if item_id in item_catalog:
                require(item_catalog[item_id] == definition, f"Item definition mismatch across characters: {item_id}")
            else:
                item_catalog[item_id] = definition
            if not item["stackable"]:
                require(item_id not in unique_item_owners, f"Unique item has multiple owners: {item_id}")
                unique_item_owners[item_id] = character_id
            truth = item_truths.get(item_id)
            if truth is None:
                require(item["identification"] == "identified",
                        f"Unidentified item lacks Item Truth: {item_id}")
                continue
            require(all(item[key] == truth[key] for key in ("id", "category", "stackable", "equippable", "slot")),
                    f"Item Truth physical definition mismatch: {item_id}")
            if item["identification"] == "unidentified":
                require(truth["knowledge"] == "unidentified" and item["modifiers"] is None and
                        all(item[key] == UNKNOWN_ITEM_EFFECT for key in ("rules_effect", "state_effect", "behavior_effect")),
                        f"Unidentified item leaks or contradicts Item Truth: {item_id}")
                if item["enchanted"] != "unknown":
                    require(item["enchanted"] == truth["enchanted"],
                            f"Observed enchantment contradicts Item Truth: {item_id}")
            else:
                curse_status = item_curse_status(item_id, character_id, truth, item_effect_events)
                require(truth["knowledge"] == "identified" and item_definition(item) == identified_projection(truth, curse_status),
                        f"Identified item differs from Item Truth: {item_id}")


def _completed_adventures(root, overlay, save, save_rev, turn, characters, active, candidate) -> set[str]:
    ledger = save["Adventure Ledger"]
    completed: set[str] = set()
    previous_revision = 0
    recipients = {actor: set() for actor in characters}
    if ledger != "none":
        for line in ledger.splitlines():
            match = re.fullmatch(r"- Adventure: ([0-9]{4}) \| result: (success|failure|abandon) \| reward: granted \| save-revision: ([1-9][0-9]*) \| sha256: ([0-9a-f]{64})", line)
            require(match is not None, "Invalid adventure ledger line")
            adventure_id = match.group(1)
            require(adventure_id not in completed, "Duplicate adventure reward")
            revision = canonical_number(match[3], "Adventure ledger revision", "SAVE.md")
            require(adventure_id == f"{len(completed) + 1:04d}" and previous_revision < revision <= save_rev,
                    "Nonsequential or future adventure reward")
            previous_revision = revision
            if not turn:
                previous = _read(root, f"adventures/{adventure_id}.md", overlay)
                assert previous is not None
                require(hashlib.sha256(previous).hexdigest() == match.group(4), "Completed adventure hash mismatch")
                previous_sections = _sections(previous.decode("utf-8"), f"Adventure {adventure_id}",
                                              ADVENTURE_SECTIONS, f"adventures/{adventure_id}.md")
                previous_participants = [item.strip() for item in field(previous_sections["Metadata"], "Participants",
                                               f"adventures/{adventure_id}.md").split(",")]
                previous_grants = reward_grants(previous_sections["Rewards"], previous_participants,
                                                f"adventures/{adventure_id}.md")
                for character_id in previous_participants:
                    require(character_id in characters and characters[character_id]["awards"].get(adventure_id) ==
                            {"result": match.group(2), **previous_grants[(match.group(2), character_id)]},
                            f"Completed adventure award missing/mismatched: {adventure_id}/{character_id}")
                    recipients[character_id].add(adventure_id)
            completed.add(adventure_id)
        require(active not in completed and candidate not in completed, "Closed adventure cannot be reactivated")
    if not turn:
        for character_id, character in characters.items():
            require(set(character["awards"]) == recipients[character_id],
                    f"Character has an award without participation: {character_id}")
    return completed


def validate(root: Path, *, turn: bool = False, overrides: dict[str, bytes] | None = None,
             check_transactions: bool = True) -> dict[str, object]:
    root = root.resolve(strict=True)
    overlay = overrides or {}
    require(all(allowed_target(name) for name in overlay), "Overlay contains forbidden target")
    for relative in BASE_DIRS:
        _safe_path(root, relative, directory=True)
    for relative in BASE_FILES:
        _safe_path(root, relative)
    for relative, expected in REVIEWED_OPERATIONAL_SHA256.items():
        path = _safe_path(root, relative)
        data = read_bounded(path, MAX_TEXT_BYTES)
        require(hashlib.sha256(data).hexdigest() == expected, f"Reviewed operational fingerprint mismatch: {relative}")
    if check_transactions:
        _check_unfinished_transactions(root)
    campaign_text = _text(root, "CAMPAIGN.md", overlay)
    save_text = _text(root, "SAVE.md", overlay)
    assert campaign_text is not None and save_text is not None
    campaign, config_rev = parse_campaign(campaign_text)
    save = _sections(save_text, "Save", SAVE_SECTIONS, "SAVE.md")
    cmeta, smeta = campaign["Metadata"], save["Metadata"]
    require(field(campaign["Character Creation"], "Player character HP bonus per level", "CAMPAIGN.md") ==
            str(PLAYER_CHARACTER_HP_BONUS_PER_LEVEL), "Invalid fixed player character HP bonus")
    require(field(cmeta, "Format version", "CAMPAIGN.md") == str(FORMAT_VERSION), "Campaign is not v4")
    require(field(smeta, "Format version", "SAVE.md") == str(FORMAT_VERSION), "Save is not v4")
    campaign_id = field(cmeta, "Campaign ID", "CAMPAIGN.md")
    require(field(smeta, "Campaign ID", "SAVE.md") == campaign_id, "Campaign ID mismatch")
    save_rev = canonical_number(field(smeta, "Save revision", "SAVE.md"), "Save revision", "SAVE.md")
    applied_rev = canonical_number(field(smeta, "Campaign configuration revision", "SAVE.md"), "Campaign configuration revision", "SAVE.md")
    require(applied_rev <= config_rev, "Save applies future configuration")
    stage = field(smeta, "Workflow stage", "SAVE.md")
    require(stage in STAGES, "Invalid workflow stage")
    if turn:
        require(stage in {"playable", "playing"}, "Turn validator is only for an ordinary active adventure")
    config_status = field(cmeta, "Configuration status", "CAMPAIGN.md")
    campaign_status = field(smeta, "Campaign status", "SAVE.md")
    require(config_status in {"setup-required", "ready"} and campaign_status in {"setup-required", "active", "paused", "ended"}, "Invalid status")
    if stage == "new":
        require(config_rev == save_rev == applied_rev == 0 and campaign_id == "not-set", "New stage must be pristine")
        require(field(cmeta, "Updated at", "CAMPAIGN.md") == field(smeta, "Updated at", "SAVE.md") == "not-set", "Pristine timestamp mismatch")
    else:
        require(CAMPAIGN_ID.fullmatch(campaign_id) is not None and config_rev > 0 and save_rev > 0, "Campaign not initialized")
        timestamp(field(cmeta, "Updated at", "CAMPAIGN.md"), "Updated at", "CAMPAIGN.md")
        timestamp(field(smeta, "Updated at", "SAVE.md"), "Updated at", "SAVE.md")
        require(applied_rev == config_rev, "Configuration/save revision mismatch")
    _validate_source(root, campaign, turn)
    if stage not in {"new"}:
        upstream = (
            (campaign["Rules Baseline"], ("Rules edition", "Baseline reference", "Baseline reference access")),
            (campaign["Party Setup"], ("Target party size",)),
            (campaign["Character Creation"], ("Starting level", "Ability score method", "HP method", "Allowed character sources")),
            (campaign["Content Boundaries"], ("Lines", "Veils", "Ask-before topics", "Stop/pause signal")),
        )
        for section, keys in upstream:
            for key in keys:
                require(field(section, key, "CAMPAIGN.md") != "not-set", f"Missing prerequisite {key}")
        require(field(campaign["Rules Baseline"], "Rules edition", "CAMPAIGN.md") in {"dnd-5e-2014", "dnd-5e-2024"}, "Unsupported rules edition")
        target_size = canonical_number(field(campaign["Party Setup"], "Target party size", "CAMPAIGN.md"), "Target party size", "CAMPAIGN.md", maximum=12)
        require(1 <= target_size <= 12, "Target party size must be 1-12")
        campaign_start = canonical_number(field(campaign["Character Creation"], "Starting level", "CAMPAIGN.md"),
                                          "Starting level", "CAMPAIGN.md", maximum=20)
        require(campaign_start > 0, "Starting level must be 1-20")
        _check_roll_authority(campaign, writing_settings="CAMPAIGN.md" in overlay)
    item_truths = parse_item_truth_registry(save["DM Private State"])
    item_effect_events = parse_item_effect_ledger(save["DM Private State"])
    characters = _load_roster(root, overlay, save, save_rev, campaign_id, item_truths, item_effect_events)
    _validate_inventory_state(characters, item_truths, item_effect_events)
    _validate_scenes(save["Current Scenes"], characters, stage)
    if turn:
        for revision_key, digest_key in (("Lore revision", "Lore sha256"), ("Story revision", "Story sha256")):
            require(canonical_number(field(smeta, revision_key, "SAVE.md"), revision_key, "SAVE.md") > 0 and
                    DIGEST.fullmatch(field(smeta, digest_key, "SAVE.md")) is not None,
                    f"Missing linked {revision_key} metadata")
        lore = story = None
    else:
        lore = _linked_document(root, "LORE.md", overlay, smeta, "Lore revision", "Lore sha256")
        story = _linked_document(root, "CAMPAIGN_STORY.md", overlay, smeta, "Story revision", "Story sha256")
    if stage in {"await-characters", "await-story", "await-final-settings", "playable", "playing", "between-adventures", "complete"}:
        if not turn:
            require(lore is not None, "Lore is missing")
            _validate_lore(lore, campaign_id)
    if stage != "new":
        ready = sum(item["status"] == "ready" for item in characters.values())
        require(ready <= target_size, "More ready characters than configured party size")
        if stage in {"await-story", "await-final-settings", "playable"}:
            require(ready == target_size, "Party is not ready")
        if stage == "playing":
            dead = sum(item["status"] == "dead" for item in characters.values())
            require(ready + dead >= target_size, "Active party is incomplete")
    if stage == "new":
        require(not characters and lore is None and story is None, "Pristine project contains campaign material")
        require(config_status == campaign_status == "setup-required", "New campaign status mismatch")
    if stage == "await-lore":
        require(lore is None and not characters, "Lore stage has later material")
    if stage == "await-characters":
        require(story is None, "Character stage has story material")
    if (stage in {"await-final-settings", "playable", "playing", "between-adventures", "complete"} or
            (stage == "await-story" and story is not None)):
        if not turn:
            require(story is not None, "Campaign story is missing")
            _validate_story(story, campaign_id)
            require(field(_sections(story, "Campaign Story", STORY_SECTIONS, "CAMPAIGN_STORY.md")["Metadata"],
                          "Starting level", "CAMPAIGN_STORY.md") == str(campaign_start), "Story/campaign starting level mismatch")
    candidate = field(smeta, "Adventure candidate", "SAVE.md")
    active = field(smeta, "Active adventure", "SAVE.md")
    adventure_details: dict[str, dict[str, object]] = {}
    for label, adventure_id in (("Adventure candidate", candidate), ("Active adventure", active)):
        hash_value = field(smeta, f"{label} sha256", "SAVE.md")
        if adventure_id == "none":
            require(hash_value == "none", f"Unused {label} has hash")
        else:
            require(ADVENTURE_ID.fullmatch(adventure_id) is not None and adventure_id != "0000", "Invalid adventure ID")
            require(DIGEST.fullmatch(hash_value) is not None, f"Missing {label} hash")
            if not turn:
                data = _read(root, f"adventures/{adventure_id}.md", overlay)
                assert data is not None
                require(hashlib.sha256(data).hexdigest() == hash_value, f"{label} SHA-256 mismatch")
                adventure_details[adventure_id] = _validate_adventure(
                    data.decode("utf-8"), adventure_id, campaign_id, characters, save_rev,
                    in_progress=stage == "playing" and label == "Active adventure")
                # Already playing campaigns only need to settle the actual outcome at close.
                if stage != "playing":
                    _preflight_rewards(adventure_details[adventure_id], characters, item_truths, item_effect_events)
    if candidate != "none":
        require(stage in {"await-final-settings", "between-adventures"}, "Candidate is not valid at this stage")
        require(ready == target_size, "Party is not ready")
    if candidate != "none" and not turn:
        require(all(adventure_details[candidate]["levels"][item] == characters[item]["level"]
                    for item in adventure_details[candidate]["participants"]), "Candidate levels differ from current character sheets")
    if stage == "playable" and active != "none" and not turn:
        require(all(adventure_details[active]["levels"][item] == characters[item]["level"]
                    for item in adventure_details[active]["participants"]), "Activation levels differ from current character sheets")
    require(candidate == "none" or active == "none", "Candidate and active adventure overlap")
    if stage == "await-final-settings":
        require(candidate != "none" and active == "none", "Final settings need one adventure candidate")
    if stage in {"playable", "playing"}:
        require(active != "none" and candidate == "none", "Playable stage needs active adventure")
    if stage in {"between-adventures", "complete"}:
        require(active == "none", "Closed stage must not have active adventure")
        if stage == "complete":
            require(candidate == "none", "Completed campaign cannot have new adventure candidate")
    if stage in {"playable", "playing", "between-adventures", "complete"}:
        require(config_status == "ready" and campaign_status in {"active", "paused", "ended"}, "Campaign not configured")
        require(field(campaign["Party Setup"], "Control mode", "CAMPAIGN.md") != "not-set",
                "Control mode is required for play")
        require(field(campaign["Party Setup"], "Absent controller policy", "CAMPAIGN.md") != "not-set",
                "Absent controller policy is required for play")
        require("not-set" not in campaign_text, "Ready campaign retains not-set setting")
    else:
        require(config_status == campaign_status == "setup-required", "Setup stage status mismatch")
        require(active == "none", "Setup stage cannot have active adventure")
    completed = _completed_adventures(root, overlay, save, save_rev, turn, characters, active, candidate)
    if stage in {"between-adventures", "complete"}:
        require(bool(completed), "No completed adventure in closed stage")
    if candidate != "none":
        require(int(candidate) == len(completed) + 1, "Candidate adventure number must follow completed adventures")
    if active != "none":
        require(int(active) == len(completed) + 1, "Active adventure number must follow completed adventures")
    require((stage == "complete") == (campaign_status == "ended"), "Completed campaign status mismatch")
    combat = save["Active Combat"]
    status = field(combat, "Status", "SAVE.md")
    require(status in {"active", "inactive"}, "Invalid combat status")
    if status == "inactive":
        require(combat == "- Status: inactive", "Inactive combat retains active fields")
    else:
        require(stage in {"playing", "playable"}, "Combat may not run during setup/between adventures")
        if re.search(r"(?m)^- Round:", combat):
            require(canonical_number(field(combat, "Round", "SAVE.md"), "Round", "SAVE.md") > 0,
                    "Round must be positive")
    return {
        "status": "PASS", "scope": "turn" if turn else "full", "format_version": FORMAT_VERSION,
        "campaign_id": campaign_id, "configuration_revision": config_rev,
        "save_revision": save_rev, "workflow_stage": stage, "configuration_status": config_status,
        "campaign_status": campaign_status, "character_count": len(characters),
        "item_truth_count": len(item_truths), "item_effect_event_count": len(item_effect_events),
        "active_adventure": active, "adventure_candidate": candidate,
        "completed_adventures": len(completed), "local_reference_hashes_verified": not turn,
        "operational_fingerprints_verified": True,
    }
