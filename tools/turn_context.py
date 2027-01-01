"""Build a compact, validated model context for one V4 runtime task."""

from __future__ import annotations

if __name__ == "__main__":
    # Compatibility entry. The supported command starts trusted.py directly.
    import subprocess
    import sys
    from pathlib import Path
    raise SystemExit(subprocess.call([sys.executable, "-I", "-B", "-S", "-X", "utf8",
                                    str(Path(__file__).resolve().parents[1] / "trusted.py"),
                                    "turn_context", *sys.argv[1:]]))

from cli_errors import Parser, failure
import hashlib
import json
import re
import sys
from pathlib import Path

from transaction_store import serialized_writer
from v4_core import (
    ADVENTURE_SECTIONS,
    CAMPAIGN_SECTIONS,
    CHARACTER_ID,
    CHARACTER_SECTIONS,
    LORE_SECTIONS,
    REWARD_ID,
    SAVE_SECTIONS,
    STORY_SECTIONS,
    ValidationError,
    _sections,
    _text,
    dm_private_sections,
    field,
    item_curse_status,
    parse_equipment,
    parse_item_effect_ledger,
    parse_item_truth_registry,
    parse_items,
    reward_grants,
    validate,
)


PROFILES = ("bootstrap", "session", "turn", "combat", "item", "close", "source")
PROFILE_DATA_LIMITS = {
    "bootstrap": 10_000,
    "session": 10_000,
    "turn": 10_000,
    "combat": 36_000,
    "item": 16_000,
    "close": 48_000,
    "source": 12_000,
}
PROFILE_OUTPUT_LIMITS = {
    "bootstrap": 13_000,
    "session": 13_000,
    "turn": 13_000,
    "combat": 40_000,
    "item": 19_000,
    "close": 52_000,
    "source": 14_000,
}
PAGE_CHARS = 4096
RECENT_ITEM_EVENTS = 3
AUTHORITY_SECTIONS = {
    "party_setup": "Party Setup",
    "content_boundaries": "Content Boundaries",
    "roll_policy": "Roll Policy",
}
SOURCE_SECTIONS = {
    name: {*headings, "document"}
    for name, headings in (
        ("lore", LORE_SECTIONS), ("story", STORY_SECTIONS), ("adventure", ADVENTURE_SECTIONS),
        ("campaign", CAMPAIGN_SECTIONS), ("save", SAVE_SECTIONS), ("character", CHARACTER_SECTIONS),
    )
}
PUBLIC_SOURCE_SECTIONS = {
    "campaign": set(), "save": set(), "character": set(),
    "lore": {"Player Introduction"},
    "story": {"Player Introduction", "Campaign Goal"},
    "adventure": {"Player Introduction", "Objective and Pressure"},
}


def digest_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compact_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def read_text(root: Path, relative: str, sources: dict[str, str]) -> str:
    # Candidate preflight seeds this cache with already validated overlays.
    if relative in sources:
        return sources[relative]
    text = _text(root, relative, {})
    assert text is not None
    sources[relative] = text
    return text


def campaign_sections(root: Path, sources: dict[str, str]) -> dict[str, str]:
    return _sections(read_text(root, "CAMPAIGN.md", sources), "Campaign", CAMPAIGN_SECTIONS, "CAMPAIGN.md")


def save_sections(root: Path, sources: dict[str, str]) -> dict[str, str]:
    return _sections(read_text(root, "SAVE.md", sources), "Save", SAVE_SECTIONS, "SAVE.md")


def roster(save: dict[str, str]) -> list[dict[str, object]]:
    section = save["Player Characters"]
    if section == "none":
        return []
    result: list[dict[str, object]] = []
    pattern = re.compile(r"- Character: (pc-[a-z0-9-]+) \| revision: ([0-9]+) \| sha256: ([0-9a-f]{64})")
    for line in section.splitlines():
        match = pattern.fullmatch(line)
        if match is None:
            raise ValidationError("Invalid character roster while building context")
        result.append({"id": match.group(1), "revision": int(match.group(2)), "sha256": match.group(3)})
    return result


def character_sections(root: Path, character_id: str, sources: dict[str, str]) -> dict[str, str]:
    if CHARACTER_ID.fullmatch(character_id) is None:
        raise ValidationError("Invalid actor ID")
    relative = f"characters/{character_id}.md"
    return _sections(read_text(root, relative, sources), f"Character {character_id}", CHARACTER_SECTIONS, relative)


