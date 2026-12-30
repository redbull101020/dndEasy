"""Snapshot completeness and context limits for V4.2.1."""

import json
import tempfile
import unittest
from pathlib import Path

from snapshot import create_snapshot
from test_validate_runtime import Fixture, line, sha
from turn_context import (PROFILE_DATA_LIMITS, PROFILE_OUTPUT_LIMITS, assert_bootstrap_available,
                          build_context, compact_json)
from v4_core import ValidationError, validate


class ContextV421Tests(unittest.TestCase):
    def fixture(self, party=1):
        fixture = Fixture("playing", party=party)
        self.addCleanup(fixture.close)
        return fixture

    def check_budget(self, result):
        profile = result["profile"]
        self.assertLessEqual(len(compact_json(result["data"])), PROFILE_DATA_LIMITS[profile])
        self.assertLessEqual(len(compact_json(result)), PROFILE_OUTPUT_LIMITS[profile])
        if "metrics" in result:
            self.assertEqual(result["metrics"]["output_chars"], len(compact_json(result)))

    def test_snapshot_rejects_case_variants_before_publishing(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        for name, other in (("LORE.md", "Lore.md"), ("characters", "Characters"), ("journal", "Journal")):
            with self.subTest(name=name):
                target = Path(workspace.name) / f"snapshot-{name}"
                root = self.fixture().root
                (root / "journal/0001.md").write_bytes(b"history")
                (root / name).rename(root / "temporary")
                (root / "temporary").rename(root / other)
                with self.assertRaises(ValidationError):
                    create_snapshot(root, target)
                self.assertFalse(target.exists())
                self.assertTrue((root / other).exists())

    def test_escaped_handoff_with_all_sections_oversized(self):
        fixture = self.fixture(12)
        root = fixture.root
        recent = '"' * 4096
        text = "Сцена " * 48
        save = line((root / "SAVE.md").read_text(encoding="utf-8"), "Recent context", recent)
        for key in ("Campaign time", "Last transition", "Location", "Situation", "Visible entities", "Immediate dangers"):
            save = line(save, key, text.strip())
        # Keep the oversized combat payload in a free-text field, not the status enum.
        save = save.replace("- Status: inactive", "- Status: active\n- Round: 1\n- Situation: " + text.strip())
        for section in ("Active Quests", "Active World State", "Secret Facts", "Clocks",
                        "NPC Intentions", "Plans"):
            save = save.replace(f"## {section}\n", f"## {section}\n\n{text.strip()}\n")
        for relative, key in (("LORE.md", "Lore sha256"), ("CAMPAIGN_STORY.md", "Story sha256")):
            document = (root / relative).read_text(encoding="utf-8")
            for section in ("Player Introduction", "Campaign Goal"):
                document = document.replace(f"## {section}\n", f"## {section}\n\n{text.strip()}\n")
            fixture.update(relative, document)
            save = line(save, key, sha(document))
        campaign = (root / "CAMPAIGN.md").read_text(encoding="utf-8")
        for section in ("House Rules", "Persistent Rulings", "Campaign Premise", "Narrative Direction",
                        "Player Preferences", "World and Rules Tracking", "Play Style"):
            campaign = campaign.replace(f"## {section}\n", f"## {section}\n\n{text.strip()}\n")
        for key in ("Control mode", "Lines", "Roll authority"):
            campaign = line(campaign, key, '"' * 2048)
        fixture.update("CAMPAIGN.md", campaign)
        fixture.update("SAVE.md", save)
        state = validate(root)
        assert_bootstrap_available(root, state, {})
        for profile in ("bootstrap", "session"):
            result = build_context(root, profile, debug=True)
            self.check_budget(result)
            public = result["data"]["player_visible"]
            self.assertEqual(public["scene"]["recent_context"], recent)
            key = public["campaign"]["deferred"]
            content, offset = [], 0
            while offset is not None:
                page = build_context(root, profile, component=key, offset=offset,
                                     expected_save_revision=result["save_revision"], debug=True)
                self.check_budget(page)
                self.assertFalse(page["data"]["dm_private"])
                selected = page["data"]["player_visible"]
                content.append(selected["content"])
                offset = selected["next_offset"]
            self.assertIn('"' * 2048, json.loads("".join(content))["content_boundaries"])

    def history(self, count, status):
        fixture = self.fixture()
        root = fixture.root
        entries = []
        for number in range(2, count + 2):
            character = line(fixture.character(number), "Character status", status)
            if status == "dead":
                character = line(character, "HP (current / max)", "0 / 12")
            fixture.update(f"characters/pc-{number:02d}.md", character)
            entries.append(f"- Character: pc-{number:02d} | revision: 1 | sha256: {sha(character)}")
        save = (root / "SAVE.md").read_text(encoding="utf-8")
        if status == "dead":
            save = line(save, "Player characters", ", ".join(f"pc-{n:02d}" for n in range(1, count + 2)))
            save = line(save, "Recent context", '"' * 4096)
        fixture.update("SAVE.md", save.replace("## Player Characters\n\n", "## Player Characters\n\n" +
                                                "\n".join(entries) + "\n"))
        return root

    def test_debug_with_retired_characters_stays_in_budget(self):
        root = self.history(150, "retired")
        ordinary = build_context(root, "bootstrap")
        result = build_context(root, "bootstrap", debug=True)
        self.check_budget(result)
        self.assertEqual(result["data"], ordinary["data"])
        self.assertEqual(len(result["data"]["player_visible"]["party"]), 1)
        self.assertNotIn("characters/pc-02.md", result["source_hashes"])
        self.assertEqual(result["character_hashes_summary"]["count"], 151)
        self.check_budget(build_context(root, "bootstrap", component="player_visible.party",
                                        expected_save_revision=result["save_revision"], debug=True))

    def test_debug_compacts_large_hash_lists_without_losing_party_members(self):
        root = self.history(40, "dead")
        result = build_context(root, "bootstrap", debug=True)
        self.check_budget(result)
        self.assertEqual(result["data"], build_context(root, "bootstrap")["data"])
        self.assertIn("SAVE.md", result["source_hashes"])
        hashes = {f"characters/{path.name}": sha(path.read_text(encoding="utf-8"))
                  for path in (root / "characters").glob("pc-*.md")}
        self.assertEqual(result["character_hashes_summary"], {"count": 41, "sha256": sha(compact_json(hashes))})


if __name__ == "__main__":
    unittest.main()
