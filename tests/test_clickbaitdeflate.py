"""Tests for ClickBaitDeflate Ollama summarization."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from newscatcher.clickbaitdeflate import deflate_article, load_prompt


class TestLoadPrompt(unittest.TestCase):
    def test_loads_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "prompt.txt"
            path.write_text("Be concise.\n", encoding="utf-8")
            self.assertEqual(load_prompt(path), "Be concise.")

    def test_empty_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "prompt.txt"
            path.write_text("   \n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                load_prompt(path)


class TestDeflateArticle(unittest.TestCase):
    def _prompt_path(self, tmp: str) -> Path:
        path = Path(tmp) / "prompt.txt"
        path.write_text(
            "Summarize into a brief.\n**1. THE SPOILER**\n",
            encoding="utf-8",
        )
        return path

    @patch("newscatcher.clickbaitdeflate.httpx.Client")
    @patch("newscatcher.clickbaitdeflate.resolve_ollama_model")
    def test_returns_brief(self, mock_resolve, mock_client_cls) -> None:
        mock_resolve.return_value = ("llama3.1:8b", None)
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "response": (
                "**Actionable Intelligence Brief**\n\n"
                "**1. THE SPOILER / CORE NARRATIVE**\n"
                "The author tried open-source tools and failed on one workflow.\n"
            )
        }
        mock_resp.raise_for_status = MagicMock()
        mock_client_cls.return_value.__enter__.return_value.post.return_value = mock_resp

        with tempfile.TemporaryDirectory() as tmp:
            brief, warning = deflate_article(
                title="Open source wall",
                text="Long article about switching to FOSS and hitting a wall.",
                url="https://example.com/story",
                prompt_path=self._prompt_path(tmp),
            )
        self.assertIn("SPOILER", brief)
        self.assertIn("open-source", brief.casefold())
        self.assertIsNone(warning)

    @patch("newscatcher.clickbaitdeflate.httpx.Client")
    @patch("newscatcher.clickbaitdeflate.resolve_ollama_model")
    def test_truncates_long_article(self, mock_resolve, mock_client_cls) -> None:
        mock_resolve.return_value = ("llama3.1:8b", None)
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"response": "Brief text."}
        mock_resp.raise_for_status = MagicMock()
        mock_client = mock_client_cls.return_value.__enter__.return_value
        mock_client.post.return_value = mock_resp

        long_text = "x" * 500
        with tempfile.TemporaryDirectory() as tmp:
            deflate_article(
                title="T",
                text=long_text,
                url="https://example.com/a",
                max_article_chars=100,
                prompt_path=self._prompt_path(tmp),
            )
        sent_prompt = mock_client.post.call_args.kwargs["json"]["prompt"]
        # Truncated body ends with ellipsis inside the prompt.
        self.assertIn("…", sent_prompt)
        self.assertNotIn("x" * 200, sent_prompt)

    @patch("newscatcher.clickbaitdeflate.resolve_ollama_model")
    def test_empty_text_raises(self, mock_resolve) -> None:
        mock_resolve.return_value = ("llama3.1:8b", None)
        with self.assertRaises(ValueError):
            deflate_article(title="T", text="  ", url="https://example.com/a")

    @patch("newscatcher.clickbaitdeflate.httpx.Client")
    @patch("newscatcher.clickbaitdeflate.resolve_ollama_model")
    def test_empty_ollama_response_raises(self, mock_resolve, mock_client_cls) -> None:
        mock_resolve.return_value = ("llama3.1:8b", None)
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"response": "  "}
        mock_resp.raise_for_status = MagicMock()
        mock_client_cls.return_value.__enter__.return_value.post.return_value = mock_resp

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError):
                deflate_article(
                    title="T",
                    text="Some article body.",
                    url="https://example.com/a",
                    prompt_path=self._prompt_path(tmp),
                )

    @patch("newscatcher.clickbaitdeflate.resolve_ollama_model")
    def test_model_unavailable(self, mock_resolve) -> None:
        mock_resolve.return_value = (None, "Cannot reach Ollama")
        with self.assertRaises(RuntimeError) as ctx:
            deflate_article(
                title="T",
                text="Body",
                url="https://example.com/a",
            )
        self.assertIn("Ollama", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