def character_summary(character_id: str, sections: dict[str, str]) -> dict[str, object]:
    relative = f"characters/{character_id}.md"
    identity, combat = sections["Identity"], sections["Combat"]
    return {
        "id": character_id,
        "name": field(identity, "Name", relative),
        "controller": field(identity, "Controller", relative),
        "class_and_level": field(identity, "Class and level", relative),
        "status": field(sections["Metadata"], "Character status", relative),
        "hp": field(combat, "HP (current / max)", relative),
        "temporary_hp": field(combat, "Temporary HP", relative),
        "ac": field(combat, "AC", relative),
        "speed": field(combat, "Speed", relative),
        "conditions": sections["Conditions and Effects"],
    }


def currency_map(section: str) -> dict[str, int]:
    if section == "none":
        return {}
    result: dict[str, int] = {}
    for line in section.splitlines():
        match = re.fullmatch(r"- (CP|SP|EP|GP|PP): (0|[1-9][0-9]*)", line)
        if match is not None:
            result[match.group(1).lower()] = int(match.group(2))
    return result


def actor_detail(root: Path, character_id: str, sources: dict[str, str], *, combat_only: bool = False) -> dict[str, object]:
    sections = character_sections(root, character_id, sources)
    relative = f"characters/{character_id}.md"
    identity = sections["Identity"]
    items = parse_items(sections["Inventory"], relative)
    equipment = parse_equipment(sections["Equipment"], items, relative)
    inventory = [
        {
            "id": item_id,
            "name": item["name"],
            "quantity": item["quantity"],
            "identification": item["identification"],
            "category": item["category"],
            "equipped": item_id in equipment,
        }
        for item_id, item in items.items()
    ]
    result: dict[str, object] = {
        "id": character_id,
        "name": field(identity, "Name", relative),
        "controller": field(identity, "Controller", relative),
        "class_and_level": field(identity, "Class and level", relative),
        "status": field(sections["Metadata"], "Character status", relative),
        "abilities_and_proficiencies": sections["Abilities and Proficiencies"],
        "combat": sections["Combat"],
        "resources": sections["Resources"],
        "conditions_and_effects": sections["Conditions and Effects"],
        "equipment": equipment,
        "actions_and_attacks": sections["Actions and Attacks"],
        "spells": sections["Spells"],
    }
    if not combat_only:
        result.update({
            "public_goal": field(sections["Goals"], "Public goal", relative),
            "inventory": inventory,
            "currency": currency_map(sections["Currency"]),
            "features": sections["Features"],
        })
    return result


def item_actor_view(root: Path, character_id: str, sources: dict[str, str]) -> dict[str, object]:
    sections = character_sections(root, character_id, sources)
    relative = f"characters/{character_id}.md"
    identity = sections["Identity"]
    items = parse_items(sections["Inventory"], relative)
    return {
        "id": character_id,
        "name": field(identity, "Name", relative),
        "controller": field(identity, "Controller", relative),
        "class_and_level": field(identity, "Class and level", relative),
        "status": field(sections["Metadata"], "Character status", relative),
        "abilities_and_proficiencies": sections["Abilities and Proficiencies"],
        "combat": sections["Combat"],
        "resources": sections["Resources"],
        "conditions_and_effects": sections["Conditions and Effects"],
        "equipment": parse_equipment(sections["Equipment"], items, relative),
        "currency": currency_map(sections["Currency"]),
    }


def reward_actor_view(root: Path, character_id: str, sources: dict[str, str]) -> dict[str, object]:
    sections = character_sections(root, character_id, sources)
    relative = f"characters/{character_id}.md"
    identity = sections["Identity"]
    items = parse_items(sections["Inventory"], relative)
    equipment = parse_equipment(sections["Equipment"], items, relative)
    inventory = [
        {
            "id": item_id,
            "name": item["name"],
            "quantity": item["quantity"],
            "identification": item["identification"],
            "category": item["category"],
            "equipped": item_id in equipment,
        }
        for item_id, item in items.items()
    ]
    markers = [] if sections["Features"] == "none" else [
        match.group(1)
        for line in sections["Features"].splitlines()
        if (match := re.fullmatch(r"- Reward marker ID: ([a-z0-9][a-z0-9-]{0,63})", line)) is not None
    ]
    return {
        "id": character_id,
        "name": field(identity, "Name", relative),
        "class_and_level": field(identity, "Class and level", relative),
        "xp": field(identity, "XP", relative),
        "currency": currency_map(sections["Currency"]),
        "inventory": inventory,
        "awards": sections["Awards"],
        "reward_markers": markers,
    }


