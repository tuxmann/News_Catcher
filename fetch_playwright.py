"""Chromium fetch for sites that block plain HTTP (Cloudflare, Akamai, DataDome)."""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlparse

from domains_store import host_allowed
from fetch_challenge import looks_like_challenge_page

logger = logging.getLogger(__name__)

_playwright = None
_browser = None
_cdp_mode = False
_lock = asyncio.Lock()

_PAGE_READY_JS = """
() => {
  const t = (document.title || "").toLowerCase();
  const body = (document.body && document.body.innerText) || "";
  const b = body.toLowerCase();
  const html = (document.documentElement && document.documentElement.innerHTML) || "";
  const h = html.toLowerCase();
  // Hard blocks that will not clear — stop waiting so the caller can reject.
  if (t.includes("access denied") || b.includes("access denied")) return true;
  if (b.includes("access issue help")) return true;
  if (b.includes("valid tollbit token") || h.includes("tollbit")) return true;
  if (b.includes("you are not authorized to access this content")) return true;
  if (b.includes("don't have permission to access") || b.includes("do not have permission to access")) return true;
  if (h.includes("errors.edgesuite.net")) return true;
  if (!document.title) return false;
  if (t.includes("just a moment")) return false;
  if (t.includes("403") || t.includes("forbidden")) return false;
  if (t.includes("javascript disabled")) return false;
  if (t.includes("javascript appears to have")) return false;
  if (b.includes("please enable javascript")) return false;
  if (document.getElementById("cmsg")) return false;
  if ((t === "reuters.com" || t === "www.reuters.com") && body.length < 500) return false;
  return true;
}
"""

# Prefer article body nodes; fall back to full page text length.
_ARTICLE_BODY_SCORE_JS = """
() => {
  const sels = [
    '[data-test="article-body-text"]',
    '[itemprop="articleBody"]',
    '.article-body-text',
    '.article-body',
    'article',
  ];
  let best = 0;
  for (const sel of sels) {
    for (const n of document.querySelectorAll(sel)) {
      const len = ((n.innerText || "").trim()).length;
      if (len > best) best = len;
    }
  }
  if (best > 0) return best;
  return ((document.body && document.body.innerText) || "").trim().length;
}
"""


def _should_keep_peak(best_score: int, current_score: int, *, min_useful: int = 800) -> bool:
    """True when content has collapsed after a useful peak (e.g. soft paywall)."""
    if best_score < min_useful:
        return False
    return current_score < best_score * 0.55


async def _capture_best_html(page, timeout_ms: int) -> str:
    """
    Poll briefly and keep the richest article-body HTML.

    Soft paywalls (Telegraph) often render the full article for 1–3s, then strip it.
    Capturing the peak snapshot mirrors a quick Ctrl+A copy before the overlay.
    """
    import time

    deadline = time.monotonic() + max(1.0, timeout_ms / 1000.0)
    best_html = await page.content()
    best_score = int(await page.evaluate(_ARTICLE_BODY_SCORE_JS))
    stable_at_peak = 0
    min_useful = 800

    while time.monotonic() < deadline:
        await asyncio.sleep(0.2)
        score = int(await page.evaluate(_ARTICLE_BODY_SCORE_JS))
        if score > best_score:
            best_score = score
            best_html = await page.content()
            stable_at_peak = 0
            continue
        if _should_keep_peak(best_score, score, min_useful=min_useful):
            logger.info(
                "Article body shrank after peak (%s -> %s); keeping peak HTML",
                best_score,
                score,
            )
            break
        if best_score >= min_useful and score >= int(best_score * 0.9):
            stable_at_peak += 1
            # ~0.6s stable near peak is enough before paywalls often fire.
            if stable_at_peak >= 3:
                break

    logger.debug("Peak article body score=%s html_len=%s", best_score, len(best_html))
    return best_html


async def _async_playwright_module():
    """Prefer patchright (stealth-patched Playwright); fall back to stock playwright."""
    try:
        from patchright.async_api import async_playwright

        return async_playwright
    except ImportError:
        from playwright.async_api import async_playwright

        return async_playwright


async def close_playwright() -> None:
    global _playwright, _browser, _cdp_mode
    async with _lock:
        if _browser is not None:
            try:
                # CDP: disconnect only (does not quit the user's Chrome).
                await _browser.close()
            except Exception as e:
                logger.debug("browser close: %s", e)
            _browser = None
        if _playwright is not None:
            try:
                await _playwright.stop()
            except Exception as e:
                logger.debug("playwright stop: %s", e)
            _playwright = None
        _cdp_mode = False


