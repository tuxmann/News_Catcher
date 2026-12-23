"""Tests for editing tts_replacements.json."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from newscatcher.tts_normalize import add_literal_replacement, clear_rules_cache, load_tts_replacement_rules


class TestAddLiteralReplacement(unittest.TestCase):
    def setUp(self) -> None:
        clear_rules_cache()

    def tearDown(self) -> None:
        clear_rules_cache()

    def test_add_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tts_replacements.json"
            path.write_text(
                json.dumps({"replacements": [], "regex": []}) + "\n",
                encoding="utf-8",
            )
            added = add_literal_replacement("Polish", "Poleish", path=path)
            self.assertTrue(added)
            rules = load_tts_replacement_rules(path, reload=True)
            self.assertEqual(rules.literals[0].from_text, "Polish")
            self.assertEqual(rules.literals[0].to_text, "Poleish")
            updated = add_literal_replacement("Polish", "Pole-ish", path=path)
            self.assertFalse(updated)
            rules2 = load_tts_replacement_rules(path, reload=True)
            self.assertEqual(rules2.literals[0].to_text, "Pole-ish")

    def test_reloads_when_file_changes_on_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tts_replacements.json"
            path.write_text(
                json.dumps(
                    {"replacements": [{"from": "A", "to": "Alpha"}], "regex": []}
                )
                + "\n",
                encoding="utf-8",
            )
            first = load_tts_replacement_rules(path)
            self.assertEqual(first.literals[0].to_text, "Alpha")

            path.write_text(
                json.dumps(
                    {"replacements": [{"from": "A", "to": "Ay"}], "regex": []}
                )
                + "\n",
                encoding="utf-8",
            )
            second = load_tts_replacement_rules(path)
            self.assertEqual(second.literals[0].to_text, "Ay")