def scene_blocks(section: str) -> dict[str, dict[str, object]]:
    focus = field(section, "Focus scene", "SAVE.md")
    matches = list(re.finditer(r"(?m)^### Scene ([a-z0-9-]+)$", section))
    result: dict[str, dict[str, object]] = {}
    for index, match in enumerate(matches):
        scene_id = match.group(1)
        end = matches[index + 1].start() if index + 1 < len(matches) else len(section)
        block = section[match.start():end].strip()
        raw_characters = field(block, "Player characters", "SAVE.md")
        result[scene_id] = {
            "id": scene_id,
            "player_characters": [] if raw_characters == "none" else [item.strip() for item in raw_characters.split(",")],
            "location": field(block, "Location", "SAVE.md"),
            "situation": field(block, "Situation", "SAVE.md"),
            "visible_entities": field(block, "Visible entities", "SAVE.md"),
            "immediate_dangers": field(block, "Immediate dangers", "SAVE.md"),
            "recent_context": field(block, "Recent context", "SAVE.md"),
        }
    return {"focus": focus, "current": result[focus], "all": result}


def scene_view(scene: dict[str, object], *, include_recent_context: bool) -> dict[str, object]:
    result = dict(scene)
    if not include_recent_context:
        result.pop("recent_context", None)
    return result


def verify_linked(root: Path, save: dict[str, str], source_type: str,
                  sources: dict[str, str]) -> tuple[str, dict[str, str]]:
    metadata = save["Metadata"]
    if source_type == "lore":
        relative, title, headings = "LORE.md", "Lore", LORE_SECTIONS
        expected = field(metadata, "Lore sha256", "SAVE.md")
    elif source_type == "story":
        relative, title, headings = "CAMPAIGN_STORY.md", "Campaign Story", STORY_SECTIONS
        expected = field(metadata, "Story sha256", "SAVE.md")
    elif source_type == "adventure":
        adventure_id = field(metadata, "Active adventure", "SAVE.md")
        if adventure_id == "none":
            adventure_id = field(metadata, "Adventure candidate", "SAVE.md")
            expected = field(metadata, "Adventure candidate sha256", "SAVE.md")
        else:
            expected = field(metadata, "Active adventure sha256", "SAVE.md")
        if not re.fullmatch(r"(?!0000)[0-9]{4}", adventure_id):
            raise ValidationError("No linked adventure is available")
        relative, title, headings = f"adventures/{adventure_id}.md", f"Adventure {adventure_id}", ADVENTURE_SECTIONS
    else:
        raise ValidationError("Unknown context source")
    text = read_text(root, relative, sources)
    if digest_text(text) != expected:
        raise ValidationError(f"Linked SHA-256 mismatch: {relative}")
    return relative, _sections(text, title, headings, relative)


def policy_view(campaign: dict[str, str], configuration_revision: int,
                known_configuration_revision: int | None) -> dict[str, object]:
    result: dict[str, object] = {
        # Absence policy and consent are needed on every turn, even on a cache hit.
        **{key: campaign[heading] for key, heading in AUTHORITY_SECTIONS.items()},
        "player_preferences": campaign["Player Preferences"],
        "world_and_rules_tracking": campaign["World and Rules Tracking"],
    }
    if known_configuration_revision == configuration_revision:
        result["changed"] = False
        return result
    if known_configuration_revision is not None:
        result["changed"] = True
    result.update({
        "play_style": campaign["Play Style"],
        "house_rules": campaign["House Rules"],
        "persistent_rulings": campaign["Persistent Rulings"],
        "rules_baseline": campaign["Rules Baseline"],
        "premise": campaign["Campaign Premise"],
        "narrative_direction": campaign["Narrative Direction"],
    })
    return result


def private_operations(save: dict[str, str]) -> dict[str, str]:
    private = dm_private_sections(save["DM Private State"])
    return {
        "clocks": private["Clocks"],
        "npc_intentions": private["NPC Intentions"],
        "plans": private["Plans"],
    }


def summaries_for(root: Path, character_ids: list[str], sources: dict[str, str]) -> list[dict[str, object]]:
    return [character_summary(character_id, character_sections(root, character_id, sources))
            for character_id in character_ids]


def component_sizes(data: dict[str, object], *, extra: dict[str, object] | None = None) -> list[tuple[str, int]]:
    result: list[tuple[str, int]] = []
    for visibility in ("player_visible", "dm_private"):
        section = data.get(visibility)
        if isinstance(section, dict):
            result.extend((f"{visibility}.{key}", len(compact_json(value))) for key, value in section.items())
    if extra is not None:
        result.extend((key, len(compact_json(value))) for key, value in extra.items())
    return sorted(result, key=lambda item: (-item[1], item[0]))[:5]


