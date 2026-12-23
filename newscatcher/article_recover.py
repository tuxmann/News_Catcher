"""Recover fuller article text from archives or companion story pages."""

from __future__ import annotations

import logging
import re
from urllib.parse import quote, urlparse

from . import config
from .domains_store import load_domains
from .extract import ExtractedArticle, extract_article
from .fetch_archive import fetch_archive_html
from .fetch_curl_cffi import curl_cffi_fetch_html

logger = logging.getLogger(__name__)

_PAYWALL_MARKERS = (
    "already a subscriber",
    "create an account",
    "subscribe to continue",
    "become a subscriber",
    "this article is for subscribers",
)


_BINGBOT_UA = "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)"


def _is_thetimes_url(source_url: str) -> bool:
    host = (urlparse(source_url).hostname or "").lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host == "thetimes.com" or host.endswith(".thetimes.com")


def looks_like_times_teaser(
    html: str, article: ExtractedArticle, source_url: str
) -> bool:
    """The Times paywall leaves title/standfirst and an empty article body."""
    if not _is_thetimes_url(source_url):
        return False
    blob = html or ""
    wrapper_empty = (
        'class="article-content-wrapper' in blob
        and "article-content-wrapper" in blob
        and len((article.text or "").strip()) < 800
    )
    if wrapper_empty:
        return True
    if "zephr" in blob.lower() and len((article.text or "").strip()) < 800:
        return True
    return False


def html_looks_paywalled(html: str, article: ExtractedArticle, source_url: str) -> bool:
    text = (article.text or "").strip()
    blob = (html or "")[:20000].lower() + " " + text.lower()
    host = (urlparse(source_url).hostname or "").lower()
    if "washingtonpost.com" in host and '"restricted":true' in (html or "").replace(" ", "").lower():
        return True
    if "wsj.com" in host and '"isfreearticle":false' in (html or "").replace(" ", "").lower():
        return True
    if looks_like_times_teaser(html, article, source_url):
        return True
    if any(m in blob for m in _PAYWALL_MARKERS) and len(text) < 1800:
        return True
    return False


def looks_like_video_stub(source_url: str, article: ExtractedArticle) -> bool:
    path = (urlparse(source_url).path or "").lower()
    text = (article.text or "").strip()
    return "/videos/" in path and 0 < len(text) < 400


def _strip_archive_comments(text: str) -> str:
    cut_markers = (
        "by joining the conversation you are accepting",
        "conversations on news articles and news columns",
    )
    lowered = text.lower()
    cut_at = None
    for marker in cut_markers:
        idx = lowered.find(marker)
        if idx >= 0:
            cut_at = idx if cut_at is None else min(cut_at, idx)
    if cut_at is None:
        return text
    return text[:cut_at].rstrip()


def _prefer_longer(primary: ExtractedArticle, candidate: ExtractedArticle) -> ExtractedArticle:
    a = (primary.text or "").strip()
    b = _strip_archive_comments(candidate.text or "").strip().rstrip("#").strip()
    if len(b) >= max(len(a) + 250, int(len(a) * 1.25)):
        candidate.text = b
        if not candidate.title:
            candidate.title = primary.title
        return candidate
    return primary


def _story_links_from_search(html: str, host: str) -> list[str]:
    links = re.findall(rf"https://(?:www\.)?{re.escape(host)}/story/[^\"'\s<>]+", html)
    rels = re.findall(r'href="(/story/[^"]+)"', html)
    out: list[str] = []
    seen: set[str] = set()
    for link in links + [f"https://www.{host}{path}" for path in rels]:
        clean = link.split("#")[0].split("?")[0]
        if clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


