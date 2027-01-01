"""End-to-end and rejection cases for approved workshop operations."""
import hashlib
import json
import unittest
from unittest.mock import patch

from runtime_model import ValidationError
from state_commit import apply_or_recover, commit_intent, resolve_check
from state_render import render
from test_state_render import item_from_card
from test_v43_recovery import interrupt_before_replace
from test_v432_character import hero_fields
from test_validate_runtime import Fixture, item_card
from turn_context import build_context
from v4_core import validate
from workshop_render import preview, submit


def initial(size=2):
    return {"fields": {
        "Rules edition": "dnd-5e-2024", "Baseline reference": "Правила 2024",
        "Baseline reference access": "model-knowledge-only (degraded)", "Target party size": str(size),
        "Starting level": "1", "Ability score method": "standard array", "HP method": "fixed",
        "Allowed character sources": "baseline", "Lines": "Без натурализма", "Veils": "none",
        "Ask-before topics": "none", "Stop/pause signal": "Стоп",
    }}


def settings():
    labels = (
        "Campaign title|Campaign language|Allowed additional sources|Disallowed or replaced sources|"
        "Setting|Starting premise|Tone|Difficulty|Character death policy|Plot armor|Leveling method|"
        "Narration detail|Combat presentation|Positioning model|Exploration/social/combat emphasis|"
        "Hint policy|Moral tone|Humor|NPC dialogue|Other narration preferences|Control mode|"
        "Absent controller policy|Inter-character secret policy|Starting equipment or gold|Feats|"
        "Multiclassing|Homebrew player options|Encumbrance|Mundane ammunition|Rations and water|"
        "Material components|Travel time|Downtime|Resting rules|Other variants|Roll authority|"
        "PC roll visibility|DM roll visibility|Hidden-check policy|Random-source fallback|"
        "Pacing|Tactical strictness|Rules explanation detail|Out-of-character feedback style|Other preferences")
    fields = dict.fromkeys(labels.split("|"), "none")
    fields.update({"Campaign title": "Гавань", "Campaign language": "Русский", "Difficulty": "Средняя",
                   "Character death policy": "По правилам", "Control mode": "По согласию",
                   "Absent controller policy": "Ждать", "Roll authority": "Ведущий"})
    return {"fields": fields, "scene": {"location": "Гавань", "situation": "Над водой туман."},
            "house_rules": "none", "rulings": "none"}


def hero(actor, name):
    return {"actor": actor, "fields": hero_fields(name)}


def lore():
    return dict(introduction="Гавань окутана туманом.", constants="На море вечная осень.",
                history="Гильдия следит за портом.", locations="Старый мост", spoilers="ТайнаТумана")


def story():
    return dict(introduction="Исчезла экспедиция.", goal="Найти капитана.", target_level=6,
                beats=["Пристань", "Мост", "След", "Река", "Шторм"],
                endings="Капитан возвращается или остаётся в море.", spoilers="ТайнаТумана")


def adventure(*actors):
    empty = {"description": "none", "gp": 0, "xp": 0}
    return dict(introduction="В гавань вернулась пустая шлюпка.", objective="Найти след.", pressure="Шторм",
                difficulty="Угрозы по силам группе.", success="След найден.", failure="След потерян.",
                abandon="Группа уходит.", scenario="ТайнаТумана",
                participants=[{"actor": actor, "success": {"description": "10 золотых", "gp": 10, "xp": 0},
                               "failure": empty, "abandon": empty} for actor in actors])


def intent(state, op, data, approved=True):
    return {"schema_version": 1, "reason": "Согласование мастерской",
            "expected_configuration_revision": state["configuration_revision"],
            "expected_save_revision": state["save_revision"], "transition": {"kind": op},
            "mutations": [{"op": op, "approved": approved, **data}]}