def budget_error(profile: str, scope: str, actual: int, limit: int,
                 components: list[tuple[str, int]]) -> ValidationError:
    detail = ",".join(f"{name}={size}" for name, size in components)
    return ValidationError(
        f"Context profile {profile} exceeds {scope} hard budget: {actual} characters > {limit}; "
        f"components={detail}"
    )


def envelope_with_metrics(profile: str, validation: dict[str, object], sources: dict[str, str],
                          data: dict[str, object], *, include_diagnostics: bool) -> dict[str, object]:
    data_text = compact_json(data)
    source_chars = sum(len(text) for text in sources.values())
    source_bytes = sum(len(text.encode("utf-8")) for text in sources.values())
    data_chars, data_bytes = len(data_text), len(data_text.encode("utf-8"))
    budget_chars = PROFILE_DATA_LIMITS[profile]
    if data_chars > budget_chars:
        raise budget_error(profile, "data", data_chars, budget_chars, component_sizes(data))
    output_budget = PROFILE_OUTPUT_LIMITS[profile]
    metrics: dict[str, object] = {
        "data_chars": data_chars,
        "data_bytes": data_bytes,
        "source_chars": source_chars,
        "source_bytes": source_bytes,
        "ratio": round(data_chars / source_chars, 6) if source_chars else 0.0,
        "budget_chars": budget_chars,
        "budget_usage": round(data_chars / budget_chars, 6),
        "output_chars": 0,
        "output_bytes": 0,
        "output_budget_chars": output_budget,
        # Fixed-width decimal text makes the self-measured compact envelope
        # converge deterministically even at decimal rendering boundaries.
        "output_budget_usage": "0.000000",
    }
    envelope: dict[str, object] = {
        "schema_version": 2,
        "profile": profile,
        "configuration_revision": validation["configuration_revision"],
        "save_revision": validation["save_revision"],
        "workflow_stage": validation["workflow_stage"],
        "campaign_status": validation["campaign_status"],
        "data": data,
    }
    if include_diagnostics:
        hashes = {relative: digest_text(text) for relative, text in sorted(sources.items())}
        envelope["source_hashes"] = hashes
        envelope["metrics"] = metrics
    for _ in range(16):
        rendered = compact_json(envelope)
        values = (
            len(rendered),
            len(rendered.encode("utf-8")),
            f"{len(rendered) / output_budget:.6f}",
        )
        previous = (metrics["output_chars"], metrics["output_bytes"], metrics["output_budget_usage"])
        metrics["output_chars"], metrics["output_bytes"], metrics["output_budget_usage"] = values
        if values == previous:
            # The historical roster is unbounded. Preserve the normal debug
            # schema when possible and remeasure after summarizing only sheets.
            if include_diagnostics and len(rendered) > output_budget and "character_hashes_summary" not in envelope:
                sheets = {key: value for key, value in hashes.items() if key.startswith("characters/")}
                if sheets:
                    envelope["character_hashes_summary"] = {
                        "count": len(sheets), "sha256": digest_text(compact_json(sheets)),
                    }
                    envelope["source_hashes"] = {key: value for key, value in hashes.items() if key not in sheets}
                    continue
            break
    else:
        raise ValidationError("Context output metrics did not converge")
    output_chars = int(metrics["output_chars"])
    if output_chars > output_budget:
        raise budget_error(
            profile,
            "compact output",
            output_chars,
            output_budget,
            component_sizes(data, extra={
                "source_hashes": envelope.get("source_hashes", {}),
                "metrics": envelope.get("metrics", {}),
            }),
        )
    return envelope


def text_page(content: str, offset: int) -> dict[str, object]:
    if offset < 0 or offset >= len(content):
        raise ValidationError("Page offset is outside the requested content")
    end = min(offset + PAGE_CHARS, len(content))
    return {"content": content[offset:end], "offset": offset, "total_chars": len(content),
            "next_offset": end if end < len(content) else None}


def page_policy(campaign: dict[str, str], profile: str, selection: dict) -> None:
    """Keep page metadata bounded, including when the page itself is a long policy."""
    policy = {key: campaign[heading] for key, heading in AUTHORITY_SECTIONS.items()}
    selection["policy"] = policy
    budget = PROFILE_DATA_LIMITS[profile] - len(compact_json({"player_visible": {}, "dm_private": {}}))
    for key in sorted(policy, key=lambda name: len(compact_json(policy[name])), reverse=True):
        if len(compact_json(selection)) <= budget:
            break
        policy[key] = {"source": "campaign", "section": AUTHORITY_SECTIONS[key]}


