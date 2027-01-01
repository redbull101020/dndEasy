"""Build full, revision-linked candidates from approved workshop content."""
from __future__ import annotations

import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

from protocol import WORKSHOPS, validate_intent
from runtime_model import CAMPAIGN_ID, CHARACTER_ID, check_stage_step, field, require
from state_render import (character_sections, checked_text, compact_json, format_item,
                          format_truths, normalized_new_items, normalized_new_truths,
                          replace_scene_field, replace_section, roster_ids, set_field)
from transaction_rules import save_sections
from transaction_store import (JSON_LIMIT, digest, load_json, read_bounded,
                               read_existing, serialized_writer, transaction_folder, tx_path,
                               unfinished_transaction, write_durable)
from v4_core import (CAMPAIGN_SECTIONS, REWARD_ID, SAVE_SECTIONS, _safe_path,
                     format_item_grants, validate)
from workshop_character import build_character


STAGES = {
    "campaign-initialize": ("new",),
    "lore-approve": ("await-lore",),
    "characters-approve": ("await-characters",),
    "story-approve": ("await-story",),
    "adventure-approve": ("await-story", "between-adventures"),
    "settings-finalize": ("await-final-settings",),
    "character-replace": ("between-adventures",),
    "character-level-up": ("between-adventures",),
    "adventure-activate": ("between-adventures",),
}
INITIAL_FIELDS = {
    "Rules edition", "Baseline reference", "Baseline reference access", "Target party size",
    "Starting level", "Ability score method", "HP method", "Allowed character sources",
    "Lines", "Veils", "Ask-before topics", "Stop/pause signal",
}
OUTCOMES = ("success", "failure", "abandon")


def workshop(intent: dict, *, preview: bool = False) -> dict | None:
    actions = intent["mutations"]
    if not any(op["op"] in WORKSHOPS for op in actions):
        return None
    require(len(actions) == 1 and not ({"mechanic", "new_items", "item_truths"} & intent.keys()),
            "Workshop approval must be a separate operation")
    action = actions[0]
    require(intent["transition"] == {"kind": action["op"]}, "Workshop transition mismatch")
    require(preview or action["approved"] is True, "Explicit workshop approval required")
    return action


def _body(text: str) -> str:
    require(text.strip() not in ("", "not-set") and not re.search(r"(?m)^[ \t]*#(?:#)?\s|\r|\x00", text),
            "Invalid workshop text or embedded document heading")
    return text.strip()


def _fields(values: dict) -> str:
    return "\n".join(f"- {key}: {checked_text(str(value), key)}" for key, value in values.items())


def _document(title: str, metadata: dict, blocks: dict) -> str:
    sections = {"Metadata": _fields(metadata), **blocks}
    return f"# {title}\n\n" + "\n\n".join(f"## {k}\n\n{v}" for k, v in sections.items()) + "\n"


def _settings(root: Path, campaign: str, action: dict, metadata: dict) -> str:
    data = action["fields"]
    first = action["op"] == "campaign-initialize"
    if first:
        allowed = INITIAL_FIELDS | {"Roll authority", "Baseline reference SHA-256"}
        require(INITIAL_FIELDS <= data.keys() <= allowed, "Incomplete or unexpected initial settings")
        # An unpinned preview discovers the source. Never replace the caller's
        # approved digest with a new one when the same path has different bytes.
        data = data.copy()
        expected = data.pop("Baseline reference SHA-256", None)
        access = data["Baseline reference access"]
        if access.startswith("local: references/"):
            ref = _safe_path(root, access.removeprefix("local: "))
            reference_hash = digest(read_bounded(ref, 256 * 1024 * 1024))
            if action["approved"] or expected is not None:
                require(expected == reference_hash,
                        "Missing or changed Baseline reference SHA-256. Preview the local file and approve again.")
        else:
            require(expected is None, "Baseline reference SHA-256 is only accepted for a local file")
            reference_hash = "remote-unpinned" if access.startswith("remote: ") else "not-applicable"
        metadata["Baseline reference SHA-256"] = reference_hash
    else:
        # Only fill deferred choices. Earlier approvals and the fixed HP rule are immutable.
        remaining = set(re.findall(r"(?m)^- ([^:\n]+): not-set$", campaign))
        require(data.keys() == remaining, "Final settings must contain exactly the deferred fields")
        metadata["Configuration status"] = "ready"
    for key, value in {**metadata, **data}.items():
        text = checked_text(str(value), key)
        require(text != "not-set", "Missing agreed setting")
        campaign = set_field(campaign, key, text, "CAMPAIGN.md")
    if not first:
        for section, key in (("House Rules", "house_rules"), ("Persistent Rulings", "rulings")):
            campaign = replace_section(campaign, section, _body(action[key]), CAMPAIGN_SECTIONS, "CAMPAIGN.md")
    return campaign


