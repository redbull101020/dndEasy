"""Recoverable, revision-checked multi-document commit for a single v4 writer.

Usage: state_commit.py begin 00000001;
       state_commit.py resolve-check 00000001 --roll-id roll-1 --expression 1d20 --dc 12;
       state_commit.py commit-intent 00000001;
       state_commit.py roll 00000001 --roll-id roll-1 --expression 1d20 --dc 12;
       state_commit.py prepare 00000001; state_commit.py apply 00000001;
       state_commit.py recover 00000001; state_commit.py abort 00000001 --reason ...
Roll writes durable rolls.json before output. Recovery never makes a new roll.
commit-intent consumes transactions/ID/intent.json; low-level prepare consumes
proposal.json and new/<target> produced by the renderer or legacy flow.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path

from dice import parse_expression, roll as dice_roll
from v4_core import (ADVENTURE_SECTIONS, CHARACTER_SECTIONS, SAVE_SECTIONS, ValidationError, _safe_path,
                     _sections, allowed_target, catalog_definition, currency_events, field, format_item_grants,
                     identified_projection, inventory_events, item_definition, item_truth_definition,
                     item_curse_status, parse_equipment, parse_item_effect_ledger, parse_item_truth_registry,
                     parse_items, parse_reward_item_truths, reward_grants, validate)


def digest(data: bytes | None) -> str | None:
    return hashlib.sha256(data).hexdigest() if data is not None else None


def read_existing(root: Path, relative: str) -> bytes | None:
    path = _safe_path(root, relative, allow_missing=True)
    return path.read_bytes() if path.is_file() else None


def pending_write(path: Path, data: bytes) -> bool:
    """Only resume the exact regular file expected from this transaction."""
    temp = path.with_name(path.name + ".tmp-v4")
    try:
        info = temp.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
            getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400) or
            info.st_size != len(data) or temp.read_bytes() != data):
        raise ValidationError(f"Unexpected temporary file; preserved for inspection: {temp}")
    return True


def write_durable(path: Path, data: bytes, *, resume: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp-v4")
    if resume and pending_write(path, data):
        with temp.open("r+b") as stream:
            os.fsync(stream.fileno())
    else:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    os.replace(temp, path)


def transaction_folder(root: Path, identifier: str) -> Path:
    if re.fullmatch(r"[0-9]{8}", identifier) is None:
        raise ValidationError("Transaction ID must contain exactly eight digits")
    return _safe_path(root, f"transactions/{identifier}", directory=True)


def unfinished_transaction(root: Path, current: Path | None = None) -> str | None:
    for other in _safe_path(root, "transactions", directory=True).iterdir():
        if other == current or not other.is_dir() or re.fullmatch(r"[0-9]{8}", other.name) is None:
            continue
        other_status = other / "status"
        if other_status.is_file() and other_status.read_text(encoding="ascii").strip() in {"committed", "aborted"}:
            continue
        return other.name
    return None


def begin(root: Path, identifier: str, *, validate_state: bool = True) -> dict[str, object]:
    if re.fullmatch(r"[0-9]{8}", identifier) is None:
        raise ValidationError("Transaction ID must contain exactly eight digits")
    if validate_state:
        validate(root, check_transactions=False)
    folder = _safe_path(root, f"transactions/{identifier}", allow_missing=True)
    conflict = unfinished_transaction(root, folder)
    if conflict is not None:
        raise ValidationError(f"Another unfinished transaction: {conflict}")
    if folder.exists() and not folder.is_dir():
        raise ValidationError("Transaction path is not a directory")
    folder.mkdir(exist_ok=True)
    status_path = folder / "status"
    status = status_path.read_text(encoding="ascii").strip() if status_path.is_file() else "open"
    if status not in {"open", "rolled", "preparing", "prepared", "committed", "aborted"}:
        raise ValidationError("Invalid transaction status")
    return {"status": status, "transaction": identifier}


def load_proposal(root: Path, folder: Path) -> dict:
    path = _safe_path(root, f"transactions/{folder.name}/proposal.json")
    if path.stat().st_size > 1024 * 1024:
        raise ValidationError("Oversized transaction proposal")
    proposal = json.loads(path.read_text(encoding="utf-8"))
    required = {"expected_configuration_revision", "expected_save_revision", "targets", "rolls", "reason"}
    if not isinstance(proposal, dict) or not required <= set(proposal) or set(proposal) - required - {"mechanic"}:
        raise ValidationError("Invalid proposal shape")
    if type(proposal["expected_configuration_revision"]) is not int or type(proposal["expected_save_revision"]) is not int:
        raise ValidationError("Expected revisions must be integers")
    if not isinstance(proposal["targets"], list) or not proposal["targets"] or len(proposal["targets"]) > 24:
        raise ValidationError("Invalid target list")
    if not isinstance(proposal["reason"], str) or not 1 <= len(proposal["reason"]) <= 1000:
        raise ValidationError("Missing transaction reason")
    validate_rolls(proposal["rolls"])
    if "mechanic" in proposal and not isinstance(proposal["mechanic"], dict):
        raise ValidationError("Invalid mechanic description")
    return proposal


def validate_rolls(rolls: list[dict]) -> None:
    if not isinstance(rolls, list) or len(rolls) > 24:
        raise ValidationError("Invalid rolls list")
    for roll in rolls:
        if (not isinstance(roll, dict) or
                set(roll) not in ({"id", "expression", "mode", "rolls", "total", "dc"},
                                  {"id", "expression", "mode", "rolls", "total", "dc", "visibility"})):
            raise ValidationError("Invalid recorded roll")
        if "visibility" in roll and roll["visibility"] != "dm":
            raise ValidationError("Invalid recorded roll visibility")
        if not isinstance(roll["id"], str) or re.fullmatch(r"roll-[1-9][0-9]*", roll["id"]) is None:
            raise ValidationError("Invalid Roll ID")
        if not isinstance(roll["rolls"], list) or any(type(value) is not int for value in roll["rolls"]):
            raise ValidationError("Invalid dice values")
        if type(roll["total"]) is not int or type(roll["dc"]) is not int:
            raise ValidationError("Invalid roll total/DC")
        expression = roll["expression"]
        mode = roll["mode"]
        match = re.fullmatch(r"([1-9][0-9]*)d([1-9][0-9]*)([+-][0-9]+)?", expression) if isinstance(expression, str) else None
        if match is None or mode not in {"normal", "advantage", "disadvantage"}:
            raise ValidationError("Invalid recorded dice expression/mode")
        count, sides = int(match.group(1)), int(match.group(2))
        modifier = int(match.group(3) or "0")
        if count > 100 or not 2 <= sides <= 10000 or abs(modifier) > 10000 or not 0 <= roll["dc"] <= 100000:
            raise ValidationError("Recorded roll exceeds dice limits")
        values = roll["rolls"]
        if mode == "normal":
            expected_count, kept = count, values
        else:
            if count != 1 or sides != 20:
                raise ValidationError("Advantage/disadvantage only apply to 1d20")
            expected_count = 2
            kept = [max(values)] if mode == "advantage" and values else [min(values)] if values else []
        if len(values) != expected_count or any(not 1 <= value <= sides for value in values) or sum(kept) + modifier != roll["total"]:
            raise ValidationError("Recorded dice values/total are inconsistent")
    if len({item["id"] for item in rolls}) != len(rolls):
        raise ValidationError("Duplicate Roll ID")


def target_list(proposal: dict) -> list[str]:
    targets = proposal["targets"]
    if any(not isinstance(item, str) or not allowed_target(item) for item in targets):
        raise ValidationError("Forbidden transaction target")
    if len(targets) != len(set(targets)) or "SAVE.md" not in targets:
        raise ValidationError("SAVE.md is mandatory and targets must be unique")
    return sorted(targets, key=lambda item: item != "SAVE.md")


def value(data: bytes, key: str) -> str:
    found = re.findall(rb"(?m)^- " + re.escape(key.encode("ascii")) + rb": (.+)$", data)
    if len(found) != 1:
        raise ValidationError(f"Missing or duplicate {key} in transaction data")
    return found[0].decode("utf-8")


def gp(data: bytes) -> int:
    raw = value(data, "GP")
    if re.fullmatch(r"0|[1-9][0-9]*", raw) is None:
        raise ValidationError("Invalid GP in character sheet")
    return int(raw)


def _roll_gp(sheet: bytes | None) -> int | None:
    # A character being created may not have a currency section populated yet.
    return None if sheet is None or value(sheet, "Character status") == "creating" else gp(sheet)


def transition(data: bytes) -> dict[str, str]:
    parts = [part.strip() for part in value(data, "Last transition").split(";")]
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


def save_sections(data: bytes) -> dict[str, str]:
    return _sections(data.decode("utf-8"), "Save", SAVE_SECTIONS, "SAVE.md")


def save_truths(data: bytes) -> dict[str, dict[str, object]]:
    return parse_item_truth_registry(save_sections(data)["DM Private State"])


def save_item_effects(data: bytes) -> list[dict[str, object]]:
    return parse_item_effect_ledger(save_sections(data)["DM Private State"])


def expected_roll_expression(modifier: int) -> str:
    return "1d20" if modifier == 0 else f"1d20{modifier:+d}"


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


def operation_event(transaction: str, operation: dict) -> dict[str, object]:
    return {"tx": transaction, "op": operation["op"], "item": operation["item"],
            "change": operation["quantity_change"], "peer": operation["peer"]}


def validate_inventory_operation(operation: object) -> dict:
    if not isinstance(operation, dict) or set(operation) != {"actor", "op", "item", "quantity_change", "peer"}:
        raise ValidationError("Invalid inventory operation shape")
    actor, action, item_id, change, peer = (operation["actor"], operation["op"], operation["item"],
                                            operation["quantity_change"], operation["peer"])
    if (not isinstance(actor, str) or re.fullmatch(r"pc-[a-z0-9-]+", actor) is None or
            not isinstance(item_id, str) or re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", item_id) is None or
            type(change) is not int or abs(change) > 1_000_000_000 or
            peer is not None and (not isinstance(peer, str) or re.fullmatch(r"pc-[a-z0-9-]+", peer) is None)):
        raise ValidationError("Invalid inventory operation values")
    if action in {"acquire"}:
        valid = change > 0 and peer is None
    elif action in {"discard"}:
        valid = change < 0 and peer is None
    elif action == "use":
        valid = change <= 0 and peer is None
    elif action in {"equip", "unequip"}:
        valid = change == 0 and peer is None
    elif action in {"transfer-in", "transfer-out"}:
        valid = ((action == "transfer-in" and change > 0) or (action == "transfer-out" and change < 0)) and peer is not None and peer != actor
    else:
        valid = False
    if not valid:
        raise ValidationError("Invalid inventory operation semantics")
    return operation


CHECK_TYPES = {"check", "item-identification", "item-effect", "item-curse-removal"}
REROLL_TYPES = {"paid-reroll", "item-identification-reroll"}


def _roll_bytes(data: dict) -> bytes:
    return (json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def _roll_path(root: Path, folder: Path, name: str) -> Path:
    return _safe_path(root, f"transactions/{folder.name}/{name}", allow_missing=True)


def _receipt(folder: Path, record: dict, index: int) -> dict:
    event = {"transaction": folder.name, "index": index + 1, "baseline": record["baseline"],
             "configuration_revision": record["configuration_revision"], "save_revision": record["save_revision"],
             "check": record["checks"][index], "roll": record["rolls"][index]}
    return {"event": event, "sha256": digest(_roll_bytes(event))}


def _persist_roll(root: Path, folder: Path, record: dict) -> None:
    """Seal an individual result before publishing the package or returning dice."""
    index = len(record["rolls"]) - 1
    receipt = _roll_path(root, folder, f"roll-{index + 1:02d}.json")
    if receipt.exists():
        raise ValidationError("Roll receipt already exists; retry the same Roll ID")
    write_durable(receipt, _roll_bytes(_receipt(folder, record, index)))
    write_durable(_roll_path(root, folder, "rolls.json"), _roll_bytes(record))
    write_durable(_roll_path(root, folder, "status"), b"rolled\n")


def _roll_json(path: Path) -> dict:
    if not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ValidationError("Missing or oversized roll record")
    result = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(result, dict):
        raise ValidationError("Malformed roll record")
    return result


def recorded_rolls(root: Path, folder: Path, *, resume: bool = False) -> dict | None:
    """Read through the individual receipts. A torn aggregate can only be rebuilt from them."""
    path = _roll_path(root, folder, "rolls.json")
    status_path = _roll_path(root, folder, "status")
    status = status_path.read_text(encoding="ascii").strip() if status_path.exists() else None
    receipts = sorted(p.name for p in folder.glob("roll-*.json"))
    if any(folder.glob("roll-*.json.tmp-v4")):
        raise ValidationError("Interrupted roll receipt requires inspection; never silently reroll")
    if not receipts:
        if path.exists() or path.with_name("rolls.json.tmp-v4").exists() or status == "rolled":
            raise ValidationError("Missing independent durable roll receipt")
        return None
    if len(receipts) > 24 or receipts != [f"roll-{i + 1:02d}.json" for i in range(len(receipts))]:
        raise ValidationError("Roll receipt sequence mismatch")
    record = None
    for index, name in enumerate(receipts):
        receipt = _roll_json(_roll_path(root, folder, name))
        event = receipt.get("event")
        if not isinstance(event, dict) or not {"baseline", "configuration_revision", "save_revision", "roll", "check"} <= set(event):
            raise ValidationError("Invalid roll receipt")
        if record is None:
            record = {key: event[key] for key in ("baseline", "configuration_revision", "save_revision")}
            record.update(rolls=[], checks=[])
        record["rolls"].append(event["roll"])
        record["checks"].append(event["check"])
        if _roll_bytes(receipt) != _roll_bytes(_receipt(folder, record, index)):
            raise ValidationError("Roll receipt checksum or attribution mismatch")
    assert record is not None
    validate_rolls(record["rolls"])
    prior = _roll_json(path) if path.exists() else None
    if prior is not None:
        validate_rolls(prior.get("rolls"))
    resumable = resume and status in {None, "rolled"}
    if prior is None or _roll_bytes(prior) != _roll_bytes(record):
        # Only the very last aggregation step may be interrupted. Never replace
        # an existing same-length package whose contents have changed.
        prefix = {**record, "rolls": record["rolls"][:-1], "checks": record["checks"][:-1]}
        interrupted = prior == prefix if len(receipts) > 1 else prior is None
        if not resumable or not interrupted:
            raise ValidationError("Durable roll record differs from sealed receipt")
        _check_roll_baseline(root, record)
        write_durable(path, _roll_bytes(record), resume=True)
    if status in {"prepared", "committed"}:
        manifest = prepared_manifest(root, folder)
        if digest(path.read_bytes()) != manifest["roll_sha256"] or manifest["proposal"]["rolls"] != record["rolls"]:
            raise ValidationError("Durable roll record changed after preparation")
    if resumable and (status is None or (folder / "status.tmp-v4").exists()):
        _check_roll_baseline(root, record)
        write_durable(status_path, b"rolled\n", resume=True)
    return record


def _check_roll_baseline(root: Path, record: dict) -> None:
    revisions = (record["configuration_revision"], record["save_revision"])
    save = read_existing(root, "SAVE.md")
    if save is None or record["baseline"] != {name: digest(read_existing(root, name)) for name in ("CAMPAIGN.md", "SAVE.md")}:
        raise ValidationError("Recorded roll baseline changed")
    if revisions != (int(value(save, "Campaign configuration revision")), int(value(save, "Save revision"))):
        raise ValidationError("Recorded roll revision changed")
    for check in record["checks"]:
        if check["actor"] is not None:
            current = read_existing(root, f"characters/{check['actor']}.md")
            if not current or digest(current) != check["sheet_sha256"] or _roll_gp(current) != check["gp"]:
                raise ValidationError("Recorded actor sheet changed after roll")


def _roll_params(roll: dict) -> tuple[str, str, int, str]:
    return roll["expression"], roll["mode"], roll["dc"], roll.get("visibility", "public")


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
    if read_existing(root, f"transactions/{origin}/status") != b"committed\n":
        raise ValidationError("Origin resolution was not committed")
    manifest = prepared_manifest(root, origin_folder)
    record = recorded_rolls(root, origin_folder)
    if (not record or len(record["rolls"]) != 1 or current.get("roll") != record["rolls"][0]["id"] or
            manifest["files"]["SAVE.md"]["new"] != digest(save) or
            manifest["candidate"].get("save_revision") != int(value(save, "Save revision"))):
        raise ValidationError("Origin roll does not match the immediately preceding saved transition")
    check, roll = record["checks"][0], record["rolls"][0]
    if (check["actor"] != actor or check["resolution"] != resolution or check["gp"] is None or
            roll.get("visibility", "public") != "public"):
        raise ValidationError("Reroll requires the original public actor and resolution")
    origin_mechanic = manifest["proposal"].get("mechanic")
    if check["type"] == "check" and origin_mechanic is None:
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


def roll_once(root: Path, folder: Path, roll_id: str, expression: str, mode: str, dc: int,
              reroll_origin: str | None, actor: str | None, resolution: str | None,
              visibility: str = "public", check_type: str | None = None) -> dict:
    if re.fullmatch(r"roll-[1-9][0-9]*", roll_id) is None or type(dc) is not int or not 0 <= dc <= 100000:
        raise ValidationError("Invalid roll ID/DC")
    parsed = parse_expression(expression)
    if mode not in {"normal", "advantage", "disadvantage"} or visibility not in {"public", "dm"}:
        raise ValidationError("Invalid dice mode or visibility")
    if mode != "normal" and (parsed.count, parsed.sides) != (1, 20):
        raise ValidationError("Advantage/disadvantage require 1d20")
    if resolution is not None and re.fullmatch(r"r-[1-9][0-9]*", resolution) is None:
        raise ValidationError("Invalid roll resolution")
    params = (parsed.normalized, mode, dc, visibility)
    no_pc = actor == "none"
    if no_pc:
        if reroll_origin is not None or check_type not in {None, "check"}:
            raise ValidationError("This check requires a player character")
        actor = None
    status_path = _roll_path(root, folder, "status")
    status = status_path.read_text(encoding="ascii").strip() if status_path.is_file() else None
    if status == "aborted":
        raise ValidationError("An aborted roll cannot be reused")
    record = recorded_rolls(root, folder, resume=True)
    if any((folder / name).exists() for name in ("rolls.json.tmp-v4", "status.tmp-v4")):
        raise ValidationError("Interrupted durable roll write requires inspection; never silently reroll")
    if record is not None:
        if status not in {"prepared", "committed"}:
            _check_roll_baseline(root, record)
        for previous, check in zip(record["rolls"], record["checks"]):
            if previous["id"] == roll_id:
                if (_roll_params(previous) != params or check["origin_transaction"] != reroll_origin or
                        ((actor is not None or no_pc) and actor != check["actor"]) or
                        (resolution is not None and resolution != check["resolution"]) or
                        (check_type is not None and check_type != check["type"])):
                    raise ValidationError("Roll ID was already used with other parameters")
                return previous
    if status not in {None, "rolled"}:
        raise ValidationError("Dice roll cannot be added to this package status")
    conflict = unfinished_transaction(root, folder)
    if conflict is not None:
        raise ValidationError(f"Another unfinished transaction: {conflict}")
    current_save = read_existing(root, "SAVE.md")
    assert current_save is not None
    fast = value(current_save, "Workflow stage") in {"playable", "playing"}
    baseline = validate(root, turn=fast, check_transactions=False)
    if record is None:
        record = {"baseline": {name: digest(read_existing(root, name)) for name in ("CAMPAIGN.md", "SAVE.md")},
                  "configuration_revision": baseline["configuration_revision"],
                  "save_revision": baseline["save_revision"], "rolls": [], "checks": []}
    if len(record["rolls"]) >= 24:
        raise ValidationError("Too many rolls in package")
    if reroll_origin is not None:
        *_, check_type = _reroll_context(root, reroll_origin, actor, resolution, check_type, params)
    else:
        check_type = "check" if check_type is None else check_type
        if check_type not in CHECK_TYPES:
            raise ValidationError("Invalid check type or missing reroll origin")
        resolution = resolution or "r-" + roll_id.removeprefix("roll-")
    if record["rolls"] and (check_type != "check" or record["checks"][0]["type"] != "check"):
        raise ValidationError("Special checks require their own roll package")
    if check_type == "item-effect" and visibility != "dm":
        raise ValidationError("Hidden item-effect roll requires DM visibility")
    if check_type not in {"check", "item-effect"} and visibility != "public":
        raise ValidationError("This check requires public visibility")
    if check_type.startswith("item-") and (parsed.count, parsed.sides) != (1, 20):
        raise ValidationError("Item checks require 1d20")
    roster = re.findall(r"(?m)^- Character: (pc-[a-z0-9-]+) \|", save_sections(current_save)["Player Characters"])
    if not no_pc and actor is None and fast and len(roster) == 1:
        actor = roster[0]
    if (actor is not None and actor not in roster) or (actor is None and check_type != "check"):
        raise ValidationError("Missing or invalid actor for this check")
    sheet = read_existing(root, f"characters/{actor}.md") if actor else None
    if sheet is not None and fast and value(sheet, "Character status") != "ready":
        raise ValidationError("Only a ready character may make an active check")
    check = {"type": check_type, "actor": actor, "resolution": resolution, "origin_transaction": reroll_origin,
             "sheet_sha256": digest(sheet), "gp": _roll_gp(sheet)}
    result = dice_roll(parsed, mode)
    item = {"id": roll_id, "expression": result.expression, "mode": result.mode,
            "rolls": result.rolls, "total": result.total, "dc": dc}
    if visibility == "dm":
        item["visibility"] = "dm"
    record["rolls"].append(item)
    record["checks"].append(check)
    _persist_roll(root, folder, record)
    return item


def abort(root: Path, folder: Path, reason: str) -> dict:
    if not 1 <= len(reason) <= 1000:
        raise ValidationError("Abort requires a concrete reason")
    status = folder / "status"
    current = status.read_text(encoding="ascii").strip() if status.exists() else None
    if current not in {None, "rolled", "preparing"}:
        raise ValidationError("Prepared or partially written package can only recover forward")
    if (folder / "manifest.json").exists():
        raise ValidationError("Manifest already prepared; package can only recover forward")
    validate(root, check_transactions=False)
    record = recorded_rolls(root, folder)
    if record is not None:
        if record["baseline"] != {name: digest(read_existing(root, name)) for name in ("CAMPAIGN.md", "SAVE.md")}:
            raise ValidationError("Game files changed since recorded roll")
    proposal_path = folder / "proposal.json"
    if proposal_path.is_file():
        for target in target_list(load_proposal(root, folder)):
            copy = folder / "old" / target
            if copy.is_file() and digest(copy.read_bytes()) != digest(read_existing(root, target)):
                raise ValidationError("Game file already changed; abort forbidden")
    write_durable(folder / "abort.json", (json.dumps({"reason": reason, "rolls": record["rolls"] if record else []},
                                                      ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))
    write_durable(status, b"aborted\n")
    return {"status": "aborted", "reason": reason, "rolls": record["rolls"] if record else []}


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


def effect_available(effect: dict, item_id: str, actor: str, events: list[dict]) -> bool:
    """An exhausted trigger no longer intercepts a normal inventory action."""
    if effect["frequency"] == "repeatable":
        return True
    return not any(event["op"] == "trigger" and event["item"] == item_id and
                   event["effect"] == effect["id"] and
                   (effect["frequency"] == "once" or event["actor"] == actor)
                   for event in events)


def check_curse_projection(relative: str, before: bytes, after: bytes, item_id: str,
                           truth: dict, events: list[dict]) -> None:
    actor = Path(relative).stem
    items, equipment, history = sheet_inventory(before, relative)
    item = items.get(item_id)
    if item is not None and item["identification"] == "identified":
        item["curse_status"] = item_curse_status(item_id, actor, truth, events)
    if sheet_inventory(after, relative) != (items, equipment, history):
        raise ValidationError(f"Curse change may only update the projected curse status: {relative}")


def expected_effect_event(transaction_id: str, operation: str, actor: str, item_id: str, effect_id: str,
                          trigger: str, outcome: str, resolution: str = "none", roll: str = "none") -> dict[str, object]:
    return {"tx": transaction_id, "op": operation, "actor": actor, "item": item_id, "effect": effect_id,
            "trigger": trigger, "outcome": outcome, "resolution": resolution, "roll": roll}


def roll_audit(record: dict, transaction_id: str) -> dict[str, str]:
    """Canonical public or DM transition fields, derived only from sealed events."""
    audit = {}
    single = len(record["rolls"]) == 1
    for i, (roll, check) in enumerate(zip(record["rolls"], record["checks"])):
        parsed = parse_expression(roll["expression"])
        fields = {"resolution": check["resolution"], "roll": roll["id"], "check-type": check["type"],
                  "actor": check["actor"] or "none", "expression": roll["expression"], "dice-mode": roll["mode"],
                  "raw": ",".join(map(str, roll["rolls"])), "modifier": f"{parsed.modifier:+d}",
                  "total": str(roll["total"]), "dc": str(roll["dc"]),
                  "result": "success" if roll["total"] >= roll["dc"] else "failure"}
        if not i and check["type"] == "check":
            available = single and check["gp"] is not None and roll.get("visibility", "public") == "public"
            fields["paid-reroll"] = "available" if available else "unavailable"
            if available:
                fields["origin-tx"] = transaction_id
        prefix = f"roll{i + 1}-" if i else ""
        audit.update({prefix + key: val for key, val in fields.items()})
    audit["visibility"] = "dm" if any(r.get("visibility") == "dm" for r in record["rolls"]) else "public"
    return audit


def _verified_audit(root: Path, folder: Path, proposal: dict, next_save: bytes) -> dict[str, str]:
    record = recorded_rolls(root, folder)
    if record is None or record["rolls"] != proposal["rolls"]:
        raise ValidationError("Missing or inconsistent durable roll record")
    _check_roll_baseline(root, record)
    mechanic = proposal.get("mechanic", {})
    kind = mechanic.get("type", "check")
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
    return audit


def check_mechanic(root: Path, folder: Path, proposal: dict, overlays: dict[str, bytes]) -> None:
    audit = _verified_audit(root, folder, proposal, overlays["SAVE.md"]) if proposal["rolls"] else {}
    mechanic = proposal.get("mechanic")
    if mechanic is None:
        return
    kind = mechanic.get("type")
    baseline_save = read_existing(root, "SAVE.md")
    assert baseline_save is not None
    next_save = overlays["SAVE.md"]
    if kind == "paid-reroll":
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
    elif kind == "item-identification":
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
    elif kind == "item-identification-reroll":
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
    elif kind == "item-effect":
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
        before_events, after_events = save_item_effects(baseline_save), save_item_effects(next_save)
        trigger_event = expected_effect_event(folder.name, "trigger", actor, item_id, effect_id, trigger,
                                              outcome, resolution, roll_id)
        expected_new_events = [trigger_event]
        if effect["activates_curse"] and item_curse_status(item_id, actor, truth, before_events) == "latent":
            expected_new_events.append(expected_effect_event(folder.name, "activate", actor, item_id, effect_id,
                                                             trigger, "active", resolution, roll_id))
        if after_events != before_events + expected_new_events:
            raise ValidationError("Item Effect Ledger does not match the triggered effect")
        if not effect_available(effect, item_id, actor, before_events):
            raise ValidationError("Item effect frequency forbids another trigger")
        expected_transition = {"actor": actor, "item": item_id, "item-effect": effect_id, "trigger": trigger,
                               "outcome": outcome, "visibility": "dm"}
        if mode == "save":
            expected_transition.update({"resolution": resolution, "roll": roll_id})
        if transition(next_save) != {**audit, **expected_transition}:
            raise ValidationError("Hidden item-effect transition audit mismatch")
    elif kind == "item-curse-removal":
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
    elif kind == "inventory-change":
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
                trigger_names = {action}
                if action in {"acquire", "transfer-in"}:
                    trigger_names.add("possess")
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
        for operation in operations:
            if operation["op"] != "transfer-out":
                continue
            source_relative = f"characters/{operation['actor']}.md"
            target_relative = f"characters/{operation['peer']}.md"
            source_items, _source_equipment, _source_events = sheet_inventory(read_existing(root, source_relative), source_relative)
            _target_before, _target_equipment, _target_events = sheet_inventory(read_existing(root, target_relative), target_relative)
            target_items, _target_after_equipment, _target_after_events = sheet_inventory(overlays[target_relative], target_relative)
            item_id = operation["item"]
            definition = catalog_definition if item_id in before_truths else item_definition
            if item_id not in source_items or item_id not in target_items or definition(source_items[item_id]) != definition(target_items[item_id]):
                raise ValidationError("Transferred item definition changed")
    elif kind == "adventure-close":
        if set(mechanic) != {"type", "adventure_id", "result"}:
            raise ValidationError("Invalid adventure-close mechanic fields")
        adventure_id, result = mechanic["adventure_id"], mechanic["result"]
        if result not in {"success", "failure", "abandon"} or value(baseline_save, "Active adventure") != adventure_id:
            raise ValidationError("Only active adventure may be closed")
        if value(next_save, "Active adventure") != "none" or value(next_save, "Workflow stage") not in {"between-adventures", "complete"}:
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
        grants = reward_grants(scenario["Rewards"], participants, f"adventures/{adventure_id}.md")
        reward_items = parse_items(scenario["Reward Items"], f"adventures/{adventure_id}.md", reward=True)
        reward_truths = parse_reward_item_truths(scenario["Reward Item Truths"], f"adventures/{adventure_id}.md")
        before_truths, after_truths = save_truths(baseline_save), save_truths(next_save)
        granted_truth_ids = {item_id for character_id in participants
                             for item_id in grants[(result, character_id)]["items"] if item_id in reward_truths}
        expected_new_truth_ids = granted_truth_ids - set(before_truths)
        if set(after_truths) - set(before_truths) != expected_new_truth_ids:
            raise ValidationError("Adventure reward Item Truth additions do not match granted items")
        for item_id in set(before_truths) & set(after_truths):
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
            if award in before["Awards"] or after["Awards"].count(award) != 1:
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
            elif int(new_xp) != int(old_xp) + grant["xp"]:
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
            before_markers = set(re.findall(r"(?m)^- Reward marker ID: ([a-z0-9-]+)$", before["Features"]))
            after_markers = set(re.findall(r"(?m)^- Reward marker ID: ([a-z0-9-]+)$", after["Features"]))
            if after_markers - before_markers != set(grant["markers"]):
                raise ValidationError("Adventure Features reward IDs were not granted exactly")
    else:
        raise ValidationError("Unknown transaction mechanic")


def check_stage_step(before: str, after: str) -> None:
    next_stages = {
        "new": {"await-lore"},
        "await-lore": {"await-lore", "await-characters"},
        "await-characters": {"await-characters", "await-story"},
        "await-story": {"await-story", "await-final-settings"},
        "await-final-settings": {"await-final-settings", "playable"},
        "playable": {"playable", "playing"},
        "playing": {"playing", "between-adventures", "complete"},
        "between-adventures": {"between-adventures", "playable", "complete"},
        "complete": {"complete"},
    }
    if after not in next_stages.get(before, set()):
        raise ValidationError(f"Forbidden workflow stage transition: {before} -> {after}")


def check_adventure_transition(old: bytes, new: bytes, mechanic: dict, targets: list[str]) -> None:
    """Lifecycle invariants also apply when a legacy proposal omits the mechanic."""
    before = save_sections(old)["Adventure Ledger"]
    after = save_sections(new)["Adventure Ledger"]
    active, following = value(old, "Active adventure"), value(new, "Active adventure")
    closing = mechanic.get("type") == "adventure-close"
    if active != "none" and f"adventures/{active}.md" in targets:
        raise ValidationError("The approved active adventure is immutable")
    if not closing:
        if after != before:
            raise ValidationError("Adventure ledger can only change during adventure-close")
        if active != "none" and (active != following or
                                 value(old, "Active adventure sha256") != value(new, "Active adventure sha256")):
            raise ValidationError("Active adventure change requires adventure-close")
        if active == "none" and following != "none" and (
                following != value(old, "Adventure candidate") or
                value(new, "Active adventure sha256") != value(old, "Adventure candidate sha256")):
            raise ValidationError("Activation requires the approved adventure candidate")
        return
    if (active == "none" or following != "none" or mechanic.get("adventure_id") != active or
            value(new, "Adventure candidate") != "none"):
        raise ValidationError("Only the active adventure can be closed")
    entry = (f"- Adventure: {active} | result: {mechanic.get('result')} | reward: granted | "
             f"save-revision: {value(new, 'Save revision')} | sha256: {value(old, 'Active adventure sha256')}")
    if after != (entry if before == "none" else before + "\n" + entry):
        raise ValidationError("Adventure closure must append exactly one matching ledger entry")


def request_digest(root: Path, folder: Path, targets: list[str]) -> str | None:
    """Associate a rendered candidate with its actual input. Legacy is always full."""
    record = _safe_path(root, f"transactions/{folder.name}/render.json", allow_missing=True)
    intent = _safe_path(root, f"transactions/{folder.name}/intent.json", allow_missing=True)
    if not record.exists() and not intent.exists():
        return None
    if (not record.is_file() or not intent.is_file() or record.stat().st_size > 64 * 1024 or
            intent.stat().st_size > 1024 * 1024):
        raise ValidationError("Incomplete or oversized render request")
    rendered = json.loads(record.read_text(encoding="utf-8"))
    actual = digest(intent.read_bytes())
    if not isinstance(rendered, dict) or rendered.get("intent_sha256") != actual:
        raise ValidationError("Transaction intent changed after render")
    names = ["proposal.json"] + [f"new/{target}" for target in targets]
    if rendered.get("files") != {name: digest(read_existing(root, f"transactions/{folder.name}/{name}"))
                                 for name in names}:
        raise ValidationError("Rendered transaction outputs changed")
    return actual


def ordinary_turn(old: bytes, new: bytes, targets: list[str], mechanic: dict) -> bool:
    if (value(old, "Workflow stage") not in {"playable", "playing"} or
            mechanic.get("type") not in {None, "paid-reroll"} or
            any(t != "SAVE.md" and not t.startswith("characters/") for t in targets)):
        return False
    before, after = save_sections(old), save_sections(new)
    def structural(section: str) -> list[str]:
        return [line for line in section.splitlines()
                if not line.startswith(("- Save revision:", "- Updated at:", "- Last transition:", "- Campaign time:"))]
    return (structural(before["Metadata"]) == structural(after["Metadata"]) and
            before["Adventure Ledger"] == after["Adventure Ledger"] and
            re.findall(r"(?m)^- Character: (\S+) ", before["Player Characters"]) ==
            re.findall(r"(?m)^- Character: (\S+) ", after["Player Characters"]))


def prepared_manifest(root: Path, folder: Path) -> dict:
    path = _safe_path(root, f"transactions/{folder.name}/manifest.json")
    if path.stat().st_size > 4 * 1024 * 1024:
        raise ValidationError("Oversized prepared manifest")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    mandatory = {"proposal", "files", "candidate", "baseline", "roll_sha256"}
    if (not isinstance(manifest, dict) or set(manifest) not in (mandatory, mandatory | {"intent_sha256"}) or
            not all(isinstance(manifest[name], dict) for name in ("proposal", "files", "candidate", "baseline"))):
        raise ValidationError("Invalid prepared manifest")
    return manifest


def prepare(root: Path, folder: Path) -> dict:
    status = folder / "status"
    present_status = status.read_text(encoding="ascii").strip() if status.exists() else None
    if present_status not in {None, "rolled", "preparing"}:
        raise ValidationError("Transaction is already prepared")
    conflict = unfinished_transaction(root, folder)
    if conflict is not None:
        raise ValidationError(f"Another unfinished transaction: {conflict}")
    proposal = load_proposal(root, folder)
    assert_recorded_rolls(root, folder, proposal)
    targets = target_list(proposal)
    old_save = read_existing(root, "SAVE.md")
    assert old_save is not None
    candidate_save = _safe_path(root, f"transactions/{folder.name}/new/SAVE.md").read_bytes()
    intent_sha = request_digest(root, folder, targets)
    mechanic = proposal.get("mechanic", {})
    fast = intent_sha is not None and ordinary_turn(old_save, candidate_save, targets, mechanic)
    check_adventure_transition(old_save, candidate_save, mechanic, targets)
    overlays: dict[str, bytes] = {}
    files: dict[str, dict[str, str | None]] = {}
    for target in targets:
        new_path = _safe_path(root, f"transactions/{folder.name}/new/{target}")
        new_data = new_path.read_bytes()
        old_data = read_existing(root, target)
        if not new_data or new_data == old_data:
            raise ValidationError(f"Missing change: {target}")
        if fast and target.startswith("characters/"):
            if old_data is None:
                fast = False
            else:
                before = sheet_sections(old_data, target)
                after = sheet_sections(new_data, target)
                if any(before[key] != after[key] for key in ("Identity", "Awards", "Base Statistics")) or (
                        field(before["Metadata"], "Character status", target) !=
                        field(after["Metadata"], "Character status", target)):
                    fast = False
        if old_data is not None:
            old_path = _safe_path(root, f"transactions/{folder.name}/old/{target}", allow_missing=True)
            if old_path.is_file() and old_path.read_bytes() != old_data:
                raise ValidationError(f"Existing pre-write copy no longer matches state: {target}")
        overlays[target] = new_data
        files[target] = {"old": digest(old_data), "new": digest(new_data)}
    baseline = validate(root, turn=fast, check_transactions=False)
    if baseline["configuration_revision"] != proposal["expected_configuration_revision"] or baseline["save_revision"] != proposal["expected_save_revision"]:
        raise ValidationError("Stale expected campaign/save revision")
    mechanic_type = mechanic.get("type")
    before_truths = save_truths(old_save)
    after_truths = save_truths(overlays["SAVE.md"])
    before_item_effects = save_item_effects(old_save)
    after_item_effects = save_item_effects(overlays["SAVE.md"])
    for item_id in set(before_truths) & set(after_truths):
        if item_truth_definition(before_truths[item_id]) != item_truth_definition(after_truths[item_id]):
            raise ValidationError(f"Prior Item Truth was rewritten: {item_id}")
        old_attempts, new_attempts = before_truths[item_id]["attempts"], after_truths[item_id]["attempts"]
        if new_attempts[:len(old_attempts)] != old_attempts:
            raise ValidationError(f"Prior identification attempts were rewritten: {item_id}")
    if before_truths != after_truths and mechanic_type not in {
            "inventory-change", "item-effect", "item-identification", "item-identification-reroll", "adventure-close"}:
        raise ValidationError("Item Truth Registry change requires an explicit mechanic")
    if before_item_effects != after_item_effects and mechanic_type not in {"item-effect", "item-curse-removal"}:
        raise ValidationError("Item Effect Ledger change requires an explicit mechanic")
    for target, new_data in overlays.items():
        if not target.startswith("characters/"):
            continue
        old_data = read_existing(root, target)
        if old_data is None:
            continue
        before_sections = sheet_sections(old_data, target)
        after_sections = sheet_sections(new_data, target)
        if mechanic_type != "adventure-close" and before_sections["Awards"] != after_sections["Awards"]:
            raise ValidationError("Prior Awards cannot change outside adventure-close")
        before_item_events = inventory_events(before_sections["Inventory Events"], target)
        after_item_events = inventory_events(after_sections["Inventory Events"], target)
        if after_item_events[:len(before_item_events)] != before_item_events:
            raise ValidationError(f"Prior Inventory Events were rewritten: {target}")
        inventory_changed = any(before_sections[name] != after_sections[name]
                                for name in ("Equipment", "Inventory", "Inventory Events"))
        if inventory_changed and mechanic_type == "item-curse-removal":
            item_id = proposal["mechanic"].get("item")
            if not isinstance(item_id, str) or item_id not in before_truths:
                raise ValidationError("Curse removal requires an existing Item Truth")
            check_curse_projection(target, old_data, new_data, item_id, before_truths[item_id], after_item_effects)
        elif inventory_changed and mechanic_type not in {
                "inventory-change", "item-effect", "adventure-close", "item-identification", "item-identification-reroll"}:
            raise ValidationError(f"Inventory change requires an explicit mechanic: {target}")
    check_mechanic(root, folder, proposal, overlays)
    candidate = validate(root, turn=fast, overrides=overlays, check_transactions=False)
    check_stage_step(baseline["workflow_stage"], candidate["workflow_stage"])
    if candidate["save_revision"] != baseline["save_revision"] + 1:
        raise ValidationError("SAVE revision must increase exactly once")
    config_step = 1 if "CAMPAIGN.md" in targets else 0
    if candidate["configuration_revision"] != baseline["configuration_revision"] + config_step:
        raise ValidationError("Configuration revision change is invalid")
    for target in targets:
        if not target.startswith("characters/"):
            continue
        old = read_existing(root, target)
        before = re.search(rb"(?m)^- Character revision: ([0-9]+)$", old) if old else None
        after = re.search(rb"(?m)^- Character revision: ([0-9]+)$", overlays[target])
        if not after or int(after.group(1)) != (int(before.group(1)) + 1 if before else 1):
            raise ValidationError(f"Character revision must increase exactly once: {target}")
        relative = target
        if old is not None:
            old_opening, old_events = sheet_events(old, relative)
            new_opening, new_events = sheet_events(overlays[target], relative)
            if old_opening != new_opening or new_events[:len(old_events)] != old_events:
                raise ValidationError(f"Opening GP or prior currency events were rewritten: {target}")
            if any(event[0] != folder.name for event in new_events[len(old_events):]):
                raise ValidationError(f"New currency events require current transaction ID: {target}")
    from turn_context import assert_bootstrap_available
    assert_bootstrap_available(root, candidate, overlays)
    if present_status in {None, "rolled"}:
        write_durable(status, b"preparing\n", resume=True)
    for target in targets:
        old_data = read_existing(root, target)
        if old_data is not None:
            old_path = _safe_path(root, f"transactions/{folder.name}/old/{target}", allow_missing=True)
            if not old_path.is_file():
                write_durable(old_path, old_data, resume=True)
    manifest = {"proposal": proposal, "files": files, "candidate": candidate,
                "intent_sha256": intent_sha,
                "roll_sha256": digest(read_existing(root, f"transactions/{folder.name}/rolls.json")),
                "baseline": {"CAMPAIGN.md": digest(read_existing(root, "CAMPAIGN.md")),
                             "SAVE.md": digest(read_existing(root, "SAVE.md"))}}
    manifest_path = _safe_path(root, f"transactions/{folder.name}/manifest.json", allow_missing=True)
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    if manifest_path.is_file():
        if manifest_path.read_bytes() != manifest_bytes:
            raise ValidationError("Already prepared manifest differs from resumed candidate")
    else:
        write_durable(manifest_path, manifest_bytes, resume=True)
    write_durable(status, b"prepared\n", resume=True)
    return candidate


def apply_or_recover(root: Path, folder: Path, *, recovery: bool = True) -> dict:
    status_path = _safe_path(root, f"transactions/{folder.name}/status", allow_missing=True)
    status = status_path.read_text(encoding="ascii").strip() if status_path.is_file() else None
    if status == "preparing" or (status in {None, "rolled"} and pending_write(status_path, b"preparing\n")):
        prepare(root, folder)
        recovery = True
        status = "prepared"
    if status == "committed":
        return validate(root)
    if status != "prepared":
        raise ValidationError("Transaction status is not prepared")
    manifest = prepared_manifest(root, folder)
    if digest(read_existing(root, f"transactions/{folder.name}/rolls.json")) != manifest["roll_sha256"]:
        raise ValidationError("Durable roll record changed after preparation")
    files = manifest["files"]
    targets = target_list(manifest["proposal"])
    fast = manifest["candidate"].get("scope") == "turn" and not recovery
    if "CAMPAIGN.md" not in targets and digest(read_existing(root, "CAMPAIGN.md")) != manifest["baseline"]["CAMPAIGN.md"]:
        raise ValidationError("Campaign settings changed after transaction preparation")
    if set(files) != set(targets):
        raise ValidationError("Prepared manifest target mismatch")
    overlays: dict[str, bytes] = {}
    if pending_write(status_path, b"committed\n"):
        fast = False
    for target in targets:
        new_path = _safe_path(root, f"transactions/{folder.name}/new/{target}")
        new_data = new_path.read_bytes()
        old_data = read_existing(root, target)
        if digest(new_data) != files[target]["new"]:
            raise ValidationError(f"Prepared new copy changed: {target}")
        if digest(old_data) not in {files[target]["old"], files[target]["new"]}:
            raise ValidationError(f"Target changed outside transaction: {target}")
        target_path = _safe_path(root, target, allow_missing=True)
        if pending_write(target_path, new_data) or digest(old_data) == files[target]["new"]:
            fast = False
        if files[target]["old"] is not None:
            copy = _safe_path(root, f"transactions/{folder.name}/old/{target}").read_bytes()
            if digest(copy) != files[target]["old"]:
                raise ValidationError(f"Recoverable old copy changed: {target}")
        overlays[target] = new_data
    candidate = validate(root, turn=fast, overrides=overlays, check_transactions=False)
    expected = dict(manifest["candidate"])
    if not fast and expected.get("scope") == "turn":
        expected.update(scope="full", local_reference_hashes_verified=True)
    if candidate != expected:
        raise ValidationError("Prepared candidate no longer validates identically")
    if not fast:
        from turn_context import assert_bootstrap_available
        assert_bootstrap_available(root, candidate, overlays)
    for target in targets:
        target_path = _safe_path(root, target, allow_missing=True)
        if digest(read_existing(root, target)) != files[target]["new"] or pending_write(target_path, overlays[target]):
            write_durable(target_path, overlays[target], resume=True)
    verified = validate(root, turn=fast, check_transactions=False)
    if verified != candidate:
        raise ValidationError("Written state failed verification; recover before play")
    write_durable(status_path, b"committed\n", resume=True)
    return validate(root, turn=fast)


def resolve_check(root: Path, identifier: str, roll_id: str, expression: str, mode: str, dc: int,
                  reroll_origin: str | None = None, actor: str | None = None,
                  resolution: str | None = None, visibility: str = "public",
                  check_type: str | None = None) -> dict:
    """Open a transaction and persist its first model-facing check in one call."""
    if re.fullmatch(r"[0-9]{8}", identifier) is None:
        raise ValidationError("Transaction ID must contain exactly eight digits")
    candidate = _safe_path(root, f"transactions/{identifier}", allow_missing=True)
    existed = candidate.exists()
    # roll_once performs the revision-appropriate validation, so avoid doing a
    # second full validation here merely to create the transaction directory.
    begin(root, identifier, validate_state=False)
    folder = transaction_folder(root, identifier)
    try:
        return roll_once(root, folder, roll_id, expression, mode, dc, reroll_origin, actor,
                         resolution, visibility, check_type)
    except Exception:
        # A rejected check must not leave a newly-created empty transaction that
        # blocks the next turn. Never remove non-empty recovery evidence.
        if not existed and folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
        raise


def commit_intent(root: Path, identifier: str) -> dict:
    """Render, prepare and apply one semantic intent while preserving recovery states."""
    folder = transaction_folder(root, identifier)
    status_path = _safe_path(root, f"transactions/{identifier}/status", allow_missing=True)
    status = status_path.read_text(encoding="ascii").strip() if status_path.is_file() else None
    recovery = status in {"preparing", "prepared"}
    if status in {None, "rolled"}:
        # Local import avoids a module cycle: state_render deliberately reuses
        # validation helpers from this module.
        from state_render import render
        render(root, identifier)
        prepare(root, folder)
    elif status == "preparing":
        prepare(root, folder)
    elif status not in {"prepared", "committed"}:
        raise ValidationError("Transaction cannot be committed from its current status")
    manifest = prepared_manifest(root, folder)
    request = _safe_path(root, f"transactions/{identifier}/intent.json")
    if request.stat().st_size > 1024 * 1024 or digest(request.read_bytes()) != manifest.get("intent_sha256"):
        raise ValidationError("Transaction ID conflict: the original intent differs or is unavailable")
    if status == "committed":
        current = validate(root)
        receipt = manifest["candidate"]
        if (receipt.get("status") != "PASS" or receipt.get("campaign_id") != current["campaign_id"] or
                receipt.get("save_revision") != manifest["proposal"]["expected_save_revision"] + 1 or
                receipt["save_revision"] > current["save_revision"]):
            raise ValidationError("Invalid transaction receipt")
        return {**receipt, "transaction": identifier, "replayed": True,
                "current_save_revision": current["save_revision"]}
    result = apply_or_recover(root, folder, recovery=recovery)
    return {**result, "transaction": identifier, "replayed": False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=(
        "begin", "resolve-check", "commit-intent", "roll", "prepare", "apply", "recover", "abort",
    ))
    parser.add_argument("transaction_id")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--roll-id")
    parser.add_argument("--expression")
    parser.add_argument("--mode", default="normal")
    parser.add_argument("--dc", type=int)
    parser.add_argument("--reroll-origin")
    parser.add_argument("--actor")
    parser.add_argument("--resolution")
    parser.add_argument("--visibility", choices=("public", "dm"), default="public")
    parser.add_argument("--check-type", choices=("check", "item-identification", "item-effect",
                                                 "item-curse-removal", "paid-reroll", "item-identification-reroll"))
    parser.add_argument("--reason")
    arguments = parser.parse_args()
    try:
        root = arguments.root.resolve(strict=True)
        if arguments.operation == "begin":
            result = begin(root, arguments.transaction_id)
        elif arguments.operation != "resolve-check":
            folder = transaction_folder(root, arguments.transaction_id)
        if arguments.operation == "begin":
            pass
        elif arguments.operation in {"roll", "resolve-check"}:
            if arguments.roll_id is None or arguments.expression is None or arguments.dc is None:
                raise ValidationError("Roll requires --roll-id, --expression and --dc")
            if arguments.operation == "resolve-check":
                result = resolve_check(root, arguments.transaction_id, arguments.roll_id,
                                       arguments.expression, arguments.mode, arguments.dc,
                                       arguments.reroll_origin, arguments.actor, arguments.resolution,
                                       arguments.visibility, arguments.check_type)
            else:
                result = roll_once(root, folder, arguments.roll_id, arguments.expression, arguments.mode,
                                   arguments.dc, arguments.reroll_origin, arguments.actor,
                                   arguments.resolution, arguments.visibility, arguments.check_type)
        elif arguments.operation == "commit-intent":
            result = commit_intent(root, arguments.transaction_id)
        elif arguments.operation == "abort":
            result = abort(root, folder, arguments.reason or "")
        elif arguments.operation == "prepare":
            result = prepare(root, folder)
        else:
            result = apply_or_recover(root, folder, recovery=arguments.operation == "recover")
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        return 0
    except (ValidationError, ValueError, OSError, KeyError, TypeError, IndexError, AttributeError) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