def source_data(root: Path, sources: dict[str, str], save: dict[str, str], source_type: str,
                section: str, actor: str | None, offset: int) -> dict:
    allowed = SOURCE_SECTIONS.get(source_type, ())
    if section not in allowed:
        # Only suggest schema headings for this source. Never echo user or campaign text.
        folded = section.casefold()
        for heading in allowed:
            if heading.casefold() == folded:
                raise ValidationError(f'Source section is case-sensitive. Use --section "{heading}"')
        raise ValidationError("Source section is not allowlisted")
    if source_type == "character":
        if actor is None or actor not in {entry["id"] for entry in roster(save)}:
            raise ValidationError("Character source requires --actor from the verified roster")
        relative, parsed = f"characters/{actor}.md", character_sections(root, actor, sources)
    elif source_type == "save":
        relative, parsed = "SAVE.md", save
    elif source_type == "campaign":
        relative, parsed = "CAMPAIGN.md", campaign_sections(root, sources)
    else:
        relative, parsed = verify_linked(root, save, source_type, sources)
    # 'document' preserves headings, whitespace and the final LF for legacy candidates.
    raw = sources[relative] if section == "document" else parsed[section]
    selection = {"source": source_type, "section": section, "content": raw}
    if actor is not None:
        selection["actor"] = actor
    if offset or len(raw) > PAGE_CHARS:
        selection.update(text_page(raw, offset))
    page_policy(campaign_sections(root, sources), "source", selection)
    public = section in PUBLIC_SOURCE_SECTIONS[source_type]
    return {"player_visible": selection if public else {}, "dm_private": {} if public else selection}


def public_transition(raw: str, save: dict[str, str]) -> str:
    """Never copy the audit string or a caller-supplied summary to player-visible data."""
    fields = {}
    for part in raw.split(";"):
        name, separator, value = part.strip().partition("=")
        if separator:
            fields[name] = value
    if "item-effect" in fields:
        # Only the approved hint for the latest confirmed trigger is observable.
        private = save["DM Private State"]
        event = next((entry for entry in reversed(parse_item_effect_ledger(private))
                      if entry["op"] == "trigger"), None)
        if event and all(fields.get(key, "none") == event[target] for key, target in (
                ("actor", "actor"), ("item", "item"), ("item-effect", "effect"),
                ("trigger", "trigger"), ("outcome", "outcome"), ("resolution", "resolution"), ("roll", "roll"))):
            effect = parse_item_truth_registry(private)[event["item"]]["effects"][event["effect"]]
            return effect[f"{event['outcome']}_hint"]
    elif fields.get("visibility", "public") == "public" and fields.get("kind") in {
            "damage", "healing", "move", "rest", "ordinary"}:
        return f"kind={fields['kind']}"
    return "none"


def private_item_view(save: dict[str, str], actor: str, card: dict, component: str | None) -> dict:
    """Compute current state before replacing a long audit trail with a window."""
    from transaction_rules import effect_available

    def history(rows: list[dict], name: str) -> list[dict] | dict:
        if len(rows) <= RECENT_ITEM_EVENTS or component == name:
            return rows
        return {"deferred": name, "total": len(rows), "recent": rows[-RECENT_ITEM_EVENTS:]}

    item = card["id"]
    truth = parse_item_truth_registry(save["DM Private State"]).get(item)
    events = [event for event in parse_item_effect_ledger(save["DM Private State"]) if event["item"] == item]
    state = {"knowledge": card["identification"], "curse_status": card["curse_status"], "available_effects": []}
    if truth:
        state["curse_status"] = item_curse_status(item, actor, truth, events)
        state["available_effects"] = [
            key for key, effect in truth["effects"].items() if effect_available(effect, item, actor, events)
        ]
        truth["attempts"] = history(truth["attempts"], "dm_private.item_truth.attempts")
    return {
        "item_state": state,
        "item_truth": truth,
        "item_effect_events": history(events, "dm_private.item_effect_events"),
    }


