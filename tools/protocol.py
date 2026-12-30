"""V1 wire contract. One set of definitions for runtime checks and JSON Schema export.

Only the schema keywords constructed here are interpreted. Gameplay invariants,
revisions, dice arithmetic and permission checks remain independent.
"""
from __future__ import annotations

import re
from typing import Any, NotRequired, TypedDict
from runtime_model import ValidationError


class Intent(TypedDict):
    schema_version: int
    expected_configuration_revision: int
    expected_save_revision: int
    reason: str
    transition: dict[str, str | int | bool]
    mutations: list[dict[str, Any]]
    mechanic: NotRequired[dict[str, Any]]
    new_items: NotRequired[list[dict[str, Any]]]
    item_truths: NotRequired[list[dict[str, Any]]]


Schema = dict[str, Any]
TEXT = {"type": "string", "minLength": 1}
INT = {"type": "integer"}
BOOL = {"type": "boolean"}
NINT = {"type": ["integer", "null"]}
NTEXT = {"type": ["string", "null"]}
TX = {**TEXT, "pattern": "^[0-9]{8}$"}
HASH = {**TEXT, "pattern": "^[0-9a-f]{64}$"}
REVISIONS = {"expected_configuration_revision": INT, "expected_save_revision": INT}


def obj(fields: Schema, optional: tuple[str, ...] = ()) -> Schema:
    return {"type": "object", "properties": fields, "additionalProperties": False,
            "required": [key for key in fields if key not in optional]}


def array(item: Schema, limit: int = 64) -> Schema:
    return {"type": "array", "items": item, "maxItems": limit}


def choices(*values: str) -> Schema:
    return {"type": "string", "enum": list(values)}


def ref(key: str) -> Schema:
    return {"$ref": "#/$defs/" + key}


def strings(keys: str) -> Schema:
    return dict.fromkeys(keys.split(), TEXT)


def variants(key: str, cases: dict[str, Schema]) -> Schema:
    return {"oneOf": [obj({key: {"const": name}, **fields}) for name, fields in cases.items()]}


FIELD_MAP = {"type": "object", "additionalProperties": TEXT, "maxProperties": 100}
ACTOR = {**TEXT, "pattern": "^pc-[a-z0-9](?:[a-z0-9-]{0,27}[a-z0-9])?$"}
HERO = obj({"actor": ACTOR, "fields": FIELD_MAP, "sections": FIELD_MAP}, ("sections",))
SCENE = obj(strings("location situation visible_entities immediate_dangers recent_context"),
            ("visible_entities", "immediate_dangers", "recent_context"))
GRANT = obj({"description": TEXT, "gp": INT, "xp": INT,
             "items": {"type": "object", "additionalProperties": INT}, "markers": array(TEXT)},
            ("items", "markers"))
PARTICIPANT = obj({"actor": ACTOR, "success": GRANT, "failure": GRANT, "abandon": GRANT})
WORKSHOPS = {
    "campaign-initialize": {"fields": FIELD_MAP},
    "lore-approve": strings("introduction constants history locations spoilers"),
    "characters-approve": {"heroes": array(HERO, 12)},
    "story-approve": {**strings("introduction goal endings spoilers"), "beats": array(TEXT, 10),
                      "target_level": INT},
    "adventure-approve": {**strings("introduction objective pressure difficulty success failure abandon scenario"),
                          "participants": array(PARTICIPANT, 12),
                          "reward_items": array(ref("item")), "reward_truths": array(ref("truth"))},
    "settings-finalize": {"fields": FIELD_MAP, "scene": SCENE, "house_rules": TEXT, "rulings": TEXT},
    "character-replace": {"retire": ACTOR, "hero": HERO},
    "character-level-up": {"actor": ACTOR, "target_level": INT, "rules_max_hp": INT,
                           "fields": FIELD_MAP, "new_features": array(TEXT)},
    "adventure-activate": {"adventure_id": {**TEXT, "pattern": "^[0-9]{4}$"}, "scene": SCENE},
}
MUTATION = variants("op", {
    "hp-delta": {"actor": TEXT, "value": INT},
    "temporary-hp-set": {"actor": TEXT, "value": INT},
    "character-death": {"actor": TEXT},
    "character-field-set": strings("actor section field value"),
    "resource-set": strings("actor resource value"),
    "condition-add": strings("actor condition"),
    "condition-remove": strings("actor condition"),
    "scene-set": strings("scene field value"),
    "recent-context-set": strings("scene value"),
    "active-combat-set": strings("field value"),
    "combat-end": {},
    "world-consequence-add": {"value": TEXT},
    "workflow-stage-set": {"value": choices("between-adventures", "complete")},
    "campaign-pause": {},
    "campaign-resume": {},
})
for operation, attributes in WORKSHOPS.items():
    optional = {"adventure-approve": ("reward_items", "reward_truths"),
                "character-level-up": ("fields", "new_features"),
                "adventure-activate": ("scene",)}.get(operation, ())
    MUTATION["oneOf"].append(obj({"op": {"const": operation}, "approved": BOOL, **attributes}, optional))