async def _companion_story_article(
    source_url: str, article: ExtractedArticle
) -> ExtractedArticle | None:
    parsed = urlparse(source_url)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    slug = (parsed.path or "").rstrip("/").split("/")
    slug_bits = ""
    if len(slug) >= 2:
        # /videos/news/YYYY/MM/DD/<slug>/<id>/
        slug_bits = slug[-2] if slug[-1].isdigit() else slug[-1]
        slug_bits = slug_bits.replace("-", " ")
    date_bits = re.findall(r"/(\d{4})/(\d{2})/(\d{2})/", source_url)
    date_path = "/".join(date_bits[0]) if date_bits else ""
    query = " ".join(part for part in (date_path, slug_bits) if part).strip()
    if not query:
        query = (article.title or "").strip()
    if not query:
        return None
    search_urls = (
        f"https://www.bing.com/news/search?q={quote('site:' + host + '/story ' + query)}",
        f"https://www.{host}/search/?q={quote(query)}",
    )
    links: list[str] = []
    try:
        from curl_cffi import requests as curl_requests
        import asyncio

        def _get(u: str) -> str:
            resp = curl_requests.get(
                u, impersonate="chrome131", timeout=25, allow_redirects=True
            )
            return resp.text if resp.status_code == 200 else ""

        for search_url in search_urls:
            html = await asyncio.to_thread(_get, search_url)
            links.extend(_story_links_from_search(html or "", host))
            if links:
                break
    except Exception as e:
        logger.info("Companion story search failed: %s", e)
        links = []
    # Preserve order while dropping duplicates.
    deduped: list[str] = []
    seen: set[str] = set()
    for link in links:
        if link not in seen:
            seen.add(link)
            deduped.append(link)
    links = deduped
    if not links:
        return None
    title_tokens = {t for t in re.findall(r"[a-z0-9]+", query.lower()) if len(t) > 3}
    ranked: list[tuple[int, str]] = []
    for link in links:
        slug = link.lower()
        score = sum(1 for t in title_tokens if t in slug)
        if date_path and date_path in link:
            score += 5
        ranked.append((score, link))
    ranked.sort(reverse=True)
    best: ExtractedArticle | None = None
    best_score = -1
    for score, link in ranked[:5]:
        if score < 2:
            continue
        if date_path and date_path not in link:
            continue
        try:
            from curl_cffi import requests as curl_requests
            import asyncio

            def _get_story(u: str = link) -> bytes:
                resp = curl_requests.get(
                    u, impersonate="chrome131", timeout=25, allow_redirects=True
                )
                return resp.content if resp.status_code == 200 else b""

            raw = await asyncio.to_thread(_get_story)
            if not raw:
                continue
            story = extract_article(raw, link)
            story_title = (story.title or "").lower()
            if len((story.text or "").strip()) < 400:
                continue
            if any(bad in story_title for bad in ("podcast", "excerpt", "crossword")):
                continue
            if "/story/news/" not in link and "/story/" in link:
                # Prefer written news stories over shopping/opinion hits.
                score -= 1
            story_tokens = {
                t
                for t in re.findall(r"[a-z0-9]+", story_title)
                if len(t) > 3
            }
            title_score = len(title_tokens & story_tokens) + score
            longer = best is None or len(story.text or "") > len(best.text or "") + 250
            if title_score >= 4 and (best is None or title_score > best_score or longer):
                if best is None or title_score >= best_score - 2 or longer:
                    best = story
                    best_score = max(best_score, title_score)
        except Exception as e:
            logger.info("Companion story fetch failed for %s: %s", link, e)
    if best is not None:
        logger.info("Recovered companion story for video page")
    return best


async def _fetch_times_unlocked_html(source_url: str) -> bytes | None:
    """The Times serves the full article body to indexing crawlers."""
    domains = load_domains(config.DOMAINS_FILE)
    result = await curl_cffi_fetch_html(
        source_url,
        domains,
        allow_http=config.ALLOW_HTTP,
        impersonate=config.CURL_CFFI_IMPERSONATE,
        timeout_seconds=float(config.CURL_CFFI_TIMEOUT_SECONDS),
        user_agent=_BINGBOT_UA,
    )
    if result is None:
        return None
    raw, _final_url, _ct = result
    return raw


async def recover_extracted_article(
    html_bytes: bytes,
    source_url: str,
    article: ExtractedArticle | None = None,
) -> ExtractedArticle:
    """Return a fuller article when the live HTML is a teaser, paywall, or video stub."""
    if article is None:
        article = extract_article(html_bytes, source_url)
    html = html_bytes.decode("utf-8", errors="replace")

    if looks_like_video_stub(source_url, article):
        story = await _companion_story_article(source_url, article)
        if story is not None:
            return story

    if looks_like_times_teaser(html, article, source_url):
        unlocked = await _fetch_times_unlocked_html(source_url)
        if unlocked is not None:
            recovered = extract_article(unlocked, source_url)
            chosen = _prefer_longer(article, recovered)
            if chosen is recovered:
                logger.info(
                    "Times unlocked fetch recovered %s chars for %s",
                    len(chosen.text or ""),
                    source_url,
                )
                return chosen

    if html_looks_paywalled(html, article, source_url):
        snapshot = await fetch_archive_html(source_url)
        if snapshot is not None:
            raw, _archive_url = snapshot
            archived = extract_article(raw, source_url)
            archived.text = _strip_archive_comments(archived.text or "")
            chosen = _prefer_longer(article, archived)
            if chosen is archived:
                logger.info(
                    "Archive fallback recovered %s chars for %s",
                    len(chosen.text or ""),
                    source_url,
                )
            return chosen
    return article
