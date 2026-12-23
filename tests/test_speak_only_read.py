"""Tests for the speak-only Read article button."""

from __future__ import annotations

import unittest

import News_bot as bot


class TestAfterAudioKeyboard(unittest.TestCase):
    def test_default_keyboard_has_no_read_article(self) -> None:
        markup = bot._after_audio_keyboard("tok")
        labels = [
            button.text
            for row in markup.inline_keyboard
            for button in row
        ]
        self.assertNotIn("Read article", labels)
        self.assertEqual(labels[0], "Fix a word")
        self.assertTrue(all(len(row) <= 2 for row in markup.inline_keyboard))

    def test_speak_only_keyboard_puts_read_article_first(self) -> None:
        markup = bot._after_audio_keyboard("tok", include_read_article=True)
        first = markup.inline_keyboard[0][0]
        self.assertEqual(first.text, "Read article")
        self.assertEqual(first.callback_data, bot._CALLBACK_READ)
        labels = [
            button.text
            for row in markup.inline_keyboard
            for button in row
        ]
        self.assertIn("Fix a word", labels)
        self.assertIn("Add article to Fix a Word list", labels)
        self.assertTrue(all(len(row) <= 2 for row in markup.inline_keyboard))
        self.assertEqual(len(markup.inline_keyboard[0]), 2)


class TestArticleActionsKeyboard(unittest.TestCase):
    def test_normal_keyboard_includes_speak_in_two_columns(self) -> None:
        markup = bot._article_actions_keyboard(wrong_token="tok")
        labels = [button.text for row in markup.inline_keyboard for button in row]
        self.assertIn("Speak to me", labels)
        self.assertEqual(labels[0], "Speak to me")
        self.assertTrue(all(len(row) <= 2 for row in markup.inline_keyboard))
        self.assertEqual(len(markup.inline_keyboard[0]), 2)

    def test_speak_only_replaces_speak_with_read_article(self) -> None:
        markup = bot._article_actions_keyboard(wrong_token="tok", speak_only=True)
        labels = [button.text for row in markup.inline_keyboard for button in row]
        self.assertNotIn("Speak to me", labels)
        self.assertEqual(labels[0], "Read article")
        self.assertIn("Save to disk", labels)
        self.assertIn("Eliminate phrase", labels)
        self.assertIn("Something wrong?", labels)
        self.assertTrue(all(len(row) <= 2 for row in markup.inline_keyboard))

    def test_generating_replaces_speak_with_read_article(self) -> None:
        markup = bot._article_actions_keyboard(wrong_token="tok", generating=True)
        labels = [button.text for row in markup.inline_keyboard for button in row]
        self.assertNotIn("Speak to me", labels)
        self.assertEqual(labels[0], "Read article")
        self.assertEqual(
            markup.inline_keyboard[0][0].callback_data, bot._CALLBACK_READ
        )

    def test_swap_helpers_keep_other_buttons(self) -> None:
        original = bot._article_actions_keyboard(wrong_token="tok")
        generating = bot._keyboard_with_read_instead_of_speak(original)
        labels = [button.text for row in generating.inline_keyboard for button in row]
        self.assertEqual(labels[0], "Read article")
        self.assertNotIn("Speak to me", labels)
        self.assertIn("Save to disk", labels)
        restored = bot._keyboard_with_speak_instead_of_read(generating)
        restored_labels = [
            button.text for row in restored.inline_keyboard for button in row
        ]
        self.assertEqual(restored_labels[0], "Speak to me")
        self.assertNotIn("Read article", restored_labels)

    def test_settings_keyboard_is_two_columns(self) -> None:
        from newscatcher.user_settings_store import default_user_settings

        markup = bot._settings_keyboard(default_user_settings())
        self.assertEqual(len(markup.inline_keyboard[0]), 2)
        self.assertTrue(all(len(row) <= 2 for row in markup.inline_keyboard))
        labels = [button.text for row in markup.inline_keyboard for button in row]
        self.assertEqual(
            labels,
            ["Nerd flash: ON", "TTS ETA: ON", "Speak only: OFF"],
        )


if __name__ == "__main__":
    unittest.main()
