"""Shared transaction mechanics for candidate rendering and final verification."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from protocol import RECEIPT, validate_node
from runtime_model import canonical_number, section_bodies
from transaction_checks import (REROLL_TYPES, check_inventory_step, effect_available, expected_effect_event,
                                expected_roll_expression, inventory_triggers, operation_event, roll_audit,
                                validate_inventory_operation)
from transaction_store import (JSON_LIMIT, digest, pending_write, prepared_manifest, read_bounded, read_existing,
                               read_json, read_status, transaction_folder, tx_path, validate_roll_record, write_durable)
from v4_core import (ADVENTURE_SECTIONS, CHARACTER_SECTIONS, SAVE_SECTIONS, ValidationError,
                     _sections, catalog_definition, check_reward_truth, currency_events, field, format_item_grants,
                     identified_projection, inventory_events, item_definition, item_truth_definition,
                     item_curse_status, parse_equipment, parse_item_effect_ledger, parse_item_truth_registry,
                     parse_items, parse_reward_item_truths, reward_grants, reward_markers)


def _gold(sections: dict[str, str]) -> int:
    return canonical_number(field(sections["Currency"], "GP", "character sheet"), "GP", "character sheet",
                            maximum=1_000_000_000)


def gp(data: bytes) -> int:
    return _gold(section_bodies(data.decode("utf-8"), CHARACTER_SECTIONS, "character sheet"))


def _roll_gp(sheet: bytes | None, *, require_ready: bool = False) -> int | None:
    if sheet is None:
        return None
    sections = section_bodies(sheet.decode("utf-8"), CHARACTER_SECTIONS, "character sheet")
    status = field(sections["Metadata"], "Character status", "character sheet")
    if require_ready and status != "ready":
        raise ValidationError("Only a ready character may make an active check")
    # A character being created may not have a currency section populated yet.
    return None if status == "creating" else _gold(sections)


def sheet_revision(data: bytes, relative: str) -> int:
    metadata = sheet_sections(data, relative)["Metadata"]
    return canonical_number(field(metadata, "Character revision", relative), "Character revision", relative)


def transition(data: bytes) -> dict[str, str]:
    parts = [part.strip() for part in save_field(data, "Last transition").split(";")]
    pairs = [part.split("=", 1) for part in parts]
    if any(len(pair) != 2 or not pair[0] or not pair[1] for pair in pairs):
        raise ValidationError("Last transition must contain exact key=value fields")
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValidationError("Duplicate Last transition field")
    return result


def sheet_sections(data: bytes, relative: str) -> dict[str, str]:
    return _sections(data.decode("utf-8"), f"Character {Path(relative).stem}", CHARACTER_SECTIONS, relative)


def sheet_events(data: bytes, relative: str) -> tuple[int | None, list[tuple[str, str, int]]]:
    return currency_events(sheet_sections(data, relative)["Currency Events"], relative)


def sheet_inventory(data: bytes, relative: str) -> tuple[dict[str, dict[str, object]], dict[str, str], list[dict[str, object]]]:
    sections = sheet_sections(data, relative)
    items = parse_items(sections["Inventory"], relative)
    return items, parse_equipment(sections["Equipment"], items, relative), inventory_events(sections["Inventory Events"], relative)


def _check_inventory_scope(root: Path, overlays: dict[str, bytes], actors, *, closing: bool = False) -> None:
    """Other sheets may change for independent reasons, but their inventories cannot."""
    allowed = {f"characters/{actor}.md" for actor in actors}
    for relative, new_data in overlays.items():
        if not relative.startswith("characters/") or relative in allowed:
            continue
        old_data = read_existing(root, relative)
        if old_data is None:
            continue
        if sheet_inventory(old_data, relative) != sheet_inventory(new_data, relative):
            raise ValidationError(f"Unrelated inventory changed: {relative}")
        if closing and sheet_sections(old_data, relative)["Awards"] != sheet_sections(new_data, relative)["Awards"]:
            raise ValidationError(f"Unrelated Awards changed: {relative}")


def save_sections(data: bytes) -> dict[str, str]:
    return _sections(data.decode("utf-8"), "Save", SAVE_SECTIONS, "SAVE.md")


def save_field(data: bytes, key: str) -> str:
    """Match the validator's section and whitespace rules without rewriting the document."""
    return field(save_sections(data)["Metadata"], key, "SAVE.md")


def save_number(data: bytes, key: str) -> int:
    return canonical_number(save_field(data, key), key, "SAVE.md")


def check_receipt_save(root: Path, folder: Path, manifest: dict) -> None:
    """Bind a historical receipt to its own committed state, not today's campaign."""
    raw = read_existing(root, f"transactions/{folder.name}/new/SAVE.md")
    if raw is None or digest(raw) != manifest["files"]["SAVE.md"]["new"]:
        raise ValidationError(f"Changed transaction copy: {folder.name}/new/SAVE.md")
    save = save_sections(raw)
    candidate = manifest["candidate"]
    for key, label in (("campaign_id", "Campaign ID"), ("save_revision", "Save revision"),
                       ("configuration_revision", "Campaign configuration revision"),
                       ("workflow_stage", "Workflow stage"), ("campaign_status", "Campaign status"),
                       ("active_adventure", "Active adventure"), ("adventure_candidate", "Adventure candidate")):
        if str(candidate[key]) != field(save["Metadata"], label, "SAVE.md"):
            raise ValidationError(f"Transaction receipt differs from SAVE.md: {folder.name}/{key}")
    if (candidate["configuration_status"] == "setup-required") != (candidate["campaign_status"] == "setup-required"):
        raise ValidationError(f"Transaction configuration status differs from SAVE.md: {folder.name}")
    counts = {
        "character_count": len(re.findall(r"(?m)^- Character: ", save["Player Characters"])),
        "completed_adventures": len(re.findall(r"(?m)^- Adventure: ", save["Adventure Ledger"])),
        "item_truth_count": len(parse_item_truth_registry(save["DM Private State"])),
        "item_effect_event_count": len(parse_item_effect_ledger(save["DM Private State"])),
    }
    if any(candidate[key] != number for key, number in counts.items()):
        raise ValidationError(f"Transaction receipt counts differ from SAVE.md: {folder.name}")


def save_truths(data: bytes) -> dict[str, dict[str, object]]:
    return parse_item_truth_registry(save_sections(data)["DM Private State"])


def save_item_effects(data: bytes) -> list[dict[str, object]]:
    return parse_item_effect_ledger(save_sections(data)["DM Private State"])


def validate_identification_change(root: Path, folder: Path, overlays: dict[str, bytes], actor: str, item_id: str,
                                   outcome: str, attempt: dict[str, object]) -> None:
    old_save = read_existing(root, "SAVE.md")
    if old_save is None:
        raise ValidationError("Identification needs SAVE.md")
    owner_ids: list[str] = []
    for character_id in re.findall(r"(?m)^- Character: (pc-[a-z0-9-]+) \|", old_save.decode("utf-8")):
        relative = f"characters/{character_id}.md"
        character_data = read_existing(root, relative)
        assert character_data is not None
        owned_items, _equipment, _events = sheet_inventory(character_data, relative)
        if item_id in owned_items:
            owner_ids.append(character_id)
    if actor not in owner_ids:
        raise ValidationError("Identification requires an owned unidentified item")
    before_truths, after_truths = save_truths(old_save), save_truths(overlays["SAVE.md"])
    if item_id not in before_truths or item_id not in after_truths or before_truths[item_id]["knowledge"] != "unidentified":
        raise ValidationError("Identification lacks an unresolved Item Truth")
    if set(before_truths) != set(after_truths):
        raise ValidationError("Identification cannot add or remove Item Truth entries")
    for truth_id in before_truths:
        if item_truth_definition(before_truths[truth_id]) != item_truth_definition(after_truths[truth_id]):
            raise ValidationError("Identification cannot rewrite true item properties")
        expected_attempts = list(before_truths[truth_id]["attempts"])
        if truth_id == item_id:
            expected_attempts.append(attempt)
        if after_truths[truth_id]["attempts"] != expected_attempts:
            raise ValidationError("Identification attempt history is not append-only")
        expected_knowledge = "identified" if truth_id == item_id and outcome == "success" else before_truths[truth_id]["knowledge"]
        if after_truths[truth_id]["knowledge"] != expected_knowledge:
            raise ValidationError("Identification knowledge status mismatch")
    changed_owners = owner_ids if outcome == "success" else [actor]
    _check_inventory_scope(root, overlays, changed_owners)
    expected_event = {"tx": folder.name, "op": f"identify-{outcome}", "item": item_id, "change": 0, "peer": None}
    for owner in changed_owners:
        relative = f"characters/{owner}.md"
        old_character = read_existing(root, relative)
        assert old_character is not None
        if relative not in overlays:
            raise ValidationError("Party-wide identification must update every owning sheet")
        before_items, before_equipment, before_events = sheet_inventory(old_character, relative)
        after_items, after_equipment, after_events = sheet_inventory(overlays[relative], relative)
        if before_items[item_id]["identification"] != "unidentified":
            raise ValidationError("Identification requires an unidentified item")
        if before_equipment != after_equipment:
            raise ValidationError("Identification cannot equip or unequip the item")
        if after_events != before_events + [expected_event]:
            raise ValidationError("Identification needs one exact Inventory Event per owning sheet")
        if set(before_items) != set(after_items):
            raise ValidationError("Identification cannot add or remove inventory items")
        for existing_id in before_items:
            if int(before_items[existing_id]["quantity"]) != int(after_items[existing_id]["quantity"]):
                raise ValidationError("Identification cannot change item quantity")
            if existing_id != item_id and before_items[existing_id] != after_items[existing_id]:
                raise ValidationError("Identification changed an unrelated item")
        if outcome == "failure":
            if before_items[item_id] != after_items[item_id]:
                raise ValidationError("Failed identification revealed or changed the item")
        elif item_definition(after_items[item_id]) != identified_projection(
                after_truths[item_id], item_curse_status(item_id, owner, after_truths[item_id],
                                                         save_item_effects(overlays["SAVE.md"]))):
            raise ValidationError("Successful identification does not reveal exact Item Truth")