def paged_data(data: dict, profile: str, component: str | None, offset: int, campaign: dict[str, str]) -> dict:
    """Page only fields already selected for this validated, visibility-scoped projection."""
    entries = {}
    for scope, projection in data.items():
        for key, value in projection.items():
            if key in {"scene", "campaign", "policy"} and isinstance(value, dict):
                if key != "scene" and component == f"{scope}.{key}":
                    entries[component] = (projection, key)
                for name in value:
                    if not (key == "scene" and name == "recent_context"):
                        entries[f"{scope}.{key}.{name}"] = (value, name)
            elif key not in {"stage", "next_action", "campaign_id"}:
                entries[f"{scope}.{key}"] = (projection, key)
                if key == "item_truth" and value and component == "dm_private.item_truth.attempts":
                    entries[component] = (value, "attempts")

    if component is not None:
        if component not in entries:
            raise ValidationError("Component is not available in this profile")
        container, key = entries[component]
        value = container[key]
        plain = isinstance(value, str)
        selected = text_page(value if plain else compact_json(value), offset)
        selected.update({"component": component, "encoding": "text" if plain else "json"})
        page_policy(campaign, profile, selected)
        return {scope: selected if component.startswith(scope + ".") else {} for scope in data}

    # Keep a complete Recent context. Replace optional oversized fields by explicit
    # page references. Repeating the same profile retrieves their full value.
    remaining = len(compact_json(data)) - PROFILE_DATA_LIMITS[profile]
    if remaining > 0:
        # Page optional material first. Defer rights or boundaries only if they
        # cannot fit alongside the mandatory scene and handoff.
        sizes = [(key not in AUTHORITY_SECTIONS, len(compact_json(container[key])), path)
                 for path, (container, key) in entries.items()]
        for _optional, size, path in sorted(sizes, reverse=True):
            container, key = entries[path]
            marker = {"deferred": path}
            saving = size - len(compact_json(marker))
            if saving > 0:
                container[key] = marker
                remaining -= saving
            if remaining <= 0:
                break
        if remaining > 0:
            # A heavily escaped handoff can leave too little room even for the
            # individual references. Retain the consent fields and group the rest.
            public = data["player_visible"]
            key = "campaign" if "campaign" in public else "policy"
            if key in public:
                grouped = {name: value for name, value in public[key].items() if name in AUTHORITY_SECTIONS}
                grouped["deferred"] = f"player_visible.{key}"
                public[key] = grouped
    return data


def session_data(root: Path, validation: dict, sources: dict[str, str], campaign: dict[str, str],
                 save: dict[str, str]) -> dict:
    metadata = save["Metadata"]
    stage = validation["workflow_stage"]
    raw = field(metadata, "Last transition", "SAVE.md")
    public = {
        "stage": stage,
        "campaign_time": field(metadata, "Campaign time", "SAVE.md"),
        "last_transition": public_transition(raw, save),
    }
    private = {"last_transition": raw, "campaign_id": validation["campaign_id"]}
    data = {"player_visible": public, "dm_private": private}
    routes = {
        "new": "coordinator",
        "await-lore": "lore-workshop",
        "await-characters": "character-workshop",
        "await-story": "story-workshop",
        "await-final-settings": "final-settings",
    }
    if stage in routes:
        public["next_action"] = routes[stage]
        public["configuration_status"] = validation["configuration_status"]
        public["campaign"] = {key: campaign[heading] for key, heading in AUTHORITY_SECTIONS.items()}
        if stage == "new":
            return data
        public["campaign"].update({
            "rules_baseline": campaign["Rules Baseline"],
            "target_party_size": int(field(campaign["Party Setup"], "Target party size", "CAMPAIGN.md")),
            "character_creation": campaign["Character Creation"],
        })
        if stage != "await-lore":
            public["party"] = summaries_for(root, [entry["id"] for entry in roster(save)], sources)
        if stage == "await-story" and field(metadata, "Story sha256", "SAVE.md") != "none":
            public["next_action"] = "adventure-workshop"
        if stage == "await-final-settings":
            private["adventure_candidate"] = validation["adventure_candidate"]
        return data

    ids = [entry["id"] for entry in roster(save)]
    public.update({
        "scene": scene_view(scene_blocks(save["Current Scenes"])["current"], include_recent_context=True),
        "party": [pc for pc in summaries_for(root, ids, sources) if pc["status"] != "retired"],
        "active_combat": save["Active Combat"],
        "active_quests": save["Active Quests"],
        "active_world_state": save["Active World State"],
        "campaign": policy_view(campaign, validation["configuration_revision"], None),
    })
    private.update(private_operations(save))
    private["secret_facts"] = dm_private_sections(save["DM Private State"])["Secret Facts"]
    _path, lore = verify_linked(root, save, "lore", sources)
    _path, story = verify_linked(root, save, "story", sources)
    public["lore_introduction"] = lore["Player Introduction"]
    public["story_introduction"] = story["Player Introduction"]
    public["campaign_goal"] = story["Campaign Goal"]
    if validation["active_adventure"] != "none":
        path, adventure = verify_linked(root, save, "adventure", sources)
        public["adventure"] = {
            "player_introduction": adventure["Player Introduction"],
            "objective_and_pressure": adventure["Objective and Pressure"],
            "participants": [member.strip() for member in field(adventure["Metadata"], "Participants", path).split(",")],
        }
    if stage == "between-adventures":
        private["completed_adventures"] = validation["completed_adventures"]
        private["adventure_candidate"] = validation["adventure_candidate"]
    return data


