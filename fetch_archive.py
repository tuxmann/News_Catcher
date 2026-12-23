"""Fetch public archive snapshots when the live page is a paywall teaser."""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import quote

logger = logging.getLogger(__name__)

_ARCHIVE_PREFIXES = (
    "https://archive.ph/newest/",
    "https://archive.today/newest/",
)


def _curl_get(url: str, timeout_seconds: float) -> tuple[bytes, str] | None:
    try:
        from curl_cffi import requests as curl_requests
    except ImportError:
        return None
    try:
        resp = curl_requests.get(
            url,
            impersonate="chrome131",
            timeout=timeout_seconds,
            allow_redirects=True,
        )
    except Exception as e:
        logger.info("Archive fetch failed for %s: %s", url, e)
        return None
    if resp.status_code != 200 or not resp.content:
        logger.info("Archive fetch HTTP %s for %s", resp.status_code, url)
        return None
    return resp.content, str(resp.url)


async def fetch_archive_html(
    article_url: str,
    *,
    timeout_seconds: float = 30.0,
) -> tuple[bytes, str] | None:
    """Return (html_bytes, archive_url) for the newest public snapshot, if any."""
    encoded = quote(article_url, safe=":/")
    for prefix in _ARCHIVE_PREFIXES:
        archive_url = prefix + encoded
        result = await asyncio.to_thread(_curl_get, archive_url, timeout_seconds)
        if result is None:
            continue
        raw, final_url = result
        if len(raw) < 2000:
            continue
        logger.info("Archive snapshot ok: %s -> %s", article_url, final_url)
        return raw, final_url
    return None