OPERATION = obj({"actor": TEXT, "item": TEXT, "quantity_change": INT, "peer": NTEXT,
                 "op": choices("acquire", "discard", "use", "equip", "unequip", "transfer-in", "transfer-out")})
MECHANIC = variants("type", {
    "paid-reroll": {**strings("actor resolution new_outcome_gp_reason"),
                    "origin_transaction": TX, "new_outcome_gp_effect": INT},
    "item-identification-reroll": {**strings("actor item resolution outcome"), "origin_transaction": TX},
    "inventory-change": {"operations": array(ref("operation"))},
    "item-effect": {**strings("actor item effect trigger outcome resolution application hint"),
                    "mode": choices("automatic", "save"), "modifier": NINT,
                    "inventory_operations": array(ref("operation"))},
    "adventure-close": {"adventure_id": {**TEXT, "pattern": "^[0-9]{4}$"},
                        "result": choices("success", "failure", "abandon")},
})
for kind in ("item-identification", "item-curse-removal"):
    common = {"type": {"const": kind}, **strings("actor item approach")}
    MECHANIC["oneOf"].extend([
        obj({**common, "mode": {"const": "automatic"}, "automatic_rule": TEXT,
             **({"outcome": TEXT} if kind == "item-curse-removal" else {})}),
        obj({**common, "mode": {"const": "check"}, **strings("check resolution outcome"),
             "modifier": INT, "dc": INT}),
    ])

CARD = {**strings("id name enchanted cursed binding removal_rule category slot description rules_effect "
                  "state_effect behavior_effect suggested_interaction"),
        "stackable": BOOL, "equippable": BOOL, "modifiers": {"type": ["object", "null"], "additionalProperties": INT}}
EFFECT = obj({**strings("id trigger trigger_detail frequency resolution save_check automatic_effect "
                        "success_effect failure_effect automatic_hint success_hint failure_hint"),
              "dc": NINT, "activates_curse": BOOL})
ATTEMPT = obj({**strings("tx actor approach mode check resolution roll outcome"),
               "dc": NINT, "modifier": NINT, "reroll_of": NTEXT})
TRUTH = obj({**CARD, **strings("removal_mode removal_check removal_scope basis knowledge"),
             "removal_dc": NINT, "base_dc": INT, "effects": {"type": "object", "additionalProperties": ref("effect")},
             "attempts": array(ref("attempt"), 10000)})
ITEM = obj({**CARD, **strings("identification curse_status"), "quantity": INT}, ("quantity",))
INTENT = obj({"schema_version": {"const": 1}, **REVISIONS, "reason": {**TEXT, "maxLength": 1000},
              "transition": {"type": "object", "minProperties": 1, "maxProperties": 12,
                             "additionalProperties": {"type": ["string", "integer", "boolean"]}},
              "mutations": array(ref("mutation")), "mechanic": ref("mechanic"),
              "new_items": array(ref("item")), "item_truths": array(ref("truth"))},
             ("mechanic", "new_items", "item_truths"))
CHECK = obj({"type": choices("check", "item-identification", "item-curse-removal", "item-effect",
                             "paid-reroll", "item-identification-reroll"),
             "actor": NTEXT, "resolution": TEXT, "origin_transaction": NTEXT, "sheet_sha256": NTEXT, "gp": NINT})