def _roll_bytes(data: dict) -> bytes:
    return (json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def _receipt(folder: Path, record: dict, index: int) -> dict:
    event = {"transaction": folder.name, "index": index + 1, "baseline": record["baseline"],
             "configuration_revision": record["configuration_revision"], "save_revision": record["save_revision"],
             "check": record["checks"][index], "roll": record["rolls"][index]}
    return {"event": event, "sha256": digest(_roll_bytes(event))}


def recorded_rolls(root: Path, folder: Path, *, resume: Callable[[dict], None] | None = None,
                   recover_receipt: bool = False) -> dict | None:
    """Verify the entire chain before resuming its final interrupted publication."""
    record, pending = roll_publication_plan(root, folder, resume=resume, recover_receipt=recover_receipt)
    for destination, data in pending:
        write_durable(destination, data, resume=True)
    return record


def roll_publication_plan(root: Path, folder: Path, *, resume: Callable[[dict], None] | None = None,
                          recover_receipt: bool = False) -> tuple[dict | None, list[tuple[Path, bytes]]]:
    """Check a possible publication without writing, even if recovery is requested."""
    pending = []
    path = tx_path(root, folder, "rolls.json")
    status_path = tx_path(root, folder, "status")
    status = read_status(root, folder)
    receipts = sorted(p.name for p in folder.glob("roll-*.json"))
    resumable = resume is not None and status in {None, "rolled"}
    temps = list(folder.glob("roll-*.json.tmp-v4"))
    if temps:
        expected = f"roll-{len(receipts) + 1:02d}.json"
        if (not resumable or not recover_receipt or len(temps) != 1 or
                temps[0].name != expected + ".tmp-v4"):
            raise ValidationError("Interrupted roll receipt requires explicit recovery; never silently reroll")
        receipts.append(expected)
    if not receipts:
        if path.exists() or tx_path(root, folder, "rolls.json.tmp-v4").exists() or status == "rolled":
            raise ValidationError("Missing independent durable roll receipt")
        return None, pending
    if len(receipts) > 24 or receipts != [f"roll-{i + 1:02d}.json" for i in range(len(receipts))]:
        raise ValidationError("Roll receipt sequence mismatch")
    record = None
    for index, name in enumerate(receipts):
        member = name + ".tmp-v4" if temps and index == len(receipts) - 1 else name
        receipt = read_json(tx_path(root, folder, member))
        validate_node(receipt, RECEIPT, "receipt")
        event = receipt["event"]
        if record is None:
            record = {key: event[key] for key in ("baseline", "configuration_revision", "save_revision")}
            record.update(rolls=[], checks=[])
        record["rolls"].append(event["roll"])
        record["checks"].append(event["check"])
        if _roll_bytes(receipt) != _roll_bytes(_receipt(folder, record, index)):
            raise ValidationError("Roll receipt checksum or attribution mismatch")
    assert record is not None
    validate_roll_record(record)
    prior = read_json(path) if path.exists() else None
    if prior is not None:
        validate_roll_record(prior)
    publish = prior is None or _roll_bytes(prior) != _roll_bytes(record)
    if publish:
        # Only the very last aggregation step may be interrupted. Never replace
        # an existing same-length package whose contents have changed.
        prefix = {**record, "rolls": record["rolls"][:-1], "checks": record["checks"][:-1]}
        interrupted = prior == prefix if len(receipts) > 1 else prior is None
        if not resumable or not interrupted:
            raise ValidationError("Durable roll record differs from sealed receipt")
    elif temps or tx_path(root, folder, "rolls.json.tmp-v4").exists():
        raise ValidationError("Unexpected temporary roll file; preserved for inspection")
    if status in {"prepared", "committed"}:
        manifest = prepared_manifest(root, folder)
        if digest(read_bounded(path, JSON_LIMIT)) != manifest["roll_sha256"] or manifest["proposal"]["rolls"] != record["rolls"]:
            raise ValidationError("Durable roll record changed after preparation")
    if resumable and (recover_receipt or publish or status is None or tx_path(root, folder, "status.tmp-v4").exists()):
        # Receipt, aggregate and status are published serially. Two simultaneous
        # temps or a status preceding its aggregate cannot come from this writer.
        status_pending = pending_write(status_path, b"rolled\n")
        if publish and (status_pending or (temps and tx_path(root, folder, "rolls.json.tmp-v4").exists())):
            raise ValidationError("Conflicting temporary files during roll recovery")
        _check_roll_baseline(root, record)
        assert resume is not None
        resume(record)
        if temps:
            index = len(receipts) - 1
            target = tx_path(root, folder, receipts[index])
            data = _roll_bytes(_receipt(folder, record, index))
            if target.exists() or not pending_write(target, data):
                raise ValidationError("Interrupted roll receipt changed during recovery")
            pending.append((target, data))
        if publish:
            data = _roll_bytes(record)
            pending_write(path, data)
            pending.append((path, data))
        if status is None or status_pending:
            pending.append((status_path, b"rolled\n"))
    return record, pending


def _check_roll_baseline(root: Path, record: dict) -> None:
    revisions = (record["configuration_revision"], record["save_revision"])
    save = read_existing(root, "SAVE.md")
    if save is None or record["baseline"] != {name: digest(read_existing(root, name)) for name in ("CAMPAIGN.md", "SAVE.md")}:
        raise ValidationError("Recorded roll baseline changed")
    if revisions != (save_number(save, "Campaign configuration revision"), save_number(save, "Save revision")):
        raise ValidationError("Recorded roll revision changed")
    for check in record["checks"]:
        if check["actor"] is not None:
            current = read_existing(root, f"characters/{check['actor']}.md")
            if not current or digest(current) != check["sheet_sha256"] or _roll_gp(current) != check["gp"]:
                raise ValidationError("Recorded actor sheet changed after roll")


def _roll_params(roll: dict) -> tuple[str, str, int, str]:
    return roll["expression"], roll["mode"], roll["dc"], roll.get("visibility", "public")


def _is_rolled_consumption(mechanic: dict | None, record: dict) -> bool:
    """The same actor can spend a consumable as the cost of a public check."""
    if not mechanic or mechanic.get("type") != "inventory-change" or len(record["rolls"]) != 1:
        return False
    operations = mechanic.get("operations")
    if not isinstance(operations, list) or len(operations) != 1:
        return False
    operation = validate_inventory_operation(operations[0])
    check = record["checks"][0]
    return (check["type"] == "check" and record["rolls"][0].get("visibility", "public") == "public"
            and operation["op"] == "use" and operation["quantity_change"] < 0
            and operation["actor"] == check["actor"])


def _reroll_context(root: Path, origin: str, actor: str | None, resolution: str | None,
                    check_type: str | None, params: tuple[str, str, int, str] | None) -> tuple[int, int, str, str]:
    if (not isinstance(origin, str) or re.fullmatch(r"[0-9]{8}", origin) is None or
            not isinstance(actor, str) or re.fullmatch(r"pc-[a-z0-9-]+", actor) is None or
            not isinstance(resolution, str) or re.fullmatch(r"r-[1-9][0-9]*", resolution) is None):
        raise ValidationError("Invalid reroll attribution")
    save = read_existing(root, "SAVE.md")
    current = transition(save)
    if current.get("origin-tx") != origin or current.get("resolution") != resolution or current.get("paid-reroll") != "available":
        raise ValidationError("Only immediately previous available resolution may be rerolled")
    origin_folder = transaction_folder(root, origin)
    if read_status(root, origin_folder) != "committed":
        raise ValidationError("Origin resolution was not committed")
    manifest = prepared_manifest(root, origin_folder)
    record = recorded_rolls(root, origin_folder)
    if (not record or len(record["rolls"]) != 1 or current.get("roll") != record["rolls"][0]["id"] or
            manifest["files"]["SAVE.md"]["new"] != digest(save) or
            manifest["candidate"].get("save_revision") != save_number(save, "Save revision")):
        raise ValidationError("Origin roll does not match the immediately preceding saved transition")
    check, roll = record["checks"][0], record["rolls"][0]
    if (check["actor"] != actor or check["resolution"] != resolution or check["gp"] is None or
            roll.get("visibility", "public") != "public"):
        raise ValidationError("Reroll requires the original public actor and resolution")
    origin_mechanic = manifest["proposal"].get("mechanic")
    if check["type"] == "check" and (origin_mechanic is None or _is_rolled_consumption(origin_mechanic, record)):
        expected_type = "paid-reroll"
    elif (check["type"] == "item-identification" and origin_mechanic and
          origin_mechanic.get("type") == "item-identification" and origin_mechanic.get("mode") == "check" and
          origin_mechanic.get("outcome") == "failure" and roll["total"] < roll["dc"]):
        expected_type = "item-identification-reroll"
    else:
        raise ValidationError("This check cannot be rerolled")
    if check_type is not None and check_type != expected_type:
        raise ValidationError("Reroll type differs from origin")
    if params is not None and params != _roll_params(roll):
        raise ValidationError("Reroll must repeat the same expression, mode, DC and visibility")
    relative = f"characters/{actor}.md"
    current_sheet = read_existing(root, relative)
    actor_files = manifest["files"].get(relative)
    if actor_files is not None:
        before = read_existing(root, f"transactions/{origin}/old/{relative}")
        if before is None or digest(before) != actor_files["old"] or digest(before) != check["sheet_sha256"] or gp(before) != check["gp"]:
            raise ValidationError("Origin pre-roll sheet mismatch")
    expected_current = actor_files["new"] if actor_files is not None else check["sheet_sha256"]
    if current_sheet is None or digest(current_sheet) != expected_current:
        raise ValidationError("Origin outcome sheet is not the current sheet")
    before_gp, current_gp = check["gp"], gp(current_sheet)
    if before_gp < 10 or current_gp < 10:
        raise ValidationError("Hero lacks 10 GP without old outcome income")
    return before_gp, current_gp, roll["id"], expected_type


def precheck_reroll(root: Path, origin: str, actor: str | None, resolution: str | None) -> tuple[int, int, str]:
    return _reroll_context(root, origin, actor, resolution, None, None)[:3]


def assert_recorded_rolls(root: Path, folder: Path, proposal: dict) -> None:
    record = recorded_rolls(root, folder)
    if record is None:
        if proposal["rolls"]:
            raise ValidationError("Dice rolls must first be durably recorded with the roll operation")
        return
    if record["rolls"] != proposal["rolls"]:
        raise ValidationError("Proposal rolls differ from durable roll record")
    if (record["configuration_revision"] != proposal["expected_configuration_revision"] or
            record["save_revision"] != proposal["expected_save_revision"]):
        raise ValidationError("Recorded roll was made against another revision")
    _check_roll_baseline(root, record)


def validate_triggered_inventory_operations(root: Path, folder: Path, overlays: dict[str, bytes],
                                            baseline_save: bytes, next_save: bytes,
                                            operations: list[dict]) -> None:
    before_truths, after_truths = save_truths(baseline_save), save_truths(next_save)
    if not set(before_truths) <= set(after_truths):
        raise ValidationError("Triggered inventory change cannot remove Item Truth entries")
    for item_id in before_truths:
        if before_truths[item_id] != after_truths[item_id]:
            raise ValidationError("Triggered inventory change cannot rewrite Item Truth")
    signatures = [(item["actor"], item["op"], item["item"], item["peer"]) for item in operations]
    if len(signatures) != len(set(signatures)):
        raise ValidationError("Duplicate triggered inventory operation")
    for operation in operations:
        if operation["op"] not in {"transfer-in", "transfer-out"}:
            continue
        counterpart = "transfer-out" if operation["op"] == "transfer-in" else "transfer-in"
        expected = (operation["peer"], counterpart, operation["item"], operation["actor"], -operation["quantity_change"])
        if sum((candidate["actor"], candidate["op"], candidate["item"], candidate["peer"],
                candidate["quantity_change"]) == expected for candidate in operations) != 1:
            raise ValidationError("Triggered inventory transfer is not atomic")
    for actor in {operation["actor"] for operation in operations}:
        relative = f"characters/{actor}.md"
        old_data = read_existing(root, relative)
        if old_data is None or relative not in overlays:
            raise ValidationError("Triggered inventory operation needs every changed actor sheet")
        before_items, before_equipment, before_events = sheet_inventory(old_data, relative)
        after_items, after_equipment, after_events = sheet_inventory(overlays[relative], relative)
        actor_operations = [operation for operation in operations if operation["actor"] == actor]
        if after_events != before_events + [operation_event(folder.name, operation) for operation in actor_operations]:
            raise ValidationError("Triggered Inventory Events do not match operations")
        deltas: dict[str, int] = {}
        expected_equipment = dict(before_equipment)
        for operation in actor_operations:
            item_id, action = operation["item"], operation["op"]
            available = (int(before_items[item_id]["quantity"]) if item_id in before_items else 0) + deltas.get(item_id, 0)
            if action in {"discard", "transfer-out", "use", "equip", "unequip"} and available <= 0:
                raise ValidationError("Triggered inventory operation references an unowned item")
            if action in {"acquire", "transfer-in"} and item_id not in after_items:
                raise ValidationError("Triggered inventory addition lacks an item card")
            truth = before_truths.get(item_id) or after_truths.get(item_id)
            if (before_items.get(item_id) or after_items.get(item_id, {})).get("identification") == "unidentified" and truth is None:
                raise ValidationError("Triggered unidentified item lacks Item Truth")
            active_binding = (truth["binding"] if truth is not None and
                              item_curse_status(item_id, actor, truth, save_item_effects(baseline_save)) == "active" else "none")
            if action == "unequip" and active_binding == "equipped":
                raise ValidationError("Active equipped curse blocks unequip")
            if action in {"discard", "transfer-out"} and active_binding == "possessed":
                raise ValidationError("Active possessed curse blocks removal or transfer")
            check_inventory_step(available, operation, expected_equipment)
            deltas[item_id] = deltas.get(item_id, 0) + operation["quantity_change"]
            if action == "equip":
                if item_id in expected_equipment or item_id not in after_items:
                    raise ValidationError("Cannot equip missing or already equipped item")
                expected_equipment[item_id] = str(after_items[item_id]["slot"])
            elif action == "unequip":
                if item_id not in expected_equipment:
                    raise ValidationError("Cannot unequip inactive item")
                del expected_equipment[item_id]
        if after_equipment != expected_equipment:
            raise ValidationError("Triggered equipment changes do not match operations")
        for item_id in set(before_items) | set(after_items) | set(deltas):
            before_quantity = int(before_items[item_id]["quantity"]) if item_id in before_items else 0
            after_quantity = int(after_items[item_id]["quantity"]) if item_id in after_items else 0
            if after_quantity != before_quantity + deltas.get(item_id, 0) or after_quantity < 0:
                raise ValidationError("Triggered inventory quantity does not match operations")
            if item_id in before_items and item_id in after_items:
                before_definition, after_definition = item_definition(before_items[item_id]), item_definition(after_items[item_id])
                if item_id in deltas and item_id in after_truths:
                    before_definition.pop("curse_status", None)
                    after_definition.pop("curse_status", None)
                if before_definition != after_definition:
                    raise ValidationError("Triggered inventory operation changed an existing definition")
            if after_quantity == 0 and item_id in after_items:
                raise ValidationError("Zero-quantity item must be removed")
        if any(operation["op"] in {"equip", "unequip"} for operation in actor_operations):
            if sheet_sections(old_data, relative)["Base Statistics"] != sheet_sections(overlays[relative], relative)["Base Statistics"]:
                raise ValidationError("Equipment change cannot rewrite Base Statistics")
    added_truths = set(after_truths) - set(before_truths)
    acquired_unknown: set[str] = set()
    for operation in operations:
        if operation["op"] != "acquire":
            continue
        relative = f"characters/{operation['actor']}.md"
        before_items, _before_equipment, _before_events = sheet_inventory(read_existing(root, relative), relative)
        after_items, _after_equipment, _after_events = sheet_inventory(overlays[relative], relative)
        item_id = operation["item"]
        if item_id not in before_items and after_items[item_id]["identification"] == "unidentified":
            acquired_unknown.add(item_id)
    if added_truths != {item_id for item_id in acquired_unknown if item_id not in before_truths}:
        raise ValidationError("New Item Truth must belong to a triggered unidentified acquisition")
    for item_id in added_truths:
        if after_truths[item_id]["knowledge"] != "unidentified" or after_truths[item_id]["attempts"]:
            raise ValidationError("New Item Truth must start unidentified without attempts")
    _check_transfer_definitions(root, overlays, operations, before_truths)


def check_curse_projection(relative: str, before: bytes, after: bytes, item_id: str,
                           truth: dict, events: list[dict]) -> None:
    actor = Path(relative).stem
    items, equipment, history = sheet_inventory(before, relative)
    item = items.get(item_id)
    if item is not None and item["identification"] == "identified":
        item["curse_status"] = item_curse_status(item_id, actor, truth, events)
    if sheet_inventory(after, relative) != (items, equipment, history):
        raise ValidationError(f"Curse change may only update the projected curse status: {relative}")


def _verified_audit(root: Path, folder: Path, proposal: dict, next_save: bytes) -> dict[str, str]:
    record = recorded_rolls(root, folder)
    if record is None or record["rolls"] != proposal["rolls"]:
        raise ValidationError("Missing or inconsistent durable roll record")
    _check_roll_baseline(root, record)
    mechanic = proposal.get("mechanic", {})
    kind = "check" if _is_rolled_consumption(mechanic, record) else mechanic.get("type", "check")
    for check, roll in zip(record["checks"], record["rolls"]):
        if (kind != check["type"] or check["origin_transaction"] != mechanic.get("origin_transaction") or
                (kind != "check" and (mechanic.get("actor"), mechanic.get("resolution")) !=
                 (check["actor"], check["resolution"]))):
            raise ValidationError("Mechanic differs from recorded check type, actor or resolution")
        if kind in REROLL_TYPES:
            _reroll_context(root, check["origin_transaction"], check["actor"], check["resolution"],
                            kind, _roll_params(roll))
    audit = roll_audit(record, folder.name)
    actual = transition(next_save)
    if any(actual.get(k) != v for k, v in audit.items()):
        raise ValidationError("Transition differs from durable roll audit")
    if any(re.fullmatch(r"roll[0-9]+-.+", key) and key not in audit for key in actual):
        raise ValidationError("Extra numbered fields in durable roll audit")
    if kind == "check" and any(actual.get(key, "none") != "none"
                               for key in ("old-roll", "reroll-cost", "origin-tx") if key not in audit):
        raise ValidationError("Unexpected reroll attribution in durable roll audit")
    return audit


@dataclass(frozen=True)
class MechanicContext:
    root: Path
    folder: Path
    proposal: dict
    overlays: dict[str, bytes]
    audit: dict[str, str]
    baseline_save: bytes

    @property
    def next_save(self) -> bytes:
        return self.overlays["SAVE.md"]

    @property
    def mechanic(self) -> dict:
        return self.proposal["mechanic"]


def _check_paid_reroll(context: MechanicContext) -> None:
    root = context.root
    folder = context.folder
    proposal = context.proposal
    overlays = context.overlays
    audit = context.audit
    next_save = context.next_save
    mechanic = context.mechanic
    if set(mechanic) != {"type", "origin_transaction", "actor", "resolution", "new_outcome_gp_effect", "new_outcome_gp_reason"}:
        raise ValidationError("Invalid paid-reroll mechanic fields")
    origin, actor, resolution = mechanic["origin_transaction"], mechanic["actor"], mechanic["resolution"]
    delta = mechanic["new_outcome_gp_effect"]
    if type(delta) is not int or abs(delta) > 1_000_000 or not isinstance(mechanic["new_outcome_gp_reason"], str) or not mechanic["new_outcome_gp_reason"].strip():
        raise ValidationError("New outcome GP effect needs an explicit reason")
    character = f"characters/{actor}.md"
    if character not in overlays or len(proposal["rolls"]) != 1:
        raise ValidationError("Reroll needs changed actor sheet and recorded new roll")
    before_gp, current_gp, original_roll = precheck_reroll(root, origin, actor, resolution)
    next_last = transition(next_save)
    if any(next_last.get(key) != expected for key, expected in {
            "origin-tx": origin, "resolution": resolution, "old-roll": original_roll,
            "roll": proposal["rolls"][0]["id"], "paid-reroll": "used", "reroll-cost": "10 GP"}.items()):
        raise ValidationError("New transition lacks paid-reroll audit")
    old_current = read_existing(root, character)
    assert old_current is not None
    old_opening, old_events = sheet_events(old_current, character)
    new_opening, new_events = sheet_events(overlays[character], character)
    expected = [(folder.name, "origin-reversal", before_gp - current_gp),
                (folder.name, "reroll-fee", -10), (folder.name, "reroll-outcome", delta)]
    if new_opening != old_opening or new_events != old_events + expected:
        raise ValidationError("Reroll requires separate reversal, 10 GP fee and new effect events")
    if gp(overlays[character]) != before_gp - 10 + delta:
        raise ValidationError("Reroll final GP differs from separately logged events")


def _check_item_identification(context: MechanicContext) -> None:
    root = context.root
    folder = context.folder
    proposal = context.proposal
    overlays = context.overlays
    audit = context.audit
    next_save = context.next_save
    mechanic = context.mechanic
    mode = mechanic.get("mode")
    if mode == "check":
        expected_fields = {"type", "mode", "actor", "item", "approach", "check", "modifier", "dc", "outcome", "resolution"}
        if set(mechanic) != expected_fields:
            raise ValidationError("Invalid checked item-identification fields")
        actor, item_id, approach = mechanic["actor"], mechanic["item"], mechanic["approach"]
        check, modifier, dc = mechanic["check"], mechanic["modifier"], mechanic["dc"]
        outcome, resolution = mechanic["outcome"], mechanic["resolution"]
        if (not isinstance(actor, str) or re.fullmatch(r"pc-[a-z0-9-]+", actor) is None or
                not isinstance(item_id, str) or re.fullmatch(r"item-[0-9]{4,}", item_id) is None or
                not isinstance(approach, str) or re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", approach) is None or
                not isinstance(check, str) or not check.strip() or ";" in check or len(check) > 200 or
                type(modifier) is not int or abs(modifier) > 1000 or type(dc) is not int or not 0 <= dc <= 100000 or
                outcome not in {"success", "failure"} or not isinstance(resolution, str) or
                re.fullmatch(r"r-[1-9][0-9]*", resolution) is None or len(proposal["rolls"]) != 1):
            raise ValidationError("Invalid checked item-identification values")
        roll = proposal["rolls"][0]
        if roll["expression"] != expected_roll_expression(modifier) or roll["dc"] != dc:
            raise ValidationError("Identification roll differs from declared modifier/DC")
        expected_outcome = "success" if roll["total"] >= dc else "failure"
        if outcome != expected_outcome:
            raise ValidationError("Identification outcome differs from recorded roll")
        expected_transition = {"actor": actor, "item": item_id, "identification": outcome,
                               "resolution": resolution, "roll": roll["id"],
                               "paid-reroll": "available" if outcome == "failure" else "unavailable"}
        if outcome == "failure":
            expected_transition["origin-tx"] = folder.name
        if transition(next_save) != {**audit, **expected_transition}:
            raise ValidationError("Identification transition audit mismatch")
        attempt = {"tx": folder.name, "actor": actor, "approach": approach, "mode": "check", "check": check,
                   "modifier": modifier, "dc": dc, "resolution": resolution, "roll": roll["id"],
                   "outcome": outcome, "reroll_of": None}
    elif mode == "automatic":
        expected_fields = {"type", "mode", "actor", "item", "approach", "automatic_rule"}
        if set(mechanic) != expected_fields:
            raise ValidationError("Invalid automatic item-identification fields")
        actor, item_id, approach = mechanic["actor"], mechanic["item"], mechanic["approach"]
        rule = mechanic["automatic_rule"]
        if (not isinstance(actor, str) or re.fullmatch(r"pc-[a-z0-9-]+", actor) is None or
                not isinstance(item_id, str) or re.fullmatch(r"item-[0-9]{4,}", item_id) is None or
                not isinstance(approach, str) or re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", approach) is None or
                not isinstance(rule, str) or not rule.strip() or ";" in rule or len(rule) > 500 or proposal["rolls"]):
            raise ValidationError("Invalid automatic item-identification values")
        if transition(next_save) != {"actor": actor, "item": item_id, "identification": "success", "automatic": approach}:
            raise ValidationError("Automatic identification transition audit mismatch")
        outcome = "success"
        attempt = {"tx": folder.name, "actor": actor, "approach": approach, "mode": "automatic", "check": "none",
                   "modifier": None, "dc": None, "resolution": "none", "roll": "none",
                   "outcome": "success", "reroll_of": None}
    else:
        raise ValidationError("Invalid item-identification mode")
    validate_identification_change(root, folder, overlays, actor, item_id, outcome, attempt)


def _check_item_identification_reroll(context: MechanicContext) -> None:
    root = context.root
    folder = context.folder
    proposal = context.proposal
    overlays = context.overlays
    audit = context.audit
    next_save = context.next_save
    mechanic = context.mechanic
    expected_fields = {"type", "origin_transaction", "actor", "item", "resolution", "outcome"}
    if set(mechanic) != expected_fields or len(proposal["rolls"]) != 1:
        raise ValidationError("Invalid item-identification-reroll fields")
    origin, actor, item_id = mechanic["origin_transaction"], mechanic["actor"], mechanic["item"]
    resolution, outcome = mechanic["resolution"], mechanic["outcome"]
    if outcome not in {"success", "failure"}:
        raise ValidationError("Invalid identification reroll outcome")
    before_gp, current_gp, original_roll_id = precheck_reroll(root, origin, actor, resolution)
    origin_manifest = prepared_manifest(root, transaction_folder(root, origin))
    origin_mechanic = origin_manifest["proposal"].get("mechanic", {})
    if (origin_mechanic.get("type") != "item-identification" or origin_mechanic.get("mode") != "check" or
            origin_mechanic.get("outcome") != "failure" or origin_mechanic.get("actor") != actor or
            origin_mechanic.get("item") != item_id or origin_mechanic.get("resolution") != resolution):
        raise ValidationError("Only a failed identification may be rerolled")
    original_roll = origin_manifest["proposal"]["rolls"][0]
    roll = proposal["rolls"][0]
    if (roll["expression"], roll["mode"], roll["dc"]) != (
            original_roll["expression"], original_roll["mode"], original_roll["dc"]):
        raise ValidationError("Identification reroll must repeat the same check")
    expected_outcome = "success" if roll["total"] >= roll["dc"] else "failure"
    if outcome != expected_outcome:
        raise ValidationError("Identification reroll outcome differs from recorded roll")
    expected_transition = {"origin-tx": origin, "resolution": resolution, "old-roll": original_roll_id,
                           "roll": roll["id"], "paid-reroll": "used", "reroll-cost": "10 GP",
                           "actor": actor, "item": item_id, "identification": outcome}
    if transition(next_save) != {**audit, **expected_transition}:
        raise ValidationError("Identification reroll transition audit mismatch")
    relative = f"characters/{actor}.md"
    if relative not in overlays:
        raise ValidationError("Identification reroll needs the actor sheet")
    old_character = read_existing(root, relative)
    assert old_character is not None
    old_opening, old_events = sheet_events(old_character, relative)
    new_opening, new_events = sheet_events(overlays[relative], relative)
    expected_currency = [(folder.name, "origin-reversal", before_gp - current_gp),
                         (folder.name, "reroll-fee", -10), (folder.name, "reroll-outcome", 0)]
    if new_opening != old_opening or new_events != old_events + expected_currency or gp(overlays[relative]) != before_gp - 10:
        raise ValidationError("Identification reroll requires an exact 10 GP fee audit")
    attempt = {"tx": folder.name, "actor": actor, "approach": origin_mechanic["approach"], "mode": "check",
               "check": origin_mechanic["check"], "modifier": origin_mechanic["modifier"],
               "dc": origin_mechanic["dc"], "resolution": resolution, "roll": roll["id"],
               "outcome": outcome, "reroll_of": origin}
    validate_identification_change(root, folder, overlays, actor, item_id, outcome, attempt)


def _check_item_effect(context: MechanicContext) -> None:
    root = context.root
    folder = context.folder
    proposal = context.proposal
    overlays = context.overlays
    audit = context.audit
    baseline_save = context.baseline_save
    next_save = context.next_save
    mechanic = context.mechanic
    expected_fields = {"type", "actor", "item", "effect", "trigger", "mode", "modifier", "outcome",
                       "resolution", "application", "hint", "inventory_operations"}
    if set(mechanic) != expected_fields or not isinstance(mechanic["inventory_operations"], list):
        raise ValidationError("Invalid item-effect mechanic fields")
    actor, item_id, effect_id = mechanic["actor"], mechanic["item"], mechanic["effect"]
    trigger, mode, modifier = mechanic["trigger"], mechanic["mode"], mechanic["modifier"]
    outcome, resolution = mechanic["outcome"], mechanic["resolution"]
    operations = [validate_inventory_operation(operation) for operation in mechanic["inventory_operations"]]
    if (not isinstance(actor, str) or re.fullmatch(r"pc-[a-z0-9-]+", actor) is None or
            not isinstance(item_id, str) or not isinstance(effect_id, str) or
            not isinstance(mechanic["application"], str) or not isinstance(mechanic["hint"], str)):
        raise ValidationError("Invalid item-effect mechanic values")
    before_truths, after_truths = save_truths(baseline_save), save_truths(next_save)
    truth = after_truths.get(item_id)
    if truth is None or effect_id not in truth["effects"]:
        raise ValidationError("Item effect references missing Item Truth/Effect ID")
    effect = truth["effects"][effect_id]
    if trigger != effect["trigger"] or mode != effect["resolution"]:
        raise ValidationError("Item effect trigger/resolution differs from Item Truth")
    selected_effect: str
    selected_hint: str
    roll_id = "none"
    if mode == "automatic":
        if modifier is not None or outcome != "automatic" or resolution != "none" or proposal["rolls"]:
            raise ValidationError("Invalid automatic item-effect resolution")
        selected_effect, selected_hint = str(effect["automatic_effect"]), str(effect["automatic_hint"])
    else:
        if (type(modifier) is not int or abs(modifier) > 1000 or outcome not in {"success", "failure"} or
                not isinstance(resolution, str) or re.fullmatch(r"r-[1-9][0-9]*", resolution) is None or
                len(proposal["rolls"]) != 1):
            raise ValidationError("Invalid saving-throw item-effect resolution")
        roll = proposal["rolls"][0]
        if (roll.get("visibility") != "dm" or roll["expression"] != expected_roll_expression(modifier) or
                roll["dc"] != effect["dc"]):
            raise ValidationError("Hidden item-effect roll differs from declared modifier/DC")
        expected_outcome = "success" if roll["total"] >= effect["dc"] else "failure"
        if outcome != expected_outcome:
            raise ValidationError("Item-effect outcome differs from hidden durable roll")
        selected_effect = str(effect[f"{outcome}_effect"])
        selected_hint = str(effect[f"{outcome}_hint"])
        roll_id = str(roll["id"])
    if mechanic["application"] != selected_effect or mechanic["hint"] != selected_hint:
        raise ValidationError("Applied item effect or hint differs from Item Truth")
    if not 0 <= len(operations) <= 64:
        raise ValidationError("Invalid item-effect inventory operation count")
    if operations:
        if any(operation["item"] != item_id for operation in operations):
            raise ValidationError("Item-effect inventory operations must concern the triggering item")
        validate_triggered_inventory_operations(root, folder, overlays, baseline_save, next_save, operations)
    elif before_truths != after_truths:
        raise ValidationError("Non-inventory item effect cannot change Item Truth")
    trigger_matches = {
        "acquire": {"acquire"}, "equip": {"equip"}, "use": {"use"}, "unequip": {"unequip"},
        "possess": {"acquire", "transfer-in"},
    }
    if trigger in trigger_matches and not any(operation["actor"] == actor and operation["item"] == item_id and
                                               operation["op"] in trigger_matches[trigger] for operation in operations):
        raise ValidationError("Item effect lacks its triggering inventory operation")
    if trigger not in trigger_matches and operations:
        raise ValidationError("Non-inventory item trigger cannot carry inventory operations")
    before_events, after_events = save_item_effects(baseline_save), save_item_effects(next_save)
    for operation in operations:
        subject = operation["actor"]
        triggers = inventory_triggers(operation["op"])
        if subject == actor and trigger in triggers:
            continue
        if any(other["trigger"] in triggers and effect_available(other, item_id, subject, after_events)
               for other in truth["effects"].values()):
            raise ValidationError("Another inventory trigger requires its own item-effect mechanic")
    _check_inventory_scope(root, overlays, {actor} | {operation["actor"] for operation in operations})
    actor_relative = f"characters/{actor}.md"
    if actor_relative not in overlays:
        raise ValidationError("Item effect must update the affected character sheet")
    old_character = read_existing(root, actor_relative)
    assert old_character is not None
    before_actor_sections = sheet_sections(old_character, actor_relative)
    after_actor_sections = sheet_sections(overlays[actor_relative], actor_relative)
    effect_sections = ("Abilities and Proficiencies", "Combat", "Resources", "Conditions and Effects",
                       "Currency", "Features", "Actions and Attacks", "Spells", "Relationships")
    old_save_sections, new_save_sections = save_sections(baseline_save), save_sections(next_save)
    if (not any(before_actor_sections[name] != after_actor_sections[name] for name in effect_sections) and
            not any(old_save_sections[name] != new_save_sections[name]
                    for name in ("Current Scenes", "Active Combat", "Active World State"))):
        raise ValidationError("Item effect did not change functional character or world state")
    trigger_event = expected_effect_event(folder.name, "trigger", actor, item_id, effect_id, trigger,
                                          outcome, resolution, roll_id)
    expected_new_events = [trigger_event]
    if effect["activates_curse"] and item_curse_status(item_id, actor, truth, before_events) == "latent":
        expected_new_events.append(expected_effect_event(folder.name, "activate", actor, item_id, effect_id,
                                                         trigger, "active", resolution, roll_id))
    if after_events != before_events + expected_new_events:
        raise ValidationError("Item Effect Ledger does not match the triggered effect")
    if not operations:
        check_curse_projection(actor_relative, old_character, overlays[actor_relative], item_id, truth, after_events)
    if not effect_available(effect, item_id, actor, before_events):
        raise ValidationError("Item effect frequency forbids another trigger")
    expected_transition = {"actor": actor, "item": item_id, "item-effect": effect_id, "trigger": trigger,
                           "outcome": outcome, "visibility": "dm"}
    if mode == "save":
        expected_transition.update({"resolution": resolution, "roll": roll_id})
    if transition(next_save) != {**audit, **expected_transition}:
        raise ValidationError("Hidden item-effect transition audit mismatch")


def _check_item_curse_removal(context: MechanicContext) -> None:
    folder = context.folder
    proposal = context.proposal
    overlays = context.overlays
    audit = context.audit
    baseline_save = context.baseline_save
    next_save = context.next_save
    mechanic = context.mechanic
    mode = mechanic.get("mode")
    common = {"type", "mode", "actor", "item", "outcome"}
    expected = common | ({"approach", "check", "modifier", "dc", "resolution"} if mode == "check" else
                         {"approach", "automatic_rule"} if mode == "automatic" else set())
    if set(mechanic) != expected:
        raise ValidationError("Invalid item-curse-removal fields")
    actor, item_id, outcome = mechanic["actor"], mechanic["item"], mechanic["outcome"]
    if (not isinstance(actor, str) or re.fullmatch(r"pc-[a-z0-9-]+", actor) is None or
            not isinstance(item_id, str) or not isinstance(mechanic.get("approach"), str) or
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", mechanic["approach"]) is None):
        raise ValidationError("Invalid curse-removal attribution")
    before_truths, after_truths = save_truths(baseline_save), save_truths(next_save)
    if before_truths != after_truths or item_id not in before_truths:
        raise ValidationError("Curse removal cannot rewrite or invent Item Truth")
    truth = before_truths[item_id]
    before_events, after_events = save_item_effects(baseline_save), save_item_effects(next_save)
    if (truth["cursed"] != "yes" or item_curse_status(item_id, actor, truth, before_events) != "active" or
            f"characters/{actor}.md" not in overlays):
        raise ValidationError("Curse removal requires an active curse and affected sheet")
    roll_id = "none"
    resolution = "none"
    if mode == "check":
        if (truth["removal_mode"] != "check" or mechanic["check"] != truth["removal_check"] or
                mechanic["dc"] != truth["removal_dc"] or not isinstance(mechanic["check"], str)):
            raise ValidationError("Curse-removal check differs from Item Truth")
        modifier, resolution = mechanic["modifier"], mechanic["resolution"]
        if (type(modifier) is not int or abs(modifier) > 1000 or outcome not in {"success", "failure"} or
                not isinstance(resolution, str) or re.fullmatch(r"r-[1-9][0-9]*", resolution) is None or
                len(proposal["rolls"]) != 1):
            raise ValidationError("Invalid checked curse removal")
        roll = proposal["rolls"][0]
        if roll.get("visibility", "public") != "public" or roll["expression"] != expected_roll_expression(modifier) or roll["dc"] != truth["removal_dc"]:
            raise ValidationError("Curse-removal roll differs from Item Truth")
        if outcome != ("success" if roll["total"] >= truth["removal_dc"] else "failure"):
            raise ValidationError("Curse-removal outcome differs from durable roll")
        roll_id = str(roll["id"])
    elif mode == "automatic":
        if (truth["removal_mode"] != "automatic" or mechanic["automatic_rule"] != truth["removal_rule"] or
                outcome != "success" or proposal["rolls"]):
            raise ValidationError("Invalid automatic curse removal")
    else:
        raise ValidationError("Invalid curse-removal mode")
    new_events: list[dict[str, object]] = []
    if outcome == "success":
        operation = "end" if truth["removal_scope"] == "actor" else "cleanse"
        new_events.append(expected_effect_event(folder.name, operation, actor, item_id, "curse", "rule",
                                                "ended" if operation == "end" else "removed", resolution, roll_id))
    if after_events != before_events + new_events:
        raise ValidationError("Curse-removal ledger audit mismatch")
    expected_transition = {"actor": actor, "item": item_id, "curse-removal": outcome, "mode": mode}
    if mode == "check":
        expected_transition.update({"resolution": resolution, "roll": roll_id,
                                    "paid-reroll": "unavailable"})
    else:
        expected_transition["automatic"] = str(mechanic["approach"])
    if transition(next_save) != {**audit, **expected_transition}:
        raise ValidationError("Curse-removal transition audit mismatch")


def _check_inventory_change(context: MechanicContext) -> None:
    root = context.root
    folder = context.folder
    overlays = context.overlays
    baseline_save = context.baseline_save
    next_save = context.next_save
    mechanic = context.mechanic
    if set(mechanic) != {"type", "operations"} or not isinstance(mechanic["operations"], list) or not 1 <= len(mechanic["operations"]) <= 64:
        raise ValidationError("Invalid inventory-change mechanic fields")
    operations = [validate_inventory_operation(operation) for operation in mechanic["operations"]]
    before_truths, after_truths = save_truths(baseline_save), save_truths(next_save)
    before_effects, after_effects = save_item_effects(baseline_save), save_item_effects(next_save)
    if before_effects != after_effects:
        raise ValidationError("Inventory change cannot rewrite Item Effect Ledger")
    if not set(before_truths) <= set(after_truths):
        raise ValidationError("Inventory change cannot remove Item Truth entries")
    for item_id in before_truths:
        if before_truths[item_id] != after_truths[item_id]:
            raise ValidationError("Inventory change cannot rewrite Item Truth")
    signatures = [(item["actor"], item["op"], item["item"], item["peer"]) for item in operations]
    if len(signatures) != len(set(signatures)):
        raise ValidationError("Duplicate inventory operation")
    for operation in operations:
        if operation["op"] not in {"transfer-in", "transfer-out"}:
            continue
        counterpart = "transfer-out" if operation["op"] == "transfer-in" else "transfer-in"
        expected = (operation["peer"], counterpart, operation["item"], operation["actor"], -operation["quantity_change"])
        if sum((candidate["actor"], candidate["op"], candidate["item"], candidate["peer"], candidate["quantity_change"]) == expected
               for candidate in operations) != 1:
            raise ValidationError("Inventory transfer is not atomic")
    actors = {operation["actor"] for operation in operations}
    _check_inventory_scope(root, overlays, actors)
    for actor in actors:
        relative = f"characters/{actor}.md"
        old_data = read_existing(root, relative)
        if old_data is None or relative not in overlays:
            raise ValidationError("Inventory operation needs every changed actor sheet")
        before_items, before_equipment, before_events = sheet_inventory(old_data, relative)
        after_items, after_equipment, after_events = sheet_inventory(overlays[relative], relative)
        actor_operations = [operation for operation in operations if operation["actor"] == actor]
        expected_events = before_events + [operation_event(folder.name, operation) for operation in actor_operations]
        if after_events != expected_events:
            raise ValidationError("Inventory Events do not match proposed operations")
        deltas: dict[str, int] = {}
        expected_equipment = dict(before_equipment)
        for operation in actor_operations:
            item_id, action = operation["item"], operation["op"]
            available = (int(before_items[item_id]["quantity"]) if item_id in before_items else 0) + deltas.get(item_id, 0)
            if action in {"discard", "transfer-out", "use", "equip", "unequip"} and available <= 0:
                raise ValidationError("Inventory operation references an unowned item")
            current_item = before_items.get(item_id) or after_items.get(item_id)
            if current_item is not None and current_item["identification"] == "unidentified" and item_id not in before_truths and item_id not in after_truths:
                raise ValidationError("Unidentified inventory operation lacks Item Truth")
            truth = before_truths.get(item_id) or after_truths.get(item_id)
            trigger_names = inventory_triggers(action)
            if truth is not None and any(effect["trigger"] in trigger_names and
                                         effect_available(effect, item_id, actor, before_effects)
                                         for effect in truth["effects"].values()):
                raise ValidationError("Inventory operation with a defined trigger requires item-effect mechanic")
            active_binding = (truth["binding"] if truth is not None and
                              item_curse_status(item_id, actor, truth, before_effects) == "active" else "none")
            if action == "unequip" and active_binding == "equipped":
                raise ValidationError("Active equipped curse blocks unequip")
            if action in {"discard", "transfer-out"} and active_binding == "possessed":
                raise ValidationError("Active possessed curse blocks removal or transfer")
            if action in {"acquire", "transfer-in"} and item_id not in after_items:
                raise ValidationError("Inventory addition lacks an item card")
            check_inventory_step(available, operation, expected_equipment)
            deltas[item_id] = deltas.get(item_id, 0) + operation["quantity_change"]
            if action == "equip":
                if item_id in expected_equipment or item_id not in after_items:
                    raise ValidationError("Cannot equip missing or already equipped item")
                expected_equipment[item_id] = str(after_items[item_id]["slot"])
            elif action == "unequip":
                if item_id not in expected_equipment:
                    raise ValidationError("Cannot unequip inactive item")
                del expected_equipment[item_id]
        if after_equipment != expected_equipment:
            raise ValidationError("Equipment changes do not match inventory operations")
        for item_id in set(before_items) | set(after_items) | set(deltas):
            before_quantity = int(before_items[item_id]["quantity"]) if item_id in before_items else 0
            after_quantity = int(after_items[item_id]["quantity"]) if item_id in after_items else 0
            if after_quantity != before_quantity + deltas.get(item_id, 0) or after_quantity < 0:
                raise ValidationError("Inventory quantity does not match operations")
            if item_id in before_items and item_id in after_items and item_definition(before_items[item_id]) != item_definition(after_items[item_id]):
                raise ValidationError("Existing item definition changed")
            if after_quantity == 0 and item_id in after_items:
                raise ValidationError("Zero-quantity item must be removed")
        if any(operation["op"] in {"equip", "unequip"} for operation in actor_operations):
            before_sections = sheet_sections(old_data, relative)
            after_sections = sheet_sections(overlays[relative], relative)
            if before_sections["Base Statistics"] != after_sections["Base Statistics"]:
                raise ValidationError("Equipment change cannot rewrite Base Statistics")
    added_truths = set(after_truths) - set(before_truths)
    acquired_unknown: set[str] = set()
    for operation in operations:
        if operation["op"] != "acquire":
            continue
        relative = f"characters/{operation['actor']}.md"
        before_items, _before_equipment, _before_events = sheet_inventory(read_existing(root, relative), relative)
        after_items, _after_equipment, _after_events = sheet_inventory(overlays[relative], relative)
        item_id = operation["item"]
        if item_id not in before_items and after_items[item_id]["identification"] == "unidentified":
            acquired_unknown.add(item_id)
            if item_id not in after_truths:
                raise ValidationError("Unidentified acquisition lacks Item Truth")
    if added_truths != {item_id for item_id in acquired_unknown if item_id not in before_truths}:
        raise ValidationError("New Item Truth must belong to an acquired unidentified item")
    for item_id in added_truths:
        if after_truths[item_id]["knowledge"] != "unidentified" or after_truths[item_id]["attempts"]:
            raise ValidationError("New Item Truth must start unidentified without attempts")
    _check_transfer_definitions(root, overlays, operations, before_truths)


def _check_transfer_definitions(root: Path, overlays: dict[str, bytes], operations: list[dict],
                                before_truths: dict) -> None:
    for operation in operations:
        if operation["op"] != "transfer-out":
            continue
        source_relative = f"characters/{operation['actor']}.md"
        target_relative = f"characters/{operation['peer']}.md"
        source_items, _source_equipment, _source_events = sheet_inventory(read_existing(root, source_relative), source_relative)
        target_items, _target_after_equipment, _target_after_events = sheet_inventory(overlays[target_relative], target_relative)
        item_id = operation["item"]
        definition = catalog_definition if item_id in before_truths else item_definition
        if item_id not in source_items or item_id not in target_items or definition(source_items[item_id]) != definition(target_items[item_id]):
            raise ValidationError("Transferred item definition changed")


def _check_adventure_close(context: MechanicContext) -> None:
    root = context.root
    folder = context.folder
    overlays = context.overlays
    baseline_save = context.baseline_save
    next_save = context.next_save
    mechanic = context.mechanic
    if set(mechanic) != {"type", "adventure_id", "result"}:
        raise ValidationError("Invalid adventure-close mechanic fields")
    adventure_id, result = mechanic["adventure_id"], mechanic["result"]
    if result not in {"success", "failure", "abandon"} or save_field(baseline_save, "Active adventure") != adventure_id:
        raise ValidationError("Only active adventure may be closed")
    if (save_field(next_save, "Active adventure") != "none" or
            save_field(next_save, "Workflow stage") not in {"between-adventures", "complete"}):
        raise ValidationError("Adventure closure did not clear active stage")
    if not re.search(rf"(?m)^- Adventure: {re.escape(adventure_id)} \| result: {result} \| reward: granted \|", next_save.decode("utf-8")):
        raise ValidationError("Adventure reward ledger missing")
    if re.search(rf"(?m)^- Adventure: {re.escape(adventure_id)} \|", baseline_save.decode("utf-8")):
        raise ValidationError("Adventure was already rewarded")
    scenario_bytes = read_existing(root, f"adventures/{adventure_id}.md")
    assert scenario_bytes is not None
    scenario = _sections(scenario_bytes.decode("utf-8"), f"Adventure {adventure_id}",
                         ADVENTURE_SECTIONS, f"adventures/{adventure_id}.md")
    participants = [item.strip() for item in field(scenario["Metadata"], "Participants", f"adventures/{adventure_id}.md").split(",")]
    _check_inventory_scope(root, overlays, participants, closing=True)
    _check_reward_scope(root, overlays, participants)
    grants = reward_grants(scenario["Rewards"], participants, f"adventures/{adventure_id}.md")
    reward_items = parse_items(scenario["Reward Items"], f"adventures/{adventure_id}.md", reward=True)
    reward_truths = parse_reward_item_truths(scenario["Reward Item Truths"], f"adventures/{adventure_id}.md")
    before_truths, after_truths = save_truths(baseline_save), save_truths(next_save)
    granted_truth_ids = {item_id for character_id in participants
                         for item_id in grants[(result, character_id)]["items"] if item_id in reward_truths}
    expected_new_truth_ids = granted_truth_ids - set(before_truths)
    if set(after_truths) != set(before_truths) | expected_new_truth_ids:
        raise ValidationError("Adventure reward Item Truth additions do not match granted items")
    for item_id in before_truths:
        if item_id in granted_truth_ids:
            check_reward_truth(item_id, before_truths[item_id], reward_truths[item_id])
        if before_truths[item_id] != after_truths[item_id]:
            raise ValidationError("Adventure reward cannot rewrite Item Truth")
    for item_id in expected_new_truth_ids:
        if after_truths[item_id] != reward_truths[item_id]:
            raise ValidationError("Adventure reward Item Truth differs from approved definition")
    for character_id in participants:
        relative = f"characters/{character_id}.md"
        if relative not in overlays:
            raise ValidationError(f"Rewarded character sheet was not changed: {character_id}")
        before = sheet_sections(read_existing(root, relative), relative)
        after = sheet_sections(overlays[relative], relative)
        grant = grants[(result, character_id)]
        award = (f"- Award: adventure={adventure_id}; result={result}; gp={grant['gp']}; xp={grant['xp']}; "
                 f"items={format_item_grants(grant['items'])}; markers={','.join(grant['markers']) or 'none'}")
        prior = [] if before["Awards"] == "none" else before["Awards"].splitlines()
        if award in prior or sorted(after["Awards"].splitlines()) != sorted(prior + [award]):
            raise ValidationError("Reward event is missing or duplicated")
        if gp(overlays[relative]) != gp(read_existing(root, relative)) + grant["gp"]:
            raise ValidationError("Adventure GP reward was not granted exactly")
        old_opening, old_events = sheet_events(read_existing(root, relative), relative)
        new_opening, new_events = sheet_events(overlays[relative], relative)
        if new_opening != old_opening or new_events != old_events + [(folder.name, "adventure-reward", grant["gp"])]:
            raise ValidationError("Adventure GP reward needs one exact currency event")
        old_xp, new_xp = field(before["Identity"], "XP", relative), field(after["Identity"], "XP", relative)
        if old_xp == "not-applicable":
            if grant["xp"] != 0 or new_xp != old_xp:
                raise ValidationError("Milestone level-up is a separate transition")
        elif new_xp != str(int(old_xp) + grant["xp"]):
            raise ValidationError("Adventure XP reward was not granted exactly")
        before_items, before_equipment, before_item_events = sheet_inventory(read_existing(root, relative), relative)
        after_items, after_equipment, after_item_events = sheet_inventory(overlays[relative], relative)
        if before_equipment != after_equipment:
            raise ValidationError("Adventure reward cannot auto-equip an item")
        expected_events = before_item_events + [
            {"tx": folder.name, "op": "reward", "item": item_id, "change": quantity, "peer": None}
            for item_id, quantity in grant["items"].items()
        ]
        if after_item_events != expected_events:
            raise ValidationError("Adventure item reward needs exact Inventory Events")
        for item_id in set(before_items) | set(after_items) | set(grant["items"]):
            before_quantity = int(before_items[item_id]["quantity"]) if item_id in before_items else 0
            after_quantity = int(after_items[item_id]["quantity"]) if item_id in after_items else 0
            expected_quantity = before_quantity + grant["items"].get(item_id, 0)
            if after_quantity != expected_quantity:
                raise ValidationError("Adventure item reward quantity differs from Grant")
            if item_id in grant["items"]:
                definition = reward_items[item_id]
                if item_id in before_items:
                    if not before_items[item_id]["stackable"] or item_definition(before_items[item_id]) != definition:
                        raise ValidationError("Adventure reward cannot replace or duplicate a unique item")
                if item_id not in after_items or item_definition(after_items[item_id]) != definition:
                    raise ValidationError("Adventure reward item definition mismatch")
            elif item_id in before_items and item_id in after_items and before_items[item_id] != after_items[item_id]:
                raise ValidationError("Unrelated inventory item changed during reward")
        before_markers = reward_markers(before["Features"])
        after_markers = reward_markers(after["Features"])
        if (not set(before_markers).isdisjoint(grant["markers"]) or
                sorted(after_markers) != sorted(before_markers + list(grant["markers"]))):
            raise ValidationError("Adventure Features reward IDs were not granted exactly")


_MECHANICS = {
    "paid-reroll": _check_paid_reroll,
    "item-identification": _check_item_identification,
    "item-identification-reroll": _check_item_identification_reroll,
    "item-effect": _check_item_effect,
    "item-curse-removal": _check_item_curse_removal,
    "inventory-change": _check_inventory_change,
    "adventure-close": _check_adventure_close,
}


def _check_reward_scope(root: Path, overlays: dict[str, bytes], recipients=(), payer=None) -> None:
    """Special events require the exact settlement verified by the corresponding mechanic."""
    for relative, data in overlays.items():
        if not relative.startswith("characters/") or Path(relative).stem in recipients:
            continue
        old = read_existing(root, relative)
        if old is None:
            continue
        before, after = sheet_sections(old, relative), sheet_sections(data, relative)
        if before["Features"] != after["Features"] and (
                sorted(reward_markers(before["Features"])) != sorted(reward_markers(after["Features"]))):
            raise ValidationError(f"Unrelated reward markers changed: {relative}")
        if Path(relative).stem != payer and before["Currency Events"] != after["Currency Events"]:
            _, previous = currency_events(before["Currency Events"], relative)
            _, current = currency_events(after["Currency Events"], relative)
            if any(kind != "ordinary" for _, kind, _ in current[len(previous):]):
                raise ValidationError(f"Special currency event lacks matching reward or reroll: {relative}")


def _check_unrolled_transition(save: bytes) -> None:
    # Existing free-form legacy transitions remain valid, as does an explicit roll=none.
    dice_fields = {"roll", "old-roll", "origin-tx", "reroll-cost", "check-type", "dice-mode",
                   "expression", "raw", "modifier", "total"}
    for part in save_field(save, "Last transition").split(";"):
        key, separator, raw = part.strip().partition("=")
        if not separator:
            continue
        if (re.fullmatch(r"roll[0-9]+-.+", key) or
                key in dice_fields and raw != "none" or
                key == "paid-reroll" and raw not in {"none", "unavailable"}):
            raise ValidationError("Transition contains a roll audit without recorded dice")


def check_mechanic(root: Path, folder: Path, proposal: dict, overlays: dict[str, bytes]) -> None:
    audit = _verified_audit(root, folder, proposal, overlays["SAVE.md"]) if proposal["rolls"] else {}
    mechanic = proposal.get("mechanic")
    if not proposal["rolls"]:
        _check_unrolled_transition(overlays["SAVE.md"])
    kind = (mechanic or {}).get("type")
    if kind != "adventure-close":
        payer = mechanic.get("actor") if kind in REROLL_TYPES else None
        _check_reward_scope(root, overlays, payer=payer)
    if mechanic is None:
        return
    check = _MECHANICS.get(mechanic["type"])
    if check is None:
        raise ValidationError("Unknown transaction mechanic")
    baseline_save = read_existing(root, "SAVE.md")
    if baseline_save is None:
        raise ValidationError("Missing SAVE.md")
    check(MechanicContext(root, folder, proposal, overlays, audit, baseline_save))
