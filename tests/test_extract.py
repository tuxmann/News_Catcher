"""Offline extraction tests using saved HTML fixtures."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from newscatcher.extract import extract_article

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

# (filename, fake canonical URL, substring expected in extracted text)
CASES: list[tuple[str, str, str]] = [
    (
        "economist_sample.html",
        "https://www.economist.com/finance/2024/01/01/fake",
        "inflation",
    ),
    (
        "reuters_sample.html",
        "https://www.reuters.com/markets/fake-article/",
        "equities",
    ),
    (
        "washingtonpost_sample.html",
        "https://www.washingtonpost.com/politics/fake/",
        "Lawmakers",
    ),
    (
        "intercept_sample.html",
        "https://theintercept.com/2024/01/01/fake/",
        "records",
    ),
    (
        "nypost_sample.html",
        "https://nypost.com/fake-article/",
        "Soho",
    ),
]


class TestParagraphPreservation(unittest.TestCase):
    def test_removes_standalone_sign_up_here_paragraph(self) -> None:
        html = b"""<html><body><article>
<p>Real body.</p>
<p>Sign up here.</p>
<p>More body.</p>
</article></body></html>"""
        article = extract_article(html, "https://www.reuters.com/world/example/")
        self.assertNotIn("Sign up here", article.text)
        self.assertIn("Real body", article.text)
        self.assertIn("More body", article.text)

    def test_sign_up_here_paragraph_match_is_case_insensitive(self) -> None:
        html = b"""<html><body><article>
<p>Lead.</p>
<p>SIGN UP HERE.</p>
<p>Tail.</p>
</article></body></html>"""
        article = extract_article(html, "https://www.reuters.com/world/example/")
        self.assertNotIn("SIGN UP HERE", article.text)
        self.assertIn("Lead", article.text)
        self.assertIn("Tail", article.text)

    def test_keeps_sign_up_here_when_not_its_own_paragraph(self) -> None:
        html = b"""<html><body><article>
<p>For more, Sign up here. We continue.</p>
</article></body></html>"""
        article = extract_article(html, "https://www.reuters.com/world/example/")
        self.assertIn("Sign up here", article.text)

    def test_removes_link_only_paragraph(self) -> None:
        html = b"""<html><body><article>
<p>Real body.</p>
<p>https://www.example.com/related-article</p>
<p>More body.</p>
</article></body></html>"""
        article = extract_article(html, "https://www.reuters.com/world/example/")
        self.assertIn("Real body", article.text)
        self.assertIn("More body", article.text)
        self.assertNotIn("related-article", article.text)

    def test_removes_stray_asterisk_paragraphs(self) -> None:
        html = b"""<html><body><article>
<p>He also refused to lay out a timetable for ending the conflict.</p>
<p>* *</p>
</article></body></html>"""
        article = extract_article(html, "https://www.reuters.com/world/example/")
        self.assertIn("timetable", article.text)
        self.assertNotRegex(article.text, r"^\s*\*\s*\*\s*$", msg=article.text)
        self.assertNotIn("* *", article.text)

    def test_keeps_real_italic_emphasis(self) -> None:
        html = b"""<html><body><article>
<p>She said <em>never again</em> after the vote.</p>
</article></body></html>"""
        article = extract_article(html, "https://www.reuters.com/world/example/")
        self.assertIn("never again", article.text)

    def test_trafilatura_keeps_blank_lines_between_p_tags(self) -> None:
        html = b"""<html><body><article>
<p>First paragraph here.</p>
<p>Second paragraph here.</p>
<p>Third mentions Kuwait.</p>
</article></body></html>"""
        article = extract_article(html, "https://www.reuters.com/world/example/")
        self.assertIn("here.\n\nSecond", article.text)
        self.assertGreaterEqual(article.text.count("\n\n"), 2)
        self.assertIn("Kuwait", article.text)


class TestImageExtraction(unittest.TestCase):
    def test_extracts_figure_images_with_captions(self) -> None:
        html = b"""<html><body><article>
<figure>
  <img src="/img/one.jpg" alt="Alt one"/>
  <figcaption>Caption one</figcaption>
</figure>
<figure>
  <img src="https://cdn.example.com/two.webp" alt="Alt two"/>
  <figcaption>Caption two</figcaption>
</figure>
</article></body></html>"""
        article = extract_article(html, "https://www.reuters.com/world/example/")
        self.assertGreaterEqual(len(article.images), 2)
        self.assertEqual(article.images[0].url, "https://www.reuters.com/img/one.jpg")
        self.assertEqual(article.images[0].caption, "Caption one")
        self.assertEqual(article.images[1].url, "https://cdn.example.com/two.webp")
        self.assertEqual(article.images[1].caption, "Caption two")

    def test_extracts_json_ld_image_entries(self) -> None:
        html = b"""<html><head>