def _rewards(participants: list[dict]) -> str:
    summaries, grants = {}, []
    for outcome in OUTCOMES:
        entries = []
        for person in participants:
            actor, grant = person["actor"], person[outcome]
            description = checked_text(grant["description"], "reward")
            require(";" not in description, "Unexpected reward separator")
            entries.append(f"{actor}={description}")
            items, markers = grant.get("items", {}), grant.get("markers", [])
            require(all(REWARD_ID.fullmatch(key) and key != "none" for key in [*items, *markers]),
                    "Invalid item or marker identifier")
            grants.append(f"- Grant: {outcome} | {actor} | gp={grant['gp']} | xp={grant['xp']} | "
                          f"items={format_item_grants(items)} | markers={','.join(markers) or 'none'}")
        summaries[outcome.title()] = "; ".join(entries)
    return _fields(summaries) + "\n" + "\n".join(grants)


def _adventure(root: Path, save: str, metadata: dict, number: str, action: dict) -> str:
    actors = [p["actor"] for p in action["participants"]]
    roster = roster_ids(save)
    require(actors and len(set(actors)) == len(actors) and set(actors) <= set(roster),
            "Unknown, duplicate or missing adventure participants")
    levels = []
    for actor in actors:
        path = f"characters/{actor}.md"
        sheet = character_sections(read_existing(root, path).decode("utf-8"), actor)
        require(field(sheet["Metadata"], "Character status", path) == "ready", "Participant must be ready")
        level = field(sheet["Identity"], "Class and level", path).split()[-1]
        levels.append(f"{actor}={level}")
    raw = action.get("reward_items", [])
    require(all("quantity" not in item for item in raw), "Grant must specify reward quantity")
    items = normalized_new_items({"new_items": raw})
    truths = normalized_new_truths({"item_truths": action.get("reward_truths", [])})
    return _document(f"Adventure {number}", {
        **metadata, "Adventure ID": number, "Adventure revision": 1, "Participants": ", ".join(actors),
        "Participant levels at draft": ", ".join(levels),
    }, {
        "Player Introduction": _body(action["introduction"]),
        "Objective and Pressure": _fields({"Objective": action["objective"], "Pressure": action["pressure"],
                                           "Difficulty rationale": action["difficulty"]}),
        "Closure": _fields({key.title(): action[key] for key in OUTCOMES}),
        "Rewards": _rewards(action["participants"]),
        "Reward Items": "\n\n".join(format_item(i, 1, reward=True) for i in items.values()) or "none",
        "Reward Item Truths": format_truths(truths),
        "DM Scenario": _body(action["scenario"]),
    })


def _party(root: Path, save: str, campaign: str, action: dict, cid: str, now: str,
           outputs: dict[str, bytes]) -> tuple[str, str]:
    replacing = action["op"] == "character-replace"
    current = roster_ids(save)
    roster = save_sections(save.encode())["Player Characters"]
    if replacing:
        old = action["retire"]
        require(old in current, "Unknown character to retire")
        path = f"characters/{old}.md"
        sheet = read_existing(root, path).decode("utf-8")
        metadata = character_sections(sheet, old)["Metadata"]
        require(field(metadata, "Character status", path) in {"ready", "dead"}, "Cannot retire this character")
        revision = int(field(metadata, "Character revision", path)) + 1
        for key, value in (("Updated at", now), ("Character revision", revision), ("Character status", "retired")):
            sheet = set_field(sheet, key, value, path)
        outputs[path] = sheet.encode()
        new_record = f"- Character: {old} | revision: {revision} | sha256: {digest(outputs[path])}"
        roster = re.sub(rf"(?m)^- Character: {re.escape(old)} \| .+$", lambda _: new_record, roster)
        heroes = [action["hero"]]
    else:
        heroes = action["heroes"]
        require(heroes, "A character batch cannot be empty")
    starting = None if replacing else int(field(campaign, "Starting level", "CAMPAIGN.md"))
    for hero in heroes:
        actor = hero["actor"]
        require(CHARACTER_ID.fullmatch(actor) and actor not in current, "Duplicate or invalid character ID")
        path = f"characters/{actor}.md"
        require(read_existing(root, path) is None, "Character file already exists")
        sheet = build_character(root, actor, cid, now, starting, hero["fields"], hero.get("sections", {}))
        outputs[path] = sheet.encode()
        current.append(actor)
        entry = f"- Character: {actor} | revision: 1 | sha256: {digest(outputs[path])}"
        roster = entry if roster == "none" else roster + "\n" + entry
    save = replace_section(save, "Player Characters", roster, SAVE_SECTIONS, "SAVE.md")
    if replacing:
        scenes = save_sections(save.encode())["Current Scenes"]
        def swap(match):
            return "- Player characters: " + ", ".join(
                actor if member.strip() == old else member.strip() for member in match[1].split(","))
        scenes = re.sub(r"(?m)^- Player characters: (.+)$", swap, scenes)
        return replace_section(save, "Current Scenes", scenes, SAVE_SECTIONS, "SAVE.md"), "between-adventures"
    target = int(field(campaign, "Target party size", "CAMPAIGN.md"))
    save = set_field(save, "Player characters", ", ".join(current), "SAVE.md")
    return save, "await-story" if len(current) == target else "await-characters"