ROLL = obj({"id": TEXT, "expression": TEXT, "mode": choices("normal", "advantage", "disadvantage"),
            "rolls": array(INT, 100), "total": INT, "dc": INT, "visibility": {"const": "dm"}}, ("visibility",))
RECEIPT = obj({"event": obj({"transaction": TX, "index": INT, "baseline": obj({"CAMPAIGN.md": HASH, "SAVE.md": HASH}),
                             "configuration_revision": INT, "save_revision": INT,
                             "check": ref("check"), "roll": ref("roll")}), "sha256": HASH})
PROPOSAL = obj({**REVISIONS, "targets": array(TEXT, 24), "rolls": array(ref("roll"), 24),
                "reason": TEXT, "mechanic": ref("mechanic")}, ("mechanic",))
DEFINITIONS = dict(intent=INTENT, mutation=MUTATION, operation=OPERATION, mechanic=MECHANIC, item=ITEM,
                   effect=EFFECT, attempt=ATTEMPT, truth=TRUTH, check=CHECK, roll=ROLL, receipt=RECEIPT,
                   proposal=PROPOSAL)
SCHEMA = {"$schema": "https://json-schema.org/draft/2020-12/schema", "title": "D&D Runtime protocol v1",
          "$defs": DEFINITIONS, **ref("intent")}
TYPES = {str: "string", int: "integer", bool: "boolean", type(None): "null", dict: "object", list: "array"}


class InputError(ValidationError):
    def __init__(self, path: str, message: str = "Invalid input"):
        self.field = path
        super().__init__(f"{message}: {path}")


def validate_node(data: Any, spec: Schema, path: str) -> None:
    if "$ref" in spec:
        spec = DEFINITIONS[spec["$ref"].split("/")[-1]]
    if "oneOf" in spec:
        if not isinstance(data, dict):
            raise InputError(path)
        tag = "op" if spec is MUTATION else "type"
        matches = [case for case in spec["oneOf"] if case["properties"][tag]["const"] == data.get(tag)]
        if not matches:
            raise InputError(path + "." + tag, "Unknown semantic mutation" if tag == "op" else "Unknown mechanic")
        if len(matches) > 1:
            matches = [c for c in matches if c["properties"]["mode"]["const"] == data.get("mode")]
            if not matches:
                raise InputError(path + ".mode")
        spec = matches[0]
    if "const" in spec:
        if type(data) is not type(spec["const"]) or data != spec["const"]:
            raise InputError(path)
        return
    types = spec["type"]
    if TYPES.get(type(data)) not in (types if isinstance(types, list) else [types]):
        raise InputError(path)
    if isinstance(data, dict):
        if not spec.get("minProperties", 0) <= len(data) <= spec.get("maxProperties", len(data)):
            raise InputError(path)
        fields = spec.get("properties", {})
        for name in spec.get("required", ()):
            if name not in data:
                raise InputError(path + "." + name, "Missing field")
        for name, value in data.items():
            child = fields.get(name, spec["additionalProperties"])
            if child is False:
                msg = "Unexpected field"
                if spec is ITEM:
                    msg = "Invalid or duplicate new item"
                if path.endswith("mechanic"):
                    msg = f"Invalid {data['type']} mechanic fields"
                raise InputError(path + "." + name, msg)
            validate_node(value, child, path + "." + name)
    elif isinstance(data, list):
        if len(data) > spec["maxItems"]:
            raise InputError(path)
        for index, value in enumerate(data):
            validate_node(value, spec["items"], f"{path}[{index}]")
    elif isinstance(data, str):
        if not spec.get("minLength", 0) <= len(data) <= spec.get("maxLength", len(data)):
            raise InputError(path)
        if "enum" in spec and data not in spec["enum"] or "pattern" in spec and not re.fullmatch(spec["pattern"], data):
            raise InputError(path)


def validate_intent(intent: Intent) -> None:
    validate_node(intent, INTENT, "intent")


def validate_mechanic(mechanic: object) -> None:
    validate_node(mechanic, MECHANIC, "mechanic")
