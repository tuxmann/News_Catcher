"""Tests for per-user Telegram settings toggles."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from newscatcher.user_settings_store import (
    default_user_settings,
    format_settings_text,
    load_user_settings,
    save_user_settings,
    toggle_user_setting,
)


class TestUserSettingsStore(unittest.TestCase):
    def test_defaults_are_on(self) -> None:
        settings = default_user_settings()
        self.assertTrue(settings.show_nerd_flash)
        self.assertTrue(settings.show_tts_eta)
        self.assertFalse(settings.speak_only)

    def test_missing_file_returns_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            settings = load_user_settings(path, 42)
            self.assertTrue(settings.show_nerd_flash)
            self.assertTrue(settings.show_tts_eta)
            self.assertFalse(settings.speak_only)

    def test_toggle_and_persist_per_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            first = toggle_user_setting(path, 1, "show_nerd_flash")
            self.assertFalse(first.show_nerd_flash)
            self.assertTrue(first.show_tts_eta)
            self.assertFalse(first.speak_only)

            second = toggle_user_setting(path, 1, "show_tts_eta")
            self.assertFalse(second.show_nerd_flash)
            self.assertFalse(second.show_tts_eta)

            third = toggle_user_setting(path, 1, "speak_only")
            self.assertTrue(third.speak_only)

            other = load_user_settings(path, 2)
            self.assertTrue(other.show_nerd_flash)
            self.assertTrue(other.show_tts_eta)
            self.assertFalse(other.speak_only)

            reloaded = load_user_settings(path, 1)
            self.assertFalse(reloaded.show_nerd_flash)
            self.assertFalse(reloaded.show_tts_eta)
            self.assertTrue(reloaded.speak_only)

    def test_unknown_toggle_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            with self.assertRaises(ValueError):
                toggle_user_setting(path, 1, "not_a_real_setting")

    def test_format_settings_text(self) -> None:
        settings = default_user_settings()
        text = format_settings_text(settings)
        self.assertIn("Nerd flash after speak: ON", text)
        self.assertIn("TTS ETA on generating message: ON", text)
        self.assertIn("Speak only (skip article text): OFF", text)
        settings.show_nerd_flash = False
        settings.speak_only = True
        text_off = format_settings_text(settings)
        self.assertIn("Nerd flash after speak: OFF", text_off)
        self.assertIn("Speak only (skip article text): ON", text_off)

    def test_save_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            settings = default_user_settings()
            settings.show_tts_eta = False
            save_user_settings(path, 99, settings)
            loaded = load_user_settings(path, 99)
            self.assertTrue(loaded.show_nerd_flash)
            self.assertFalse(loaded.show_tts_eta)


if __name__ == "__main__":
    unittest.main()