def assert_bootstrap_available(root: Path, candidate: dict, overlays: dict[str, bytes]) -> None:
    """Preflight the next model-facing bootstrap using the validated candidate bytes."""
    sources = {relative: content.decode("utf-8") for relative, content in overlays.items()}
    campaign = campaign_sections(root, sources)
    data = session_data(root, candidate, sources, campaign, save_sections(root, sources))
    envelope_with_metrics("bootstrap", candidate, sources, paged_data(data, "bootstrap", None, 0, campaign),
                          include_diagnostics=False)


# Validation and projection reread the same documents. Keep one revision for both.
@serialized_writer
def build_context(root: Path, profile: str, *, actor: str | None = None, item: str | None = None,
                  source_type: str | None = None, section: str | None = None,
                  known_configuration_revision: int | None = None,
                  include_recent_context: bool = False,
                  debug: bool = False, component: str | None = None,
                  offset: int = 0, expected_save_revision: int | None = None) -> dict[str, object]:
    if profile not in PROFILES:
        raise ValidationError("Unknown context profile")
    if actor is not None and CHARACTER_ID.fullmatch(actor) is None:
        raise ValidationError("Invalid actor ID")
    if (actor is not None and profile not in {"turn", "combat", "item"} and
            not (profile == "source" and source_type == "character")):
        raise ValidationError(f"Actor is not valid for {profile} profile")
    if item is not None and (profile != "item" or REWARD_ID.fullmatch(item) is None):
        raise ValidationError("Invalid item profile arguments")
    if profile == "item" and (actor is None or item is None):
        raise ValidationError("Item profile requires --actor and --item")
    if profile == "source" and (source_type is None or section is None):
        raise ValidationError("Source profile requires --source and --section")
    if profile != "source" and (source_type is not None or section is not None):
        raise ValidationError("Source arguments are only valid for source profile")
    if known_configuration_revision is not None and profile not in {"turn", "combat", "item"}:
        raise ValidationError("Known configuration revision is only valid for turn/combat/item profiles")
    if known_configuration_revision is not None and known_configuration_revision < 0:
        raise ValidationError("Known configuration revision cannot be negative")
    if include_recent_context and profile not in {"turn", "combat"}:
        raise ValidationError("Recent context flag is only valid for turn/combat profiles")
    if type(offset) is not int or offset < 0:
        raise ValidationError("Invalid page offset")
    if component is not None and profile == "source":
        raise ValidationError("Source pages use --section instead of --component")
    if offset and profile != "source" and component is None:
        raise ValidationError("Offset requires --component or source profile")
    if (component is not None or offset) and expected_save_revision is None:
        raise ValidationError("Paging requires --expected-save-revision")

    sources: dict[str, str] = {}
    fast = profile in {"turn", "combat", "item"}
    if profile == "item" and field(save_sections(root, {})["Metadata"], "Workflow stage", "SAVE.md") == "between-adventures":
        fast = False
    validation = validate(root, turn=fast)
    if expected_save_revision is not None and (
            type(expected_save_revision) is not int or expected_save_revision != validation["save_revision"]):
        raise ValidationError("Stale context page: save revision changed")
    save = save_sections(root, sources)
    metadata = save["Metadata"]
    if profile == "source":
        assert source_type is not None and section is not None
        data = source_data(root, sources, save, source_type, section, actor, offset)
        return envelope_with_metrics(profile, validation, sources, data, include_diagnostics=debug)

    campaign = campaign_sections(root, sources)
    if profile in {"bootstrap", "session"}:
        data = session_data(root, validation, sources, campaign, save)
        data = paged_data(data, profile, component, offset, campaign)
        return envelope_with_metrics(profile, validation, sources, data, include_diagnostics=debug)
    scenes = scene_blocks(save["Current Scenes"])
    scene_ids = [str(character_id) for character_id in scenes["current"]["player_characters"]]
    roster_ids = [str(entry["id"]) for entry in roster(save)]
    if actor is not None and actor not in roster_ids:
        raise ValidationError(f"Unknown actor: {actor}")
    if profile in {"turn", "combat"} and actor is not None and actor not in scene_ids:
        raise ValidationError(f"Actor is not in focus scene: {actor}")
    policy = policy_view(campaign, int(validation["configuration_revision"]), known_configuration_revision)

    if profile == "turn":
        summary_ids = [character_id for character_id in scene_ids if character_id != actor]
        data = {
            "player_visible": {
                "stage": field(metadata, "Workflow stage", "SAVE.md"),
                "campaign_time": field(metadata, "Campaign time", "SAVE.md"),
                "last_transition": field(metadata, "Last transition", "SAVE.md"),
                "scene": scene_view(scenes["current"], include_recent_context=include_recent_context),
                "party": summaries_for(root, summary_ids, sources),
                "active_combat": save["Active Combat"],
                "active_quests": save["Active Quests"],
                "active_world_state": save["Active World State"],
                "policy": policy,
            },
            "dm_private": private_operations(save),
        }
        if actor is not None:
            data["player_visible"]["actor"] = actor_detail(root, actor, sources)
    elif profile == "combat":
        summary_ids = [character_id for character_id in scene_ids if character_id != actor]
        data = {
            "player_visible": {
                "stage": field(metadata, "Workflow stage", "SAVE.md"),
                "campaign_time": field(metadata, "Campaign time", "SAVE.md"),
                "last_transition": field(metadata, "Last transition", "SAVE.md"),
                "scene": scene_view(scenes["current"], include_recent_context=include_recent_context),
                "active_combat": save["Active Combat"],
                "combatants": summaries_for(root, summary_ids, sources),
                "policy": policy,
            },
            "dm_private": private_operations(save),
        }
        if actor is not None:
            data["player_visible"]["actor"] = actor_detail(root, actor, sources, combat_only=True)
    elif profile == "item":
        assert actor is not None and item is not None
        sections = character_sections(root, actor, sources)
        relative = f"characters/{actor}.md"
        items = parse_items(sections["Inventory"], relative)
        if item not in items:
            raise ValidationError("Actor does not own the requested item")
        data = {
            "player_visible": {
                "stage": field(metadata, "Workflow stage", "SAVE.md"),
                "last_transition": field(metadata, "Last transition", "SAVE.md"),
                "item": items[item],
                "actor": item_actor_view(root, actor, sources),
                "policy": policy,
            },
            "dm_private": private_item_view(save, actor, items[item], component),
        }
    elif profile == "close":
        if validation["active_adventure"] == "none":
            raise ValidationError("Close profile requires an active adventure")
        _path, adventure = verify_linked(root, save, "adventure", sources)
        participants = [item.strip() for item in field(adventure["Metadata"], "Participants", _path).split(",")]
        grants = reward_grants(adventure["Rewards"], participants, _path)
        data = {
            "player_visible": {
                "stage": field(metadata, "Workflow stage", "SAVE.md"),
                "last_transition": field(metadata, "Last transition", "SAVE.md"),
                "active_adventure": field(metadata, "Active adventure", "SAVE.md"),
                "participants": [reward_actor_view(root, participant, sources) for participant in participants],
                "policy": policy,
            },
            "dm_private": {
                "closure": adventure["Closure"],
                "rewards": adventure["Rewards"],
                "grants": {f"{outcome}:{participant}": grant
                           for (outcome, participant), grant in grants.items()},
                "reward_items": adventure["Reward Items"],
                "reward_item_truths": adventure["Reward Item Truths"],
            },
        }
    raw = data["player_visible"]["last_transition"]
    data["dm_private"]["last_transition"] = raw
    data["player_visible"]["last_transition"] = public_transition(raw, save)
    data = paged_data(data, profile, component, offset, campaign)
    return envelope_with_metrics(profile, validation, sources, data, include_diagnostics=debug)


