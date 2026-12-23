"""Tests for paywall / video-stub recovery heuristics."""

from __future__ import annotations

import unittest

from newscatcher.article_recover import (
    _strip_archive_comments,
    html_looks_paywalled,
    looks_like_times_teaser,
    looks_like_video_stub,
)
from newscatcher.extract import ExtractedArticle, extract_article


def _article(text: str, title: str | None = "Title") -> ExtractedArticle:
    return ExtractedArticle(
        title=title, author=None, date=None, text=text, images=[]
    )


class TestArticleRecoverHeuristics(unittest.TestCase):
    def test_wapo_restricted_json_is_paywalled(self) -> None:
        html = '<script id="__NEXT_DATA__">{"restricted":true}</script>'
        article = _article("Short teaser paragraph about the news.")
        self.assertTrue(
            html_looks_paywalled(
                html,
                article,
                "https://www.washingtonpost.com/politics/2026/12/16/example/",
            )
        )

    def test_full_article_is_not_paywalled(self) -> None:
        html = "<html><body><article><p>" + ("word " * 400) + "</p></article></body></html>"
        article = _article("word " * 400)
        self.assertFalse(
            html_looks_paywalled(
                html,
                article,
                "https://arstechnica.com/space/2026/12/example/",
            )
        )

    def test_times_empty_body_is_teaser(self) -> None:
        html = (
            '<html><body><h1>Headline</h1>'
            '<div class="article-content-wrapper alignfull"></div>'
            '<script src="https://assets.zephr.com/zephr-browser.js"></script>'
            "</body></html>"
        )
        article = _article("Headline standfirst only.")
        self.assertTrue(
            looks_like_times_teaser(
                html,
                article,
                "https://www.thetimes.com/us/american-politics/article/example/",
            )
        )
        self.assertFalse(
            looks_like_times_teaser(
                html,
                article,
                "https://www.reuters.com/world/example/",
            )
        )

    def test_video_stub_detection(self) -> None:
        article = _article("President Donald Trump says a ceasefire was agreed.")
        self.assertTrue(
            looks_like_video_stub(
                "https://www.usatoday.com/videos/news/2026/12/11/example/1/",
                article,
            )
        )
        self.assertFalse(
            looks_like_video_stub(
                "https://www.usatoday.com/story/news/2026/12/11/example/1/",
                article,
            )
        )

    def test_strip_archive_comments(self) -> None:
        text = (
            "The ceasefire would last through the holidays.\n\n"
            "By joining the conversation you are accepting our community rules.\n\n"
            "A reader comment."
        )
        cleaned = _strip_archive_comments(text)
        self.assertIn("ceasefire would last", cleaned)
        self.assertNotIn("reader comment", cleaned)

    def test_comment_strip_during_extract(self) -> None:
        html = """
<html><body><article>
<p>Officials said the talks would continue after the holiday weekend ended.</p>
<p>By joining the conversation you are accepting our community rules and terms.</p>
<p>This reader comment should not appear in the article body at all.</p>
</article></body></html>
""".encode()
        article = extract_article(html, "https://www.wsj.com/world/example/")
        self.assertIn("talks would continue", article.text)
        self.assertNotIn("reader comment", article.text)


if __name__ == "__main__":
    unittest.main()