def _open_scene(save: str, scene: dict, *, initial: bool) -> str:
    focus = field(save, "Focus scene", "SAVE.md")
    if initial:
        require(focus == "setup", "Initial setup scene is missing")
        save = set_field(save, "Focus scene", "start", "SAVE.md").replace("### Scene setup\n", "### Scene start\n", 1)
        focus = "start"
    for key in ("Location", "Situation", "Visible entities", "Immediate dangers", "Recent context"):
        text = scene.get(key.lower().replace(" ", "_"), "none")
        save = replace_scene_field(save, focus, key, checked_text(text, key))
    return save


def build(root: Path, baseline: dict, intent: dict, action: dict, now: str,
          *, campaign_id: str | None = None, preview_details: dict | None = None) -> dict[str, bytes]:
    op, stage = action["op"], baseline["workflow_stage"]
    require(baseline["campaign_status"] != "paused", "Campaign is paused")
    require(baseline["campaign_status"] != "ended", "Campaign has ended")
    # A competing approval can advance both stage and revision. Tell the
    # caller to refresh the draft even if the old stage is no longer valid.
    for key in ("save_revision", "configuration_revision"):
        require(baseline[key] == intent["expected_" + key], "Stale workshop revision")
    require(stage in STAGES[op], "Workshop operation is not available at this stage")
    candidate = baseline["adventure_candidate"]
    activating = op in {"settings-finalize", "adventure-activate"}
    require((candidate != "none") == activating, "Expected the approved candidate before activation")
    save = read_existing(root, "SAVE.md").decode("utf-8")
    campaign = read_existing(root, "CAMPAIGN.md").decode("utf-8")
    cid = baseline["campaign_id"]
    if op == "campaign-initialize":
        cid = campaign_id or secrets.token_hex(16)
        require(CAMPAIGN_ID.fullmatch(cid), "Invalid generated campaign ID")
    outputs = {}
    updates = {"Save revision": baseline["save_revision"] + 1, "Updated at": now,
               "Last transition": f"kind={op}", "Campaign ID": cid}
    metadata = {"Format version": 4, "Campaign ID": cid, "Document status": "ready", "Updated at": now}
    following = stage
    if op in {"campaign-initialize", "settings-finalize"}:
        revision = baseline["configuration_revision"] + 1
        settings = {"Campaign ID": cid, "Configuration revision": revision, "Updated at": now,
                    "Last configuration change": op}
        outputs["CAMPAIGN.md"] = _settings(root, campaign, action, settings).encode()
        if (preview_details is not None and op == "campaign-initialize" and
                action["fields"]["Baseline reference access"].startswith("local: references/")):
            preview_details["baseline_reference_sha256"] = settings["Baseline reference SHA-256"]
        updates["Campaign configuration revision"] = revision
        following = "await-lore"
    elif op in {"lore-approve", "story-approve"}:
        if op == "lore-approve":
            label, path, title, following = "Lore", "LORE.md", "Lore", "await-characters"
            blocks = {"Player Introduction": _body(action["introduction"]),
                      "World Constants": _body(action["constants"]),
                      "History and Factions": _body(action["history"]),
                      "Locations and Hooks": _body(action["locations"])}
        else:
            label, path, title = "Story", "CAMPAIGN_STORY.md", "Campaign Story"
            metadata.update({"Starting level": field(campaign, "Starting level", "CAMPAIGN.md"),
                             "Target ending level": action["target_level"], "Planned adventures": len(action["beats"])})
            beats = "\n".join("- Beat: " + checked_text(value, "beat") for value in action["beats"])
            blocks = {"Player Introduction": _body(action["introduction"]), "Campaign Goal": _body(action["goal"]),
                      "Flexible Beats": beats, "Possible Endings": _body(action["endings"])}
        require(read_existing(root, path) is None, "Workshop document already approved")
        text = _document(title, {**metadata, label + " revision": 1},
                         {**blocks, "DM Spoilers": _body(action["spoilers"])})
        outputs[path] = text.encode()
        updates.update({label + " revision": 1, label + " sha256": digest(outputs[path])})
    elif op in {"characters-approve", "character-replace"}:
        save, following = _party(root, save, campaign, action, cid, now, outputs)
    elif op == "character-level-up":
        from level_up import advance
        actor = action["actor"]
        require(actor in roster_ids(save), "Unknown character to level up")
        path = f"characters/{actor}.md"
        sheet, change = advance(read_existing(root, path).decode("utf-8"), action, now)
        outputs[path] = sheet.encode("utf-8")
        revision = change["after"]["character_revision"]
        record = f"- Character: {actor} | revision: {revision} | sha256: {digest(outputs[path])}"
        save, count = re.subn(rf"(?m)^- Character: {re.escape(actor)} \| .+$", lambda _: record, save)
        require(count == 1, "Character roster update failed")
        updates["Last transition"] = f"kind={op}; actor={actor}; level={action['target_level']}"
        if preview_details is not None:
            preview_details["level_up"] = change
    elif op == "adventure-approve":
        require(field(save, "Story sha256", "SAVE.md") != "none", "Approve the campaign story first")
        number = f"{baseline['completed_adventures'] + 1:04d}"
        require(len(number) == 4, "No further adventure number available")
        path = f"adventures/{number}.md"
        require(read_existing(root, path) is None, "Adventure already exists")
        metadata["Save revision at draft"] = baseline["save_revision"]
        outputs[path] = _adventure(root, save, metadata, number, action).encode()
        updates.update({"Adventure candidate": number, "Adventure candidate sha256": digest(outputs[path])})
        following = "await-final-settings" if stage == "await-story" else stage
    if activating:
        require(candidate == action.get("adventure_id", "0001"), "Adventure candidate ID mismatch")
        updates.update({"Adventure candidate": "none", "Adventure candidate sha256": "none",
                        "Active adventure": candidate, "Campaign status": "active",
                        "Active adventure sha256": field(save, "Adventure candidate sha256", "SAVE.md")})
        following = "playable"
        if "scene" in action:
            save = _open_scene(save, action["scene"], initial=op == "settings-finalize")
    check_stage_step(stage, following)
    for key, value in {**updates, "Workflow stage": following}.items():
        save = set_field(save, key, value, "SAVE.md")
    outputs["SAVE.md"] = save.encode()
    return outputs