def main() -> int:
    parser = Parser(description=__doc__)
    parser.add_argument("profile", choices=PROFILES)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--actor")
    parser.add_argument("--item")
    parser.add_argument("--source", choices=tuple(SOURCE_SECTIONS))
    parser.add_argument("--section")
    parser.add_argument("--component")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--expected-save-revision", type=int)
    parser.add_argument("--known-configuration-revision", type=int)
    parser.add_argument("--include-recent-context", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--pretty", action="store_true")
    arguments = parser.parse_args()
    try:
        result = build_context(arguments.root.resolve(strict=True), arguments.profile, actor=arguments.actor,
                               item=arguments.item, source_type=arguments.source, section=arguments.section,
                               known_configuration_revision=arguments.known_configuration_revision,
                               include_recent_context=arguments.include_recent_context,
                               component=arguments.component, offset=arguments.offset,
                               expected_save_revision=arguments.expected_save_revision,
                               debug=arguments.debug)
    except (ValidationError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError,
            OverflowError, RecursionError) as error:
        return failure(error, operation="turn_context")
    options = {"ensure_ascii": False, "sort_keys": True}
    if arguments.pretty:
        print(json.dumps(result, indent=2, **options))
    else:
        print(json.dumps(result, separators=(",", ":"), **options))
    return 0