<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "NewsArticle",
  "image": [
    {"url": "https://images.example.com/slide1.jpg", "caption": "Slide 1 caption"},
    {"url": "https://images.example.com/slide2.jpg", "caption": "Slide 2 caption"},
    {"url": "https://images.example.com/slide3.jpg", "caption": "Slide 3 caption"}
  ]
}
</script>
</head><body><p>Body text</p></body></html>"""
        article = extract_article(html, "https://www.reuters.com/world/example/")
        urls = [img.url for img in article.images]
        captions = [img.caption for img in article.images]
        self.assertIn("https://images.example.com/slide1.jpg", urls)
        self.assertIn("https://images.example.com/slide2.jpg", urls)
        self.assertIn("https://images.example.com/slide3.jpg", urls)
        self.assertIn("Slide 1 caption", captions)
        self.assertIn("Slide 2 caption", captions)
        self.assertIn("Slide 3 caption", captions)


class TestExtractFixtures(unittest.TestCase):
    def test_each_fixture_returns_non_empty_body(self) -> None:
        for filename, url, needle in CASES:
            path = FIXTURES_DIR / filename
            with self.subTest(filename=filename):
                raw = path.read_bytes()
                article = extract_article(raw, url)
                self.assertTrue(article.text.strip(), f"empty text for {filename}")
                self.assertIn(
                    needle.lower(),
                    article.text.lower(),
                    f"expected {needle!r} in extraction for {filename}",
                )


class TestBloombergNextData(unittest.TestCase):
    def test_reads_full_body_from_next_data_not_dom_teaser(self) -> None:
        next_payload = {
            "props": {
                "pageProps": {
                    "story": {
                        "headline": "Sample Bloomberg Column",
                        "byline": "Jane Doe",
                        "publishedAt": "2026-12-02T12:33:04.740Z",
                        "body": {
                            "type": "document",
                            "content": [
                                {
                                    "type": "paragraph",
                                    "content": [
                                        {
                                            "type": "text",
                                            "value": "Teaser paragraph one about big government.",
                                        }
                                    ],
                                },
                                {
                                    "type": "paragraph",
                                    "content": [
                                        {
                                            "type": "text",
                                            "value": "Teaser paragraph two stays visible in the DOM.",
                                        }
                                    ],
                                },
                                {"type": "inline-recirc", "content": []},
                                {
                                    "type": "paragraph",
                                    "content": [
                                        {
                                            "type": "text",
                                            "value": (
                                                "Hidden metered paragraph three mentions "
                                                "tariffs and Nvidia boardroom pressure."
                                            ),
                                        }
                                    ],
                                },
                                {
                                    "type": "paragraph",
                                    "content": [
                                        {
                                            "type": "text",
                                            "value": "More From Bloomberg Opinion:",
                                        }
                                    ],
                                },
                                {
                                    "type": "paragraph",
                                    "content": [
                                        {
                                            "type": "text",
                                            "value": (
                                                "Want more Bloomberg Opinion? "
                                                "OPIN <GO>. Or subscribe to our daily newsletter."
                                            ),
                                        }
                                    ],
                                },
                            ],
                        },
                    }
                }
            }
        }
        html = f"""
<html><body>
<article>
<p>Teaser paragraph one about big government.</p>
<p>Teaser paragraph two stays visible in the DOM.</p>
</article>
<script id="__NEXT_DATA__" type="application/json">{json.dumps(next_payload)}</script>
</body></html>
""".encode()
        article = extract_article(
            html,
            "https://www.bloomberg.com/opinion/articles/2026-12-02/sample",
        )
        self.assertEqual(article.title, "Sample Bloomberg Column")
        self.assertEqual(article.author, "Jane Doe")
        self.assertEqual(article.date, "2026-12-02T12:33:04.740Z")
        self.assertIn("tariffs and Nvidia boardroom pressure", article.text)
        self.assertIn("Teaser paragraph one", article.text)
        self.assertNotIn("More From Bloomberg Opinion", article.text)
        self.assertNotIn("OPIN <GO>", article.text)
        self.assertGreater(article.text.count("\n\n"), 1)


class TestFusionAndParagraphFallback(unittest.TestCase):
    def test_tampa_fusion_global_content(self) -> None:
        html = """