def read_request(stream) -> dict:
    raw = stream.read(JSON_LIMIT + 1)
    require(0 < len(raw) <= JSON_LIMIT, "Workshop input must fit in one MiB")
    intent = load_json(raw, "workshop")
    validate_intent(intent)
    require(workshop(intent, preview=True) is not None, "Expected a workshop operation")
    return intent


@serialized_writer
def preview(root: Path, intent: dict, *, current: Path | None = None) -> dict:
    """Validate the complete next bootstrap in memory. No draft or transaction is created."""
    validate_intent(intent)
    action = workshop(intent, preview=True)
    require(action is not None, "Expected a workshop operation")
    require(unfinished_transaction(root, current) is None, "Another unfinished transaction")
    baseline = validate(root, check_transactions=False)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # No campaign ID is issued until an approved request reaches the renderer.
    details = {}
    outputs = build(root, baseline, intent, action, now, campaign_id="0" * 32, preview_details=details)
    result = validate(root, overrides=outputs, check_transactions=False)
    from turn_context import assert_bootstrap_available
    assert_bootstrap_available(root, result, outputs)
    return {**{key: result[key] for key in ("status", "configuration_revision", "save_revision",
            "workflow_stage", "character_count", "adventure_candidate", "active_adventure")},
            "preview": True, "operation": action["op"], "targets": sorted(outputs), **details}


@serialized_writer
def submit(root: Path, identifier: str, intent: dict) -> dict:
    """Persist only an approved, preflighted request. Retry the same input after interruptions."""
    from state_commit import commit_intent
    validate_intent(intent)
    require(workshop(intent) is not None, "Expected a workshop operation")
    data = compact_json(intent)
    require(len(data) <= JSON_LIMIT, "Oversized intent")
    folder = transaction_folder(root, identifier, missing=True)
    path = tx_path(root, folder, "intent.json")
    if path.exists():
        require(read_bounded(path, JSON_LIMIT) == data, "Transaction ID conflict: different intent")
    else:
        if folder.exists():
            require(all(p.name == "intent.json.tmp-v4" for p in folder.iterdir()),
                    "Transaction ID conflict: existing package")
        preview(root, intent, current=folder)
        write_durable(path, data, resume=True)
    return commit_intent(root, identifier, expected_intent_sha256=digest(data))
