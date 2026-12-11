"""Article text extraction: trafilatura first, readability-lxml fallback."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

from article_filters import strip_eliminated_phrases
from article_format import (
    deduplicate_article_text,
    strip_link_only_paragraphs,
    strip_stray_emphasis_markers,
)
from article_strip import apply_text_strip_rules, prepare_html_for_extract
import trafilatura
from lxml import html
from readability import Document

_NEXT_DATA_RE = re.compile(
    r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)

_BLOOMBERG_BOILERPLATE = re.compile(
    r"^(?:more from bloomberg opinion:|"
    r"want more bloomberg opinion\b|"
    r".*\bopin\s*<go>\b)",
    re.IGNORECASE,
)


@dataclass
class ExtractedArticle:
    title: str | None
    author: str | None
    date: str | None
    text: str
    images: list["ExtractedImage"]


@dataclass
class ExtractedImage:
    url: str
    caption: str | None


_SIGNUP_HOOK_PARAGRAPH = "sign up here."


def strip_newsletter_signup_paragraphs(text: str) -> str:
    """
    Drop paragraph blocks that are only the common newsletter CTA
    \"Sign up here.\" (case-insensitive, whitespace-normalized).
    """
    if not text or not text.strip():
        return text
    parts = [p.strip() for p in re.split(r"\n\s*\n+", text.strip()) if p.strip()]
    kept: list[str] = []
    for p in parts:
        norm = " ".join(p.split()).casefold()
        if norm == _SIGNUP_HOOK_PARAGRAPH:
            continue
        kept.append(p)
    return "\n\n".join(kept)


def normalize_paragraph_spacing(text: str) -> str:
    """
    Ensure blocks are separated by a blank line (\\n\\n) for reading.
    Preserves single newlines inside a block (e.g. two adjacent <p>-s that
    came through as \\n only become \\n\\n; lines that were already \\n\\n stay).
    """
    text = text.strip()
    if not text:
        return ""
    text = re.sub(r"\r\n?", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    if "\n\n" in text:
        return text
    if "\n" in text:
        parts = [p.strip() for p in text.split("\n") if p.strip()]
        return "\n\n".join(parts)
    return text


def _readability_paragraph_text(summary_html: str) -> str:
    """Pull <p> blocks from readability HTML; never collapse the whole doc to one line."""
    tree = html.fromstring(summary_html)
    paras: list[str] = []
    for node in tree.xpath("//p"):
        t = " ".join(node.itertext())
        t = " ".join(t.split())
        if t:
            paras.append(t)
    if paras:
        return "\n\n".join(paras)

    tmp = summary_html
    for br in ("<br />", "<br/>", "<br>"):
        tmp = tmp.replace(br, "\n")
    tree2 = html.fromstring(tmp)
    lines: list[str] = []
    for ln in tree2.text_content().splitlines():
        ln = " ".join(ln.split())
        if ln:
            lines.append(ln)
    if lines:
        return "\n\n".join(lines)

    t = tree.text_content().strip()
    return " ".join(t.split()) if t else ""


def _clean_caption(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = " ".join(text.split()).strip()
    return cleaned or None


def _is_bloomberg_url(source_url: str) -> bool:
    host = (urlparse(source_url).hostname or "").lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host == "bloomberg.com" or host.endswith(".bloomberg.com")


def _bloomberg_inline_text(node: object) -> str:
    """Flatten Bloomberg story JSON inline nodes to plain text."""
    if not isinstance(node, dict):
        return ""
    if node.get("type") == "text" and isinstance(node.get("value"), str):
        return node["value"]
    parts: list[str] = []
    for child in node.get("content") or []:
        parts.append(_bloomberg_inline_text(child))
    return "".join(parts)


def _bloomberg_block_text(block: object) -> str | None:
    if not isinstance(block, dict):
        return None
    btype = block.get("type")
    if btype == "paragraph":
        text = " ".join(_bloomberg_inline_text(block).split()).strip()
        if not text or _BLOOMBERG_BOILERPLATE.match(text):
            return None
        return text
    if btype == "heading":
        text = " ".join(_bloomberg_inline_text(block).split()).strip()
        return text or None
    return None


def _bloomberg_story_from_next_data(raw_html: str) -> dict | None:
    match = _NEXT_DATA_RE.search(raw_html)
    if not match:
        return None
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    story = (
        (payload.get("props") or {}).get("pageProps") or {}
    ).get("story")
    return story if isinstance(story, dict) else None


def _extract_bloomberg_next_data(
    raw_html: str,
) -> tuple[str | None, str | None, str | None, str] | None:
    """
    Bloomberg meters the visible DOM but still embeds the full story body in
    __NEXT_DATA__ for many articles. Prefer that over trafilatura's teaser.
    """
    story = _bloomberg_story_from_next_data(raw_html)
    if not story:
        return None
    body = story.get("body")
    if not isinstance(body, dict):
        return None
    paras: list[str] = []
    for block in body.get("content") or []:
        text = _bloomberg_block_text(block)
        if text:
            paras.append(text)
    if len(paras) < 2:
        return None
    text = "\n\n".join(paras)
    title = story.get("headline") or story.get("seoHeadline")
    if isinstance(title, str):
        title = title.replace("\xa0", " ").strip() or None
    else:
        title = None
    author = story.get("byline")
    if not isinstance(author, str) or not author.strip():
        authors = story.get("authors")
        if isinstance(authors, list) and authors:
            first = authors[0]
            if isinstance(first, dict) and isinstance(first.get("name"), str):
                author = first["name"].strip() or None
            else:
                author = None
        else:
            author = None
    else:
        author = author.strip()
    date = story.get("publishedAt")
    if not isinstance(date, str) or not date.strip():
        date = None
    else:
        date = date.strip()
    return title, author, date, text


def _finalize_extracted_text(
    text: str,
    *,
    source_url: str,
    title: str | None,
) -> str:
    text = normalize_paragraph_spacing(text)
    text = strip_newsletter_signup_paragraphs(text)
    text = strip_eliminated_phrases(text, source_url)
    text = strip_link_only_paragraphs(text)
    text = strip_stray_emphasis_markers(text)
    text = deduplicate_article_text(text, title=title)
    text = apply_text_strip_rules(text, source_url)
    return text


def _looks_like_image_url(url: str) -> bool:
    u = url.lower()
    return any(ext in u for ext in (".jpg", ".jpeg", ".png", ".webp", ".avif", ".gif"))


def _extract_images(raw_html: str, source_url: str) -> list[ExtractedImage]:
    tree = html.fromstring(raw_html)
    out: list[ExtractedImage] = []
    seen: set[str] = set()

    def add(url: str | None, caption: str | None) -> None:
        if not url:
            return
        absolute_url = urljoin(source_url, url.strip())
        if not absolute_url.startswith(("http://", "https://")):
            return
        if absolute_url in seen:
            return
        seen.add(absolute_url)
        out.append(ExtractedImage(url=absolute_url, caption=_clean_caption(caption)))

    # 1) Figure/images in rendered HTML.
    for fig in tree.xpath("//figure"):
        img = fig.xpath(".//img[1]")
        if not img:
            continue
        node = img[0]
        src = node.get("src") or node.get("data-src") or node.get("data-lazy-src")
        if not src:
            srcset = node.get("srcset") or node.get("data-srcset")
            if srcset:
                src = srcset.split(",")[0].strip().split(" ")[0]
        caption_node = fig.xpath(".//figcaption")
        caption = caption_node[0].text_content() if caption_node else None
        add(src, caption or node.get("alt"))

    # 2) Any standalone image tags with alt text fallback.
    for node in tree.xpath("//img"):
        src = node.get("src") or node.get("data-src") or node.get("data-lazy-src")
        if not src:
            continue
        add(src, node.get("alt"))

    # 3) JSON-LD image objects (common in Reuters).
    for script in tree.xpath("//script[@type='application/ld+json']"):
        text = (script.text or "").strip()
        if not text:
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue

        stack = [payload]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                image_value = item.get("image")
                caption = item.get("caption")
                if isinstance(image_value, str) and _looks_like_image_url(image_value):
                    add(image_value, caption)
                elif isinstance(image_value, list):
                    for sub in image_value:
                        if isinstance(sub, str) and _looks_like_image_url(sub):
                            add(sub, caption)
                        elif isinstance(sub, dict):
                            add(sub.get("url"), sub.get("caption") or caption)
                elif isinstance(image_value, dict):
                    add(image_value.get("url"), image_value.get("caption") or caption)
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)

    return out


def extract_article(html_bytes: bytes, source_url: str) -> ExtractedArticle:
    raw = html_bytes.decode("utf-8", errors="replace")
    images = _extract_images(raw, source_url)
    # Watchlist sites may strip affiliate/disclaimer blocks before extraction.
    raw = prepare_html_for_extract(raw, source_url)

    if _is_bloomberg_url(source_url):
        bloomberg = _extract_bloomberg_next_data(raw)
        if bloomberg is not None:
            title, author, date, text = bloomberg
            return ExtractedArticle(
                title=title,
                author=author,
                date=date,
                text=_finalize_extracted_text(text, source_url=source_url, title=title),
                images=images,
            )

    meta = trafilatura.extract_metadata(raw, default_url=source_url)
    text = trafilatura.extract(
        raw,
        url=source_url,
        include_comments=False,
        include_tables=True,
        include_formatting=True,
    )

    title = meta.title if meta else None
    author = meta.author if meta else None
    date = meta.date if meta else None

    if text and text.strip():
        return ExtractedArticle(
            title=title,
            author=author,
            date=date,
            text=_finalize_extracted_text(text, source_url=source_url, title=title),
            images=images,
        )

    doc = Document(raw)
    summary_html = doc.summary()
    fallback_text = _readability_paragraph_text(summary_html)
    summary_title = doc.title()
    final_title = summary_title or title
    fallback_text = _finalize_extracted_text(
        fallback_text, source_url=source_url, title=final_title
    )

    return ExtractedArticle(
        title=final_title,
        author=author,
        date=date,
        text=fallback_text,
        images=images,
    )