async def _launch_chromium(pw, *, channel: str, headless: bool):
    # Off-screen when headed so unattended desktops are not disrupted.
    args = [
        "--disable-blink-features=AutomationControlled",
        "--window-position=-2400,-2400",
        "--window-size=1280,720",
    ]
    launch_kwargs: dict = {
        "headless": headless,
        "args": args,
    }
    if channel:
        launch_kwargs["channel"] = channel
    try:
        browser = await pw.chromium.launch(**launch_kwargs)
    except Exception as e:
        if channel:
            logger.warning(
                "Chromium channel %r unavailable (%s); using bundled browser",
                channel,
                e,
            )
            browser = await pw.chromium.launch(headless=headless, args=args)
        else:
            raise
    logger.info(
        "Launched Chromium for anti-bot fetch (headless=%s, channel=%r)",
        headless,
        channel or "bundled",
    )
    return browser


async def _get_browser():
    global _playwright, _browser, _cdp_mode
    async with _lock:
        if _browser is None:
            async_playwright = await _async_playwright_module()
            try:
                _playwright = await async_playwright().start()
            except Exception as e:
                raise RuntimeError(
                    "Browser automation is not installed. Run: pip install patchright && "
                    "patchright install chromium"
                ) from e
            import config

            cdp_url = config.PLAYWRIGHT_CDP_URL
            if cdp_url:
                try:
                    _browser = await _playwright.chromium.connect_over_cdp(cdp_url)
                    _cdp_mode = True
                    logger.info("Connected to Chrome via CDP: %s", cdp_url)
                    return _browser
                except Exception as e:
                    logger.warning(
                        "PLAYWRIGHT_CDP_URL=%r unavailable (%s); launching Chromium",
                        cdp_url,
                        e,
                    )

            _cdp_mode = False
            _browser = await _launch_chromium(
                _playwright,
                channel=config.PLAYWRIGHT_CHANNEL,
                headless=config.PLAYWRIGHT_HEADLESS,
            )
        return _browser


def _final_url_allowed(final_url: str, allowed_domains: set[str], allow_http: bool) -> bool:
    p = urlparse(final_url)
    if p.scheme == "https":
        pass
    elif p.scheme == "http" and allow_http:
        pass
    else:
        return False
    h = p.hostname
    return bool(h and host_allowed(h, allowed_domains))


async def playwright_fetch_html(
    url: str,
    allowed_domains: set[str],
    *,
    allow_http: bool,
    user_agent: str,
    timeout_ms: int,
) -> tuple[bytes, str, str | None]:
    """
    Load URL in Chromium; wait for anti-bot interstitial to clear.
    Returns (html_bytes, final_url, content_type). Caller enforces byte limits.

    user_agent is accepted for API compatibility but intentionally not applied:
    overriding the browser UA often mismatches TLS/CDP fingerprints and triggers
    blocks (e.g. marktechpost.com with a desktop Chrome 131 string).

    By default launches headed system Chrome when a display is available (works for
    Telegraph/Akamai and many DataDome pages without manual CAPTCHA). Optional
    PLAYWRIGHT_CDP_URL is tried first when set.
    """
    del user_agent
    browser = await _get_browser()
    own_context = False
    page = None
    context = None
    try:
        if _cdp_mode and browser.contexts:
            # Reuse the default profile context so DataDome/Cloudflare cookies apply.
            context = browser.contexts[0]
            page = await context.new_page()
        else:
            context = await browser.new_context(
                viewport={"width": 1280, "height": 720},
                locale="en-US",
                timezone_id="America/Los_Angeles",
            )
            own_context = True
            page = await context.new_page()

        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        poll_ms = min(timeout_ms, 90_000)
        await page.wait_for_function(
            _PAGE_READY_JS,
            timeout=poll_ms,
        )
        final_url = page.url
        if not _final_url_allowed(final_url, allowed_domains, allow_http):
            raise RuntimeError("Page navigated to a host that is not on the approved list.")
        probe = await page.content()
        if looks_like_challenge_page(probe, await page.title()):
            raise RuntimeError(
                "Browser still on an anti-bot / paywall block page "
                "(e.g. DataDome, Akamai/TollBit)."
            )
        # Soft paywalls: keep the richest body snapshot before content is stripped.
        peak_budget_ms = min(max(timeout_ms, 10_000), 25_000)
        html = await _capture_best_html(page, timeout_ms=peak_budget_ms)
        if looks_like_challenge_page(html, await page.title()):
            raise RuntimeError(
                "Browser still on an anti-bot / paywall block page "
                "(e.g. DataDome, Akamai/TollBit)."
            )
        raw = html.encode("utf-8")
        return raw, final_url, "text/html; charset=utf-8"
    finally:
        if page is not None:
            try:
                await page.close()
            except Exception as e:
                logger.debug("page close: %s", e)
        if own_context and context is not None:
            try:
                await context.close()
            except Exception as e:
                logger.debug("context close: %s", e)