<html><body>
<p>Anyone can view a sampling of recent comments.</p>
<script>
Fusion.globalContent = {"headlines":{"basic":"Pilot arrested"},"credits":{"by":[{"name":"David Goodhue"}]},"first_publish_date":"2026-12-14T12:00:00Z","content_elements":[
{"type":"text","content":"Steven Mylrea was arrested in Central Florida Saturday after a confrontation."},
{"type":"text","content":"His arrest came about two hours after a disturbance at a motel."},
{"type":"text","content":"On Monday he was still in jail on battery charges."}
]};
</script>
</body></html>
""".encode()
        article = extract_article(
            html,
            "https://www.tampabay.com/news/florida/2026/12/14/example/",
        )
        self.assertEqual(article.title, "Pilot arrested")
        self.assertEqual(article.author, "David Goodhue")
        self.assertIn("Steven Mylrea was arrested", article.text)
        self.assertIn("still in jail", article.text)
        self.assertNotIn("sampling of recent comments", article.text)

    def test_prefers_article_paragraphs_when_longer(self) -> None:
        paras = "".join(
            f"<p>Paragraph {i} of the full Ars Technica story continues with enough words to count as body copy for extraction fallback.</p>"
            for i in range(1, 9)
        )
        html = f"""
<html><body>
<article>
<p>Short teaser only.</p>
{paras}
</article>
</body></html>
""".encode()
        article = extract_article(html, "https://arstechnica.com/space/2026/12/example/")
        self.assertIn("Paragraph 8 of the full Ars Technica story", article.text)

    def test_wsj_flattened_body(self) -> None:
        payload = {
            "props": {
                "pageProps": {
                    "articleData": {
                        "headline": "Ceasefire talks continue",
                        "authors": [{"content": {"byline": "Jane Reporter"}}],
                        "publishedDateTimeUtc": "2026-12-11T16:00:00Z",
                        "flattenedBody": [
                            {"__typename": "ImageArticleBody", "altText": "Photo"},
                            {
                                "__typename": "ParagraphArticleBody",
                                "content": [
                                    {"text": "WASHINGTON—Negotiators described a longer ceasefire window."}
                                ],
                            },
                            {
                                "__typename": "ParagraphArticleBody",
                                "content": [
                                    {"text": "Officials said talks would resume after the holiday weekend."}
                                ],
                            },
                        ],
                    }
                }
            }
        }
        html = (
            "<html><body><article><p>Teaser only.</p></article>"
            f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script>'
            "</body></html>"
        ).encode()
        article = extract_article(
            html,
            "https://www.wsj.com/world/example-ceasefire-article",
        )
        self.assertEqual(article.title, "Ceasefire talks continue")
        self.assertEqual(article.author, "Jane Reporter")
        self.assertIn("longer ceasefire window", article.text)
        self.assertIn("resume after the holiday weekend", article.text)


class TestTimesExtract(unittest.TestCase):
    def test_unlocked_times_body_uses_article_wrapper(self) -> None:
        html = """
<html><body>
<h1>Revealed, the mission to change Trump's mind on Ukraine</h1>
<h2 class="article--title-container--standfirst">Laura Loomer met Zelensky in Kyiv.</h2>
<div class="article-content-wrapper alignfull">
<p>It was an image that captured the world's attention. Laura Loomer sat opposite Volodymyr Zelensky in Kyiv, Ukraine, after a year of harsh criticism.</p>
<p>Trump seemed impressed and shared a clip of the interview with the caption very good as talks continued ahead of the Oval Office meeting.</p>
<p>For some behind the scenes, this has been a mission long in the making: trying to convert a sceptical Trump and his supporters to the Ukrainian cause.</p>
</div>
</body></html>
""".encode()
        article = extract_article(
            html,
            "https://www.thetimes.com/us/american-politics/article/example/",
        )
        self.assertIn("Laura Loomer met Zelensky", article.text)
        self.assertIn("captured the world's attention", article.text)
        self.assertIn("mission long in the making", article.text)
        self.assertGreaterEqual(article.text.count("\n\n"), 2)


class TestPeopleMntlExtract(unittest.TestCase):
    def test_people_structured_content_keeps_paragraphs_and_need_to_know(self) -> None:
        raw = (FIXTURES_DIR / "people_sample.html").read_bytes()
        article = extract_article(
            raw,
            "https://people.com/linda-beall-socialite-who-vanished-while-looking-for-her-cat-after-attending-charity-dinner-found-dead-12364305",
        )
        self.assertEqual(article.title, "Socialite Who Vanished Found Dead")
        self.assertEqual(article.author, "Brian Brant; Kimberlee Speakman")
        self.assertIn("NEED TO KNOW", article.text)
        self.assertIn("• Investigators previously said no criminality was suspected", article.text)
        self.assertIn("70-year-old Arkansas socialite", article.text)
        self.assertIn("Neighbor Scott Brewster", article.text)
        self.assertGreaterEqual(article.text.count("\n\n"), 4)
        self.assertNotIn("VIPs Get More", article.text)
        self.assertNotIn("Related Stories", article.text)
        self.assertNotIn("free daily newsletter", article.text)
        self.assertNotIn("author bios should not become", article.text)
        self.assertIn("\n• ", article.text)
        self.assertGreater(article.text.count("\n"), 5)


if __name__ == "__main__":
    unittest.main()
