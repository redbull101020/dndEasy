"""Pure roll, inventory and effect checks shared by both transaction paths."""

from __future__ import annotations

import re

from runtime_model import CHARACTER_ID, DIGEST, ValidationError


TX_ID = re.compile(r"[0-9]{8}")
CHECK_TYPES = {"check", "item-identification", "item-effect", "item-curse-removal"}
REROLL_TYPES = {"paid-reroll", "item-identification-reroll"}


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
        if not isinstance(roll["id"], str) or re.fullmatch(r"roll-[1-9][0-9]{0,62}", roll["id"]) is None:
            raise ValidationError("Invalid Roll ID")
        if not isinstance(roll["rolls"], list) or any(type(value) is not int for value in roll["rolls"]):
            raise ValidationError("Invalid dice values")
        if type(roll["total"]) is not int or type(roll["dc"]) is not int:
            raise ValidationError("Invalid roll total/DC")
        expression = roll["expression"]
        mode = roll["mode"]
        match = re.fullmatch(r"([1-9][0-9]*)d([1-9][0-9]*)([+-][0-9]+)?", expression) if isinstance(expression, str) else None
        if match is None or len(expression) > 32 or not isinstance(mode, str) or mode not in {"normal", "advantage", "disadvantage"}:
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


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def _is_counter(value: object) -> bool:
    return type(value) is int and 0 <= value <= 2_147_483_647


def _baseline(value: object) -> bool:
    return (isinstance(value, dict) and set(value) == {"CAMPAIGN.md", "SAVE.md"} and
            all(_is_digest(item) for item in value.values()))


def validate_roll_record(record: dict) -> None:
    if (set(record) != {"configuration_revision", "save_revision", "baseline", "checks", "rolls"} or
            not _baseline(record["baseline"]) or not _is_counter(record["save_revision"]) or
            not _is_counter(record["configuration_revision"])):
        raise ValidationError("Invalid roll revisions or baseline")
    validate_rolls(record["rolls"])
    if not record["rolls"] or not isinstance(record["checks"], list) or len(record["checks"]) != len(record["rolls"]):
        raise ValidationError("Roll attribution count mismatch")
    for check, roll in zip(record["checks"], record["rolls"]):
        if (not isinstance(check, dict) or set(check) !=
                {"type", "actor", "resolution", "origin_transaction", "sheet_sha256", "gp"}):
            raise ValidationError("Invalid roll attribution fields")
        kind, actor, origin = check["type"], check["actor"], check["origin_transaction"]
        if (not isinstance(kind, str) or kind not in CHECK_TYPES | REROLL_TYPES or
                not isinstance(check["resolution"], str) or
                re.fullmatch(r"r-[1-9][0-9]{0,62}", check["resolution"]) is None or
                (len(record["rolls"]) != 1 and kind != "check")):
            raise ValidationError("Invalid check type or resolution")
        if kind in REROLL_TYPES:
            if not isinstance(origin, str) or TX_ID.fullmatch(origin) is None:
                raise ValidationError("Missing origin transaction")
        elif origin is not None:
            raise ValidationError("Unexpected origin transaction")
        if actor is None:
            if kind != "check" or check["gp"] is not None or check["sheet_sha256"] is not None:
                raise ValidationError("Invalid roll without actor")
        elif (not isinstance(actor, str) or CHARACTER_ID.fullmatch(actor) is None or
              not _is_digest(check["sheet_sha256"]) or
              (check["gp"] is not None and not _is_counter(check["gp"]))):
            raise ValidationError("Invalid recorded actor, sheet or balance")
        if kind == "item-effect" and roll.get("visibility") != "dm":
            raise ValidationError("Hidden item-effect roll requires DM visibility")
        if kind not in {"check", "item-effect"} and roll.get("visibility") == "dm":
            raise ValidationError("This check requires public visibility")


def expected_roll_expression(modifier: int) -> str:
    return "1d20" if modifier == 0 else f"1d20{modifier:+d}"


def operation_event(transaction: str, operation: dict) -> dict[str, object]:
    return {"tx": transaction, "op": operation["op"], "item": operation["item"],
            "change": operation["quantity_change"], "peer": operation["peer"]}


def validate_inventory_operation(operation: object) -> dict:
    if not isinstance(operation, dict) or set(operation) != {"actor", "op", "item", "quantity_change", "peer"}:
        raise ValidationError("Invalid inventory operation shape")
    actor, action, item_id, change, peer = (operation["actor"], operation["op"], operation["item"],
                                            operation["quantity_change"], operation["peer"])
    if (not isinstance(action, str) or not isinstance(actor, str) or CHARACTER_ID.fullmatch(actor) is None or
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


def check_inventory_step(available: int, operation: dict, equipment: dict) -> None:
    """A later acquisition cannot retroactively supply an earlier removal."""
    remaining = available + operation["quantity_change"]
    if remaining < 0:
        raise ValidationError("Inventory quantity would become negative")
    if remaining == 0 and operation["item"] in equipment and operation["quantity_change"] < 0:
        raise ValidationError("Cannot remove an equipped item")


def inventory_triggers(action: str) -> set[str]:
    return {action, "possess"} if action in {"acquire", "transfer-in"} else {action}


def effect_available(effect: dict, item_id: str, actor: str, events: list[dict]) -> bool:
    """An exhausted trigger no longer intercepts a normal inventory action."""
    if effect["frequency"] == "repeatable":
        return True
    return not any(event["op"] == "trigger" and event["item"] == item_id and
                   event["effect"] == effect["id"] and
                   (effect["frequency"] == "once" or event["actor"] == actor)
                   for event in events)


def expected_effect_event(transaction_id: str, operation: str, actor: str, item_id: str, effect_id: str,
                          trigger: str, outcome: str, resolution: str = "none", roll: str = "none") -> dict[str, object]:
    return {"tx": transaction_id, "op": operation, "actor": actor, "item": item_id, "effect": effect_id,
            "trigger": trigger, "outcome": outcome, "resolution": resolution, "roll": roll}


def roll_audit(record: dict, transaction_id: str) -> dict[str, str]:
    """Canonical public or DM transition fields, derived only from sealed events."""
    # A context-only history scan never needs the dice engine.
    from dice import parse_expression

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
