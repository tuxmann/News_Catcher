"""Article text extraction: trafilatura first, readability-lxml fallback."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

from .article_filters import strip_eliminated_phrases
from .article_format import (
    deduplicate_article_text,
    strip_link_only_paragraphs,
    strip_stray_emphasis_markers,
)
from .article_strip import apply_text_strip_rules, prepare_html_for_extract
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


def _html_to_plain(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", " ", fragment or "")
    return " ".join(text.split()).strip()


def _extract_fusion_global_content(
    raw_html: str,
) -> tuple[str | None, str | None, str | None, str] | None:
    """Arc/Fusion CMS (Tampa Bay Times, Washington Post, …) embeds the body in JS."""
    marker = "Fusion.globalContent"
    idx = raw_html.find(marker)
    if idx < 0:
        return None
    brace = raw_html.find("{", idx)
    if brace < 0:
        return None
    try:
        payload, _ = json.JSONDecoder().raw_decode(raw_html[brace:])
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    elements = payload.get("content_elements")
    if not isinstance(elements, list) or not elements:
        return None
    paras: list[str] = []
    for el in elements:
        if not isinstance(el, dict):
            continue
        etype = el.get("type")
        if etype == "text":
            text = _html_to_plain(str(el.get("content") or ""))
            if text:
                paras.append(text)
        elif etype == "header":
            text = _html_to_plain(str(el.get("content") or ""))
            if text:
                paras.append(text)
        elif etype == "list":
            items = el.get("items") or []
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        text = _html_to_plain(str(item.get("content") or ""))
                    else:
                        text = _html_to_plain(str(item))
                    if text:
                        paras.append(text)
    if len(paras) < 2:
        return None
    headlines = payload.get("headlines") or {}
    title = None
    if isinstance(headlines, dict):
        title = headlines.get("basic") or headlines.get("meta_title")
    if isinstance(title, str):
        title = title.strip() or None
    else:
        title = None
    author = None
    credits = payload.get("credits") or {}
    if isinstance(credits, dict):
        by = credits.get("by") or []
        names = []
        if isinstance(by, list):
            for person in by:
                if isinstance(person, dict) and person.get("name"):
                    names.append(str(person["name"]).strip())
        if names:
            author = "; ".join(names)
    date = payload.get("first_publish_date") or payload.get("publish_date")
    if not isinstance(date, str):
        date = None
    return title, author, date, "\n\n".join(paras)


def _wsj_inline_text(content: object) -> str:
    if isinstance(content, str):
        return " ".join(content.split()).strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return " ".join("".join(parts).split()).strip()
    return ""


def _extract_wsj_next_data(
    raw_html: str,
) -> tuple[str | None, str | None, str | None, str] | None:
    """WSJ embeds article paragraphs in __NEXT_DATA__ articleData.flattenedBody."""
    match = _NEXT_DATA_RE.search(raw_html)
    if not match:
        return None
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    article = ((payload.get("props") or {}).get("pageProps") or {}).get("articleData")
    if not isinstance(article, dict):
        return None
    body = article.get("flattenedBody")
    if not isinstance(body, list) or not body:
        return None
    paras: list[str] = []
    for el in body:
        if not isinstance(el, dict):
            continue
        typ = str(el.get("__typename") or el.get("type") or "")
        if "Paragraph" not in typ and typ not in ("paragraph", "text"):
            continue
        text = _wsj_inline_text(el.get("content") or el.get("text"))
        if text:
            paras.append(text)
    if not paras:
        return None
    headline = article.get("headline") or article.get("originalHeadline")
    if isinstance(headline, dict):
        headline = headline.get("text") or headline.get("flattened")
    title = headline.strip() if isinstance(headline, str) and headline.strip() else None
    authors = article.get("authors") or []
    names: list[str] = []
    if isinstance(authors, list):
        for person in authors:
            if isinstance(person, dict):
                byline = (
                    (person.get("content") or {}).get("byline")
                    if isinstance(person.get("content"), dict)
                    else None
                )
                name = byline or person.get("name") or person.get("text")
                if isinstance(name, str) and name.strip():
                    names.append(name.strip())
    author = "; ".join(names) if names else None
    date = article.get("publishedDateTimeUtc") or article.get("liveDateTimeUtc")
    if not isinstance(date, str):
        date = None
    return title, author, date, "\n\n".join(paras)


def _extract_wapo_next_data(
    raw_html: str,
) -> tuple[str | None, str | None, str | None, str] | None:
    match = _NEXT_DATA_RE.search(raw_html)
    if not match:
        return None
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    gc = ((payload.get("props") or {}).get("pageProps") or {}).get("globalContent")
    if not isinstance(gc, dict):
        return None
    # Reuse Fusion walker by synthesizing the same shape.
    fake = "Fusion.globalContent = " + json.dumps(gc)
    return _extract_fusion_global_content(fake)


def _json_ld_video_summary(raw_html: str) -> tuple[str | None, str] | None:
    """USA Today / video pages often only expose a VideoObject description."""
    try:
        tree = html.fromstring(raw_html)
    except Exception:
        return None
    for script in tree.xpath("//script[@type='application/ld+json']"):
        text = (script.text or "").strip()
        if not text:
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        stack = payload if isinstance(payload, list) else [payload]
        for item in stack:
            if not isinstance(item, dict):
                continue
            types = item.get("@type")
            type_list = types if isinstance(types, list) else [types]
            if "VideoObject" not in type_list:
                continue
            title = item.get("name") or item.get("headline")
            desc = item.get("description") or ""
            if isinstance(title, str):
                title = title.strip() or None
            else:
                title = None
            desc = " ".join(str(desc).split()).strip()
            if desc:
                return title, desc
    return None


def _looks_like_video_listing(text: str) -> bool:
    blob = (text or "").casefold()
    return blob.startswith("more videos") or blob.count("see ") >= 4


def _article_paragraph_fallback(raw_html: str) -> str:
    """Collect paragraph text from article/main when trafilatura truncates."""
    try:
        tree = html.fromstring(raw_html)
    except Exception:
        return ""
    chunks: list[str] = []
    for sel in (
        "//article//p",
        "//*[@itemprop='articleBody']//p",
        "//main//p",
    ):
        paras = []
        for node in tree.xpath(sel):
            t = " ".join(" ".join(node.itertext()).split()).strip()
            if len(t) >= 40:
                paras.append(t)
        if len(paras) >= 3:
            chunks = paras
            break
    return "\n\n".join(chunks)


def _best_extracted_text(primary: str, fallback: str) -> str:
    a = (primary or "").strip()
    b = (fallback or "").strip()
    if not b:
        return a
    if not a:
        return b
    # Prefer fallback when it recovers substantially more body copy.
    if len(b) >= max(len(a) + 250, int(len(a) * 1.25)):
        return b
    # Trafilatura sometimes flattens a whole page into one line; keep paragraph breaks.
    if "\n\n" not in a and b.count("\n\n") >= 2 and len(b) >= 400:
        return b
    return a


def _plain_node_text(node: object) -> str:
    if node is None:
        return ""
    getter = getattr(node, "text_content", None)
    text = getter() if callable(getter) else ""
    return " ".join(str(text).split()).strip()


_MNTL_PROMO_MARKERS = (
    "vips get more",
    "subscribe now",
    "never miss a story",
    "sign up for",
    "related stories",
    "add to favorites",
)


def _mntl_is_promo_text(text: str) -> bool:
    blob = (text or "").casefold()
    return any(marker in blob for marker in _MNTL_PROMO_MARKERS)


def _extract_mntl_structured_content(
    raw_html: str,
) -> tuple[str | None, str | None, str | None, str] | None:
    """
    Dotdash Meredith pages (People, etc.) keep the story in mntl structured
    content. Trafilatura can flatten the no-js variant into one chrome-filled line.
    """
    if "mntl-sc-page" not in raw_html and "mntl-sc-block-html" not in raw_html:
        return None
    try:
        tree = html.fromstring(raw_html)
    except Exception:
        return None

    pages = tree.xpath("//*[contains(@class,'mntl-sc-page')]")
    if not pages:
        pages = tree.xpath(
            "//*[contains(@class,'article-content') and .//*[contains(@class,'mntl-sc-block-html')]]"
        )
    if not pages:
        return None

    page = max(pages, key=lambda node: len(_plain_node_text(node)))
    blocks: list[str] = []

    dek_nodes = tree.xpath("//p[contains(@class,'article-subheading')]")
    if dek_nodes:
        dek = _plain_node_text(dek_nodes[0])
        if dek:
            blocks.append(dek)

    for child in page.xpath("./*"):
        classes = child.get("class") or ""
        if "mntl-sc-block" not in classes and child.tag not in {"p", "div", "section"}:
            continue
        if any(
            bit in classes
            for bit in (
                "adslot",
                "peoplevip",
                "mid-circ",
                "midcirc",
                "newsletter",
            )
        ):
            continue

        heading_nodes = child.xpath(
            ".//*[contains(@class,'universal-callout__heading') or self::h2 or self::h3]"
        )
        heading = _plain_node_text(heading_nodes[0]) if heading_nodes else ""
        child_text = _plain_node_text(child)
        if heading and _mntl_is_promo_text(heading):
            continue
        if _mntl_is_promo_text(child_text) and "mntl-sc-block-html" not in classes:
            continue

        if "mntl-sc-block-html" in classes or (
            child.tag == "p" and "mntl-sc-block" in classes
        ):
            if child_text:
                blocks.append(child_text)
            continue

        items = [
            _plain_node_text(li)
            for li in child.xpath(".//li")
            if _plain_node_text(li)
        ]
        if heading and items:
            callout = [heading]
            callout.extend(f"• {item}" for item in items)
            blocks.append("\n".join(callout))
            continue

        if "mntl-sc-block-html" not in classes:
            body_paras = []
            for para in child.xpath(".//p"):
                text = _plain_node_text(para)
                if text and not _mntl_is_promo_text(text):
                    body_paras.append(text)
            if heading and body_paras:
                blocks.append(heading)
                blocks.extend(body_paras)
            elif body_paras and "theme-needtoknow" in classes:
                blocks.extend(body_paras)

    body_blocks = [b for b in blocks if b.strip()]
    # Dek alone is not enough; require real structured body copy.
    story_blocks = body_blocks[1:] if dek_nodes and body_blocks else body_blocks
    if len(story_blocks) < 2:
        return None
    text = "\n\n".join(body_blocks)

    title = None
    heading_nodes = tree.xpath("//h1[contains(@class,'article-heading')]")
    if heading_nodes:
        title = _plain_node_text(heading_nodes[0]) or None

    names: list[str] = []
    for node in tree.xpath(
        "//div[contains(@class,'mntl-bylines')]//a[contains(@class,'mntl-attribution__item-name')]"
    ):
        name = _plain_node_text(node)
        if name and name not in names:
            names.append(name)
    author = "; ".join(names) if names else None

    date = None
    date_nodes = tree.xpath("//*[contains(@class,'mntl-attribution__item-date')]")
    if date_nodes:
        date = _plain_node_text(date_nodes[0]) or None

    return title, author, date, text


def _is_thetimes_url(source_url: str) -> bool:
    host = (urlparse(source_url).hostname or "").lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host == "thetimes.com" or host.endswith(".thetimes.com")


def _extract_times_article(
    raw_html: str,
) -> tuple[str | None, str | None, str | None, str] | None:
    """The Times serves a title/standfirst teaser unless the article body is unlocked."""
    try:
        tree = html.fromstring(raw_html)
    except Exception:
        return None
    wraps = tree.xpath("//*[contains(@class,'article-content-wrapper')]")
    if not wraps:
        return None
    paras: list[str] = []
    standfirst_nodes = tree.xpath(
        "//*[contains(@class,'article--title-container--standfirst')]"
    )
    if standfirst_nodes:
        standfirst = " ".join(standfirst_nodes[0].text_content().split()).strip()
        if standfirst:
            paras.append(standfirst)
    for node in wraps[0].xpath(".//p"):
        text = " ".join(node.text_content().split()).strip()
        if text:
            paras.append(text)
    body = "\n\n".join(paras[1:] if standfirst_nodes else paras).strip()
    if len(body) < 400:
        return None
    title = None
    heading = tree.xpath("//h1")
    if heading:
        title = " ".join(heading[0].text_content().split()).strip() or None
    author = None
    bylines = tree.xpath(
        "//*[contains(@class,'article-byline') or contains(@class,'byline')]"
    )
    if bylines:
        author = " ".join(bylines[0].text_content().split()).strip() or None
    return title, author, None, "\n\n".join(paras)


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
    lowered = text.lower()
    for marker in (
        "by joining the conversation you are accepting",
        "conversations on news articles and news columns",
    ):
        idx = lowered.find(marker)
        if idx >= 0:
            text = text[:idx].rstrip()
            lowered = text.lower()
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

    wsj = _extract_wsj_next_data(raw)
    if wsj is not None:
        title, author, date, text = wsj
        para_fallback = _article_paragraph_fallback(raw)
        chosen = _best_extracted_text(text, para_fallback)
        if chosen.strip():
            return ExtractedArticle(
                title=title,
                author=author,
                date=date,
                text=_finalize_extracted_text(chosen, source_url=source_url, title=title),
                images=images,
            )

    if _is_thetimes_url(source_url):
        times = _extract_times_article(raw)
        if times is not None:
            title, author, date, text = times
            meta = trafilatura.extract_metadata(raw, default_url=source_url)
            if meta:
                title = title or meta.title
                author = author or meta.author
                date = date or meta.date
            return ExtractedArticle(
                title=title,
                author=author,
                date=date,
                text=_finalize_extracted_text(text, source_url=source_url, title=title),
                images=images,
            )

    mntl = _extract_mntl_structured_content(raw)
    if mntl is not None:
        title, author, date, text = mntl
        meta = trafilatura.extract_metadata(raw, default_url=source_url)
        if meta:
            title = title or meta.title
            author = author or meta.author
            date = date or meta.date
        return ExtractedArticle(
            title=title,
            author=author,
            date=date,
            text=_finalize_extracted_text(text, source_url=source_url, title=title),
            images=images,
        )

    fusion = _extract_fusion_global_content(raw) or _extract_wapo_next_data(raw)
    if fusion is not None:
        title, author, date, text = fusion
        finalized = _finalize_extracted_text(text, source_url=source_url, title=title)
        # Restricted WaPo pages may only embed a teaser; still better than nav chrome.
        if finalized.strip():
            para_fallback = _article_paragraph_fallback(raw)
            chosen = _best_extracted_text(finalized, para_fallback)
            return ExtractedArticle(
                title=title,
                author=author,
                date=date,
                text=_finalize_extracted_text(chosen, source_url=source_url, title=title),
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

    para_fallback = _article_paragraph_fallback(raw)
    video = _json_ld_video_summary(raw)
    if text and text.strip():
        chosen = _best_extracted_text(text, para_fallback)
        if video and _looks_like_video_listing(chosen):
            vtitle, vdesc = video
            chosen = vdesc
            title = vtitle or title
        return ExtractedArticle(
            title=title,
            author=author,
            date=date,
            text=_finalize_extracted_text(chosen, source_url=source_url, title=title),
            images=images,
        )
    if video:
        vtitle, vdesc = video
        return ExtractedArticle(
            title=vtitle or title,
            author=author,
            date=date,
            text=_finalize_extracted_text(vdesc, source_url=source_url, title=vtitle or title),
            images=images,
        )
    if para_fallback.strip():
        return ExtractedArticle(
            title=title,
            author=author,
            date=date,
            text=_finalize_extracted_text(
                para_fallback, source_url=source_url, title=title
            ),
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