class WorkshopTests(unittest.TestCase):
    def start(self, stage="new"):
        fixture = Fixture(stage)
        self.addCleanup(fixture.close)
        self.root = fixture.root
        return validate(self.root)

    def files(self):
        return {p.relative_to(self.root): p.read_bytes() if p.is_file() else None for p in self.root.rglob("*")}

    def apply(self, op, data, stage):
        state = validate(self.root)
        tx = f"{state['save_revision'] + 1:08d}"
        request = intent(state, op, data)
        before = self.files()
        planned = preview(self.root, intent(state, op, data, False))
        self.assertEqual(self.files(), before)
        self.assertEqual(planned["workflow_stage"], stage)
        result = submit(self.root, tx, request)
        self.assertFalse(result["replayed"])
        self.assertEqual(result["scope"], "full")
        self.assertEqual(result["save_revision"], planned["save_revision"])
        actual = build_context(self.root, "bootstrap")
        self.assertEqual(actual["workflow_stage"], stage)
        self.assertNotIn("ТайнаТумана", json.dumps(actual["data"]["player_visible"], ensure_ascii=False))
        after = self.files()
        self.assertTrue(submit(self.root, tx, request)["replayed"])
        self.assertEqual(self.files(), after)
        return result

    def test_two_heroes_in_separate_batches_and_first_activation(self):
        self.start()
        self.apply("campaign-initialize", initial(), "await-lore")
        self.apply("lore-approve", lore(), "await-characters")
        for actor, name, stage in (("pc-01", "Астра", "await-characters"), ("pc-02", "Борис", "await-story")):
            self.apply("characters-approve", {"heroes": [hero(actor, name)]}, stage)
        with self.assertRaises(ValidationError):
            preview(self.root, intent(validate(self.root), "story-approve", {**story(), "beats": ["След"]}, False))
        self.apply("story-approve", story(), "await-story")
        public = build_context(self.root, "bootstrap")["data"]["player_visible"]
        self.assertEqual(public["next_action"], "adventure-workshop")
        result = self.apply("adventure-approve", adventure("pc-01", "pc-02"), "await-final-settings")
        self.assertEqual(result["adventure_candidate"], "0001")
        bad = settings()
        bad["fields"]["Starting level"] = "2"
        with self.assertRaisesRegex(ValidationError, "deferred"):
            submit(self.root, "00000007", intent(result, "settings-finalize", bad))
        self.assertFalse((self.root / "transactions/00000007").exists())
        final = self.apply("settings-finalize", settings(), "playable")
        self.assertEqual((final["configuration_revision"], final["active_adventure"]), (2, "0001"))

    def test_rejection_before_any_write_and_stale_approval(self):
        state = self.start()
        request = intent(state, "campaign-initialize", initial())
        before = self.files()
        for bad in (intent(state, "campaign-initialize", initial(), False),
                    intent(state, "lore-approve", lore()),
                    {**request, "mutations": request["mutations"] + [{"op": "combat-end"}]},
                    {**request, "expected_configuration_revision": 9},
                    {**request, "expected_save_revision": 9}):
            with self.assertRaises(ValidationError):
                submit(self.root, "00000001", bad)
            self.assertEqual(self.files(), before)

    def test_random_ability_methods_require_authority_before_lore(self):
        state = self.start()
        before = self.files()
        for method in ("4d6 drop lowest", "3к6", "4д6", "4Д6", "4 d 6", "4 К 6",
                       "4\u00a0Д\u00a06", "Случайная генерация", "random",
                       "6х4д6", "6x4d6 drop lowest", "6×4д6", "6Х4К6", "6 X 4 d 6", "6xD6"):
            with self.subTest(method=method):
                agreed = initial()
                agreed["fields"]["Ability score method"] = method
                with self.assertRaisesRegex(ValidationError, "roll authority"):
                    preview(self.root, intent(state, "campaign-initialize", agreed, False))
                with self.assertRaisesRegex(ValidationError, "roll authority"):
                    submit(self.root, "00000001", intent(state, "campaign-initialize", agreed))
                self.assertEqual(self.files(), before)
                agreed["fields"]["Roll authority"] = "Ведущий"
                plan = preview(self.root, intent(state, "campaign-initialize", agreed, False))
                self.assertEqual(plan["workflow_stage"], "await-lore")

    def test_repeated_dice_with_authority_and_fixed_scores_without_it(self):
        state = self.start()
        fixed = initial()
        fixed["fields"]["Ability score method"] = "Фиксированная прибавка к 6 характеристикам"
        self.assertEqual(preview(self.root, intent(state, "campaign-initialize", fixed, False))["status"], "PASS")
        agreed = initial()
        agreed["fields"].update({"Ability score method": "6х4д6", "Roll authority": "Ведущий"})
        self.apply("campaign-initialize", agreed, "await-lore")
        self.assertIn("- Roll authority: Ведущий", (self.root / "CAMPAIGN.md").read_text(encoding="utf-8"))

    def test_short_reference_access_reports_exact_value_without_writing(self):
        state = self.start()
        agreed = initial()
        agreed["fields"]["Baseline reference access"] = "degraded"
        before = self.files()
        with self.assertRaisesRegex(ValidationError, r"model-knowledge-only \(degraded\)"):
            preview(self.root, intent(state, "campaign-initialize", agreed, False))
        self.assertEqual(self.files(), before)

    def test_shorthand_is_checked_in_configuration_writes_and_legacy_setup_is_readable(self):
        self.start("await-lore")
        path = self.root / "CAMPAIGN.md"
        text = path.read_text(encoding="utf-8").replace("standard array", "4Д6")
        text = text.replace("- Roll authority: none", "- Roll authority: not-set")
        self.assertIn("- Roll authority: not-set", text)
        with self.assertRaisesRegex(ValidationError, "roll authority"):
            validate(self.root, overrides={"CAMPAIGN.md": text.encode()})
        path.write_bytes(text.encode())
        self.assertEqual(build_context(self.root, "bootstrap")["workflow_stage"], "await-lore")

    def test_reference_digest_and_conflicting_replay(self):
        state = self.start()
        ref = self.root / "references/rules.txt"
        ref.write_bytes("Синтетический источник".encode())
        agreed = initial()
        agreed["fields"]["Baseline reference access"] = "local: references/rules.txt"
        with patch("workshop_render.secrets.token_hex", side_effect=AssertionError("preview issued an ID")):
            plan = preview(self.root, intent(state, "campaign-initialize", agreed, False))
        digest = hashlib.sha256(ref.read_bytes()).hexdigest()
        self.assertEqual(plan["baseline_reference_sha256"], digest)
        agreed["fields"]["Baseline reference SHA-256"] = digest
        self.apply("campaign-initialize", agreed, "await-lore")
        self.assertIn(hashlib.sha256(ref.read_bytes()).hexdigest(), (self.root / "CAMPAIGN.md").read_text("utf-8"))
        before = self.files()
        with self.assertRaisesRegex(ValidationError, "conflict"):
            submit(self.root, "00000001", intent(state, "campaign-initialize", initial(1)))
        with self.assertRaisesRegex(ValidationError, "Stale"):
            submit(self.root, "00000002", intent(state, "campaign-initialize", initial(1)))
        with self.assertRaisesRegex(ValidationError, "heading"):
            submit(self.root, "00000002", intent(validate(self.root), "lore-approve",
                                                 {**lore(), "introduction": "Порт\n## DM Spoilers\nТайна"}))
        self.assertEqual(self.files(), before)

    def test_reference_approval_binds_bytes_before_writing_and_during_retry(self):
        state = self.start()
        tx = "00000001"
        ref = self.root / "references/rules.txt"
        ref.write_bytes(b"edition A")
        data = initial()
        data["fields"]["Baseline reference access"] = "local: references/rules.txt"
        op = "campaign-initialize"
        before = self.files()
        plan = preview(self.root, intent(state, op, data, False))
        with self.assertRaisesRegex(ValidationError, "SHA-256"):
            submit(self.root, tx, intent(state, op, data))
        self.assertEqual(self.files(), before)
        data["fields"]["Baseline reference SHA-256"] = plan["baseline_reference_sha256"]
        for content in (None, b"edition B"):
            if content is None:
                ref.unlink()
            else:
                ref.write_bytes(content)
            before = self.files()
            with self.assertRaises(ValidationError):
                preview(self.root, intent(state, op, data, False))
            with self.assertRaises(ValidationError):
                submit(self.root, tx, intent(state, op, data))
            self.assertEqual(self.files(), before)
        ref.write_bytes(b"edition A")
        request = intent(state, op, data)
        with interrupt_before_replace(self.root / "transactions" / tx / "intent.json"):
            submit(self.root, tx, request)
        ref.write_bytes(b"edition B")
        before = self.files()
        with self.assertRaisesRegex(ValidationError, "SHA-256"):
            submit(self.root, tx, request)
        self.assertEqual(self.files(), before)
        ref.write_bytes(b"edition A")
        self.assertFalse(submit(self.root, tx, request)["replayed"])
        self.assertTrue(submit(self.root, tx, request)["replayed"])

    def test_nonlocal_source_cannot_override_automatic_digest(self):
        state = self.start()
        for access in ("model-knowledge-only (degraded)", "remote: https://example.org/rules"):
            data = initial()
            data["fields"]["Baseline reference access"] = access
            data["fields"]["Baseline reference SHA-256"] = "a" * 64
            with self.assertRaises(ValidationError):
                preview(self.root, intent(state, "campaign-initialize", data, False))

    def test_item_grant_is_approved_but_not_yet_owned(self):
        self.start("between-adventures")
        data = adventure("pc-01")
        card = item_from_card(item_card("arrow", 1))
        del card["quantity"]
        data["reward_items"] = [card]
        data["participants"][0]["success"].update(items={"arrow": 3}, markers=["harbor"])
        path = self.root / "characters/pc-01.md"
        old = path.read_bytes()
        self.apply("adventure-approve", data, "between-adventures")
        self.assertIn("items=arrow:3 | markers=harbor", (self.root / "adventures/0002.md").read_text("utf-8"))
        self.apply("adventure-activate", {"adventure_id": "0002"}, "playable")
        self.assertEqual(path.read_bytes(), old)

    def test_recovery_reuses_campaign_id_even_if_first_render_is_interrupted(self):
        request = intent(self.start(), "campaign-initialize", initial())
        tx = "00000001"
        folder = self.root / "transactions" / tx
        with interrupt_before_replace(folder / "new/CAMPAIGN.md"):
            submit(self.root, tx, request)
        pending = json.loads((folder / "render-pending.json").read_bytes())
        with patch("workshop_render.secrets.token_hex", side_effect=AssertionError("new campaign")):
            result = commit_intent(self.root, tx)
        self.assertEqual(result["campaign_id"], pending["campaign_id"])
        self.assertTrue(submit(self.root, tx, request)["replayed"])

    def test_adventure_checks_eligibility_rewards_and_activation_revision(self):
        state = self.start("between-adventures")
        missing = adventure("pc-01")
        del missing["participants"][0]["abandon"]
        negative = adventure("pc-01")
        negative["participants"][0]["success"]["gp"] = -1
        before = self.files()
        for data in (missing, negative, adventure("pc-01", "pc-01"), adventure("pc-09")):
            with self.assertRaises(ValidationError):
                submit(self.root, "00000007", intent(state, "adventure-approve", data))
            self.assertEqual(before, self.files())
        result = self.apply("adventure-approve", adventure("pc-01"), "between-adventures")
        self.assertEqual(result["adventure_candidate"], "0002")
        request = intent(result, "adventure-activate", {"adventure_id": "0002"})
        with self.assertRaises(ValidationError):
            submit(self.root, "00000008", intent(result, "adventure-activate", {"adventure_id": "0001"}))
        def pause_or_resume(tx, operation):
            current = validate(self.root)
            body = intent(current, operation, {})
            body["mutations"] = [{"op": operation}]
            folder = self.root / "transactions" / tx
            folder.mkdir()
            (folder / "intent.json").write_bytes(json.dumps(body).encode())
            commit_intent(self.root, tx)

        pause_or_resume("00000008", "campaign-pause")
        with self.assertRaisesRegex(ValidationError, "paused"):
            submit(self.root, "00000009", request)
        pause_or_resume("00000009", "campaign-resume")
        with self.assertRaisesRegex(ValidationError, "Stale"):
            submit(self.root, "00000010", request)
        self.assertFalse((self.root / "transactions/00000010").exists())
        self.apply("adventure-activate", {"adventure_id": "0002"}, "playable")

    def test_interrupted_second_adventure_approval_and_activation_can_be_resubmitted(self):
        self.start("between-adventures")
        prior = (self.root / "adventures/0001.md").read_bytes()
        for tx, op, data, target in (
            ("00000007", "adventure-approve", adventure("pc-01"), "adventures/0002.md"),
            ("00000008", "adventure-activate", {"adventure_id": "0002"}, "SAVE.md"),
        ):
            with self.subTest(op=op):
                baseline = validate(self.root)
                request = intent(baseline, op, data)
                with interrupt_before_replace(self.root / target):
                    submit(self.root, tx, request)
                result = submit(self.root, tx, request)
                self.assertEqual(result["save_revision"], baseline["save_revision"] + 1)
                self.assertFalse(result["replayed"])
                self.assertTrue(submit(self.root, tx, request)["replayed"])
                self.assertEqual(prior, (self.root / "adventures/0001.md").read_bytes())
        self.assertEqual(validate(self.root)["active_adventure"], "0002")

    def test_replacement_recovers_and_preserves_awards(self):
        state = self.start("between-adventures")
        request = intent(state, "character-replace", {"retire": "pc-01", "hero": hero("pc-02", "Вера")})
        with interrupt_before_replace(self.root / "characters/pc-02.md"):
            submit(self.root, "00000007", request)
        result = apply_or_recover(self.root, self.root / "transactions/00000007")
        self.assertEqual(result["character_count"], 2)
        old = (self.root / "characters/pc-01.md").read_text(encoding="utf-8")
        self.assertIn("- Character status: retired", old)
        self.assertEqual(old.count("- Award: adventure=0001"), 1)
        self.assertTrue(submit(self.root, "00000007", request)["replayed"])
        self.apply("adventure-approve", adventure("pc-02"), "between-adventures")
        self.apply("adventure-activate", {"adventure_id": "0002"}, "playable")

    def test_no_roll_in_approval_and_no_gameplay_changes_from_unapproved_intent(self):
        state = self.start("between-adventures")
        tx = "00000007"
        resolve_check(self.root, tx, "roll-1", "1d20", "normal", 12, actor="pc-01")
        request = intent(state, "adventure-approve", adventure("pc-01"))
        path = self.root / "transactions" / tx / "intent.json"
        path.write_bytes(json.dumps(request).encode())
        before = self.files()
        with self.assertRaisesRegex(ValidationError, "cannot consume dice"):
            render(self.root, tx)
        self.assertEqual(self.files(), before)
