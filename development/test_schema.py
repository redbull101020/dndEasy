"""Cross-check JSON Schema with the dependency-free wire validator and real receipts."""
import json
from pathlib import Path
import unittest

from jsonschema import Draft202012Validator

from protocol import InputError, SCHEMA, validate_intent
from state_commit import commit_intent, resolve_check
from test_state_render import write_intent
from test_validate_runtime import Fixture


class WireContract(unittest.TestCase):
    def test_workshop_drafts_require_explicit_boolean_approval(self):
        validator = Draft202012Validator(SCHEMA)
        examples = json.loads(Path(__file__).with_name("workshops.example.json").read_bytes())
        for request in examples:
            mutation = request["mutations"][0]
            with self.subTest(op=mutation["op"]):
                self.assertIs(mutation["approved"], False)
                validator.validate(request)
                validate_intent(request)
                mutation["approved"] = True
                validator.validate(request)
                validate_intent(request)
                del mutation["approved"]
                self.assertFalse(validator.is_valid(request))
                with self.assertRaises(InputError):
                    validate_intent(request)

    def test_examples_and_versions(self):
        published = json.loads((Path(__file__).resolve().parents[1] / "schemas/runtime-v1.schema.json").read_bytes())
        self.assertEqual(published, SCHEMA)
        Draft202012Validator.check_schema(published)
        validator = Draft202012Validator(published)
        example = json.loads(Path(__file__).with_name("intent.example.json").read_bytes())
        for change, valid in (({}, True), ({"schema_version": 0}, False), ({"schema_version": 2}, False),
                              ({"mutations": [{"op": "campaign-pause"}]}, True),
                              ({"mutations": [{"op": "hp-delta", "actor": "pc-01", "value": True}]}, False),
                              ({"mechanic": {"type": "paid-reroll"}}, False),
                              ({"new_items": [{"id": "potion"}]}, False)):
            with self.subTest(change=change):
                value = {**example, **change}
                self.assertEqual(validator.is_valid(value), valid)
                if valid:
                    validate_intent(value)
                else:
                    with self.assertRaises(InputError):
                        validate_intent(value)

    def test_level_up_example_and_wrong_types(self):
        request = json.loads(Path(__file__).with_name("level-up.example.json").read_bytes())
        validator = Draft202012Validator(SCHEMA)
        validator.validate(request)
        validate_intent(request)
        for change in ({"target_level": True}, {"rules_max_hp": "16"}, {"actor": "../pc-01"},
                       {"fields": {"Skills": 2}}, {"new_features": "Дар"}, {"approved": 1},
                       {"xp": 300}, {"reward_items": []}):
            with self.subTest(change=change):
                bad = {**request, "mutations": [{**request["mutations"][0], **change}]}
                self.assertFalse(validator.is_valid(bad))
                with self.assertRaises(InputError):
                    validate_intent(bad)

    def test_runtime_generated_documents(self):
        f = Fixture("playing")
        self.addCleanup(f.close)
        tx = "00000001"
        resolve_check(f.root, tx, "roll-1", "1d20+2", "normal", 12, actor="pc-01")
        write_intent(f, tx, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        commit_intent(f.root, tx)
        for file, kind in (("intent", "intent"), ("proposal", "proposal"), ("roll-01", "receipt")):
            with self.subTest(kind=kind):
                instance = json.loads((f.root / "transactions" / tx / (file + ".json")).read_bytes())
                schema = {**SCHEMA, "$ref": "#/$defs/" + kind}
                validator = Draft202012Validator(schema)
                validator.validate(instance)
                self.assertFalse(validator.is_valid({**instance, "unknown": True}))
