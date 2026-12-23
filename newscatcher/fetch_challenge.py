"""Detect anti-bot / DataDome / Cloudflare challenge pages in HTML."""

from __future__ import annotations

_CHALLENGE_MARKERS = (
    "just a moment",
    "checking your browser",
    "enable javascript and cookies",
    "javascript disabled",
    "javascript appears to have",
    "please enable javascript",
    "access denied",
    "access to this page has been denied",
    "403 - forbidden",
    "accès restreint",
    "acces restreint",
    "client challenge",
    "couldn't load",
    "challengehelp@humansecurity.com",
    "window._pxvid",
    'id="cmsg"',
    "captcha-delivery.com",
    "geo.captcha-delivery.com",
    "access issue help",
    "valid tollbit token",
    "tollbit.dev",
    "you are not authorized to access this content",
    "don't have permission to access",
    "do not have permission to access",
    "errors.edgesuite.net",
    "are you a robot",
    "not a robot",
    "verify that you're not a robot",
    "verify that you are not a robot",
    "please click the box below",
    "let us know you're not a robot",
    "gokuprops",
    "awswafcookiedomainlist",
    "toadmash",
    "verifying your device",
    "verifying device",
)

# js.datadome.co/tags.js is present on many real article pages (WSJ, Forbes).
# Only treat DataDome as a block when the document still looks like a shell.
_DATADOME_SHELL_MAX_BYTES = 20_000


def extract_title(html: str) -> str | None:
    lower = html.lower()
    if "<title" not in lower:
        return None
    start = lower.find("<title")
    end = lower.find("</title>", start)
    if end <= start:
        return None
    return html[start:end]


def looks_like_challenge_page(html: str, title: str | None = None) -> bool:
    """True when HTML looks like a bot block rather than an article."""
    if not html or len(html.strip()) < 50:
        return True
    title_blob = (title or extract_title(html) or "").lower()
    blob = title_blob + " " + html[:12000].lower()
    if any(m in blob for m in _CHALLENGE_MARKERS):
        return True
    if "datadome" in blob and len(html) < _DATADOME_SHELL_MAX_BYTES:
        return True
    # DataDome often returns a tiny page titled only "reuters.com".
    if title_blob.strip() in ("reuters.com", "www.reuters.com") and len(html) < 8000:
        return True
    return False
