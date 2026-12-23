"""Load settings from environment."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from dotenv import load_dotenv


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return float(raw)


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


def _bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    return default


PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

# Supporting JSON/text files now live in config/; keep old root paths working.
_MOVED_CONFIG_NAMES = frozenset(
    {
        "domains.json",
        "domains_bad.json",
        "tts_replacements.json",
        "clickbaitdeflate_prompt.txt",
        "briefing.yaml.example",
    }
)


def resolve_project_path(raw: str | Path) -> Path:
    """Resolve a relative project path, including legacy root config filenames."""
    path = Path(raw)
    if path.is_absolute():
        return path
    direct = PROJECT_ROOT / path
    if direct.exists():
        return direct
    if path.parent in (Path("."), Path("config")) and path.name in _MOVED_CONFIG_NAMES:
        moved = PROJECT_ROOT / "config" / path.name
        if moved.exists() or path.parent == Path("."):
            return moved
    return direct


TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
# Bot API HTTP timeouts (seconds). write_timeout must cover large MP3 uploads.
TELEGRAM_CONNECT_TIMEOUT = _int("TELEGRAM_CONNECT_TIMEOUT", 10)
TELEGRAM_READ_TIMEOUT = _int("TELEGRAM_READ_TIMEOUT", 60)
TELEGRAM_WRITE_TIMEOUT = _int("TELEGRAM_WRITE_TIMEOUT", 300)
TELEGRAM_POOL_TIMEOUT = _int("TELEGRAM_POOL_TIMEOUT", 10)
ALLOWED_TELEGRAM_USER_IDS: frozenset[int] = frozenset(
    int(x.strip())
    for x in os.environ.get("ALLOWED_TELEGRAM_USER_IDS", "").split(",")
    if x.strip().isdigit()
)
ADMIN_PIN = os.environ.get("ADMIN_PIN", "").strip()
DOMAINS_FILE = resolve_project_path(os.environ.get("DOMAINS_FILE", "config/domains.json"))
DOMAINS_BAD_FILE = resolve_project_path(
    os.environ.get("DOMAINS_BAD_FILE", "config/domains_bad.json")
)
# 1 = ask before adding unknown hosts to domains.json; 0 = auto-add them.
ASK_ADD_DOMAIN = _bool("ASK_ADD_DOMAIN", True)
ELIMINATE_PHRASES_FILE = Path(
    os.environ.get("ELIMINATE_PHRASES_FILE", "data/eliminate_phrases.json")
)
if not ELIMINATE_PHRASES_FILE.is_absolute():
    ELIMINATE_PHRASES_FILE = PROJECT_ROOT / ELIMINATE_PHRASES_FILE
ARTICLE_STRIP_RULES_FILE = Path(
    os.environ.get("ARTICLE_STRIP_RULES_FILE", "data/article_strip_rules.json")
)
if not ARTICLE_STRIP_RULES_FILE.is_absolute():
    ARTICLE_STRIP_RULES_FILE = PROJECT_ROOT / ARTICLE_STRIP_RULES_FILE

# Sites flagged via "Something wrong?" → "Add to Find Workarounds List".
WORKAROUNDS_FILE = Path(os.environ.get("WORKAROUNDS_FILE", "data/find_workarounds.json"))
if not WORKAROUNDS_FILE.is_absolute():
    WORKAROUNDS_FILE = PROJECT_ROOT / WORKAROUNDS_FILE
# Articles + audio saved via "Add article to Fix a Word list".
FIXAWORD_DIR = Path(os.environ.get("FIXAWORD_DIR", "FixAWord"))
if not FIXAWORD_DIR.is_absolute():
    FIXAWORD_DIR = PROJECT_ROOT / FIXAWORD_DIR

FETCH_SOFT_MAX_BYTES = _int("FETCH_SOFT_MAX_BYTES", 5 * 1024 * 1024)
FETCH_HARD_MAX_BYTES = _int("FETCH_HARD_MAX_BYTES", 20 * 1024 * 1024)
FETCH_TIMEOUT_SECONDS = _int("FETCH_TIMEOUT_SECONDS", 20)
# If a fetch is still running after this many seconds, tell the user it will take a bit.
FETCH_SLOW_NOTICE_SECONDS = _float("FETCH_SLOW_NOTICE_SECONDS", 2.0)
# If this site's recorded average is at least this long, notify immediately.
FETCH_KNOWN_SLOW_SECONDS = _float("FETCH_KNOWN_SLOW_SECONDS", 5.0)
FETCH_TIMING_FILE = Path(os.environ.get("FETCH_TIMING_FILE", "data/fetch_timings.json"))
if not FETCH_TIMING_FILE.is_absolute():
    FETCH_TIMING_FILE = PROJECT_ROOT / FETCH_TIMING_FILE
MAX_REDIRECTS = _int("MAX_REDIRECTS", 5)
ALLOW_HTTP = _bool("ALLOW_HTTP", False)
# Default matches a normal desktop Chrome build. Short/custom UAs often get HTTP 401 from
# anti-bot layers (e.g. Reuters/DataDome). Do not append a bot product name to the UA string.
USER_AGENT = os.environ.get(
    "USER_AGENT",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36",
).strip()

# Max length per Telegram body message (including "N of M" header); hard cap 4096.
TELEGRAM_CHUNK_CHARS = 4000

# Capture and send extracted article images/captions in Telegram responses.
CAPTURE_ARTICLE_IMAGES = _bool("CAPTURE_ARTICLE_IMAGES", False)

# Pending oversize confirmation TTL (seconds)
PENDING_OVERSIZE_TTL = 300

# If plain HTTP gets 403, retry with headless Chromium for these registrable domains
# (Cloudflare "challenge" pages). Unset = economist.com,marktechpost.com; empty = off.
_pw_raw = os.environ.get("PLAYWRIGHT_FALLBACK_DOMAINS")
if _pw_raw is None:
    _pw_domains = ["economist.com", "marktechpost.com"]
else:
    # Strip optional surrounding quotes (dotenv may leave them when value contains commas).
    _pw_raw = _pw_raw.strip().strip('"').strip("'")
    _pw_domains = [x.strip().lower() for x in _pw_raw.split(",") if x.strip()]
PLAYWRIGHT_FALLBACK_DOMAINS: frozenset[str] = frozenset(_pw_domains)
PLAYWRIGHT_TIMEOUT_MS = _int("PLAYWRIGHT_TIMEOUT_MS", 60_000)
# Optional system Chrome channel for patchright/playwright (e.g. "chrome"). Empty = bundled Chromium.
# When unset, use system Google Chrome if installed (better Cloudflare pass rate).
_pw_channel_raw = os.environ.get("PLAYWRIGHT_CHANNEL")
if _pw_channel_raw is None:
    PLAYWRIGHT_CHANNEL = "chrome" if shutil.which("google-chrome") else ""
else:
    PLAYWRIGHT_CHANNEL = _pw_channel_raw.strip()
# Headed Chrome (not headless) passes Akamai/DataDome far more often. Default: headed when
# DISPLAY/WAYLAND_DISPLAY is set (typical always-on desktop), else headless.
_pw_headless_raw = os.environ.get("PLAYWRIGHT_HEADLESS")
if _pw_headless_raw is None:
    PLAYWRIGHT_HEADLESS = not bool(
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    )
else:
    PLAYWRIGHT_HEADLESS = _bool("PLAYWRIGHT_HEADLESS", False)
# Optional: attach to an already-running Chrome (remote debugging) before launching.
# Prefer headed auto-launch for unattended use; CDP is only needed for rare sticky captchas.
PLAYWRIGHT_CDP_URL = os.environ.get("PLAYWRIGHT_CDP_URL", "").strip()
# Persistent Chrome profile for anti-bot fetches. DataDome (NYT) often never clears in
# ephemeral Playwright contexts; a real profile directory usually does within seconds.
_pw_profile_raw = os.environ.get("PLAYWRIGHT_USER_DATA_DIR", "data/playwright_profile").strip()
PLAYWRIGHT_USER_DATA_DIR = Path(_pw_profile_raw or "data/playwright_profile")
# Copy allowlisted cookies from desktop Chrome so subscriber sessions (WaPo, etc.) apply.
PLAYWRIGHT_IMPORT_CHROME_COOKIES = _bool("PLAYWRIGHT_IMPORT_CHROME_COOKIES", True)

# On HTTP 403, try WordPress REST API before headless browser (no Cloudflare on many hosts).
_wp_api_raw = os.environ.get("WORDPRESS_API_DOMAINS")
if _wp_api_raw is None:
    _wp_api_domains = ["marktechpost.com"]
else:
    _wp_api_raw = _wp_api_raw.strip().strip('"').strip("'")
    _wp_api_domains = [x.strip().lower() for x in _wp_api_raw.split(",") if x.strip()]
WORDPRESS_API_DOMAINS: frozenset[str] = frozenset(_wp_api_domains)
# On anti-bot errors, probe wp-json for any allowlisted domain (many news sites use WordPress).
WORDPRESS_API_TRY_ALL = _bool("WORDPRESS_API_TRY_ALL", True)

# Anti-bot bypass when plain HTTP returns these status codes (402 = Le Monde, 403 = Cloudflare, etc.).
_ab_status_raw = os.environ.get("ANTIBOT_FALLBACK_STATUSES", "401,402,403")
ANTIBOT_FALLBACK_STATUSES: frozenset[int] = frozenset(
    int(x.strip()) for x in _ab_status_raw.split(",") if x.strip().isdigit()
)

# HTTP anti-bot bypass: try fallbacks for any allowlisted domain (not only named lists below).
AUTO_403_FALLBACKS = _bool("AUTO_403_FALLBACKS", True)
CURL_CFFI_ON_403 = _bool("CURL_CFFI_ON_403", True)
BROWSER_ON_403 = _bool("BROWSER_ON_403", True)
CURL_CFFI_IMPERSONATE = os.environ.get("CURL_CFFI_IMPERSONATE", "chrome131").strip()
CURL_CFFI_TIMEOUT_SECONDS = _int("CURL_CFFI_TIMEOUT_SECONDS", 30)
USE_RECORDED_403_FALLBACKS = _bool("USE_RECORDED_403_FALLBACKS", True)
FALLBACK_DOMAINS_FILE = Path(
    os.environ.get("FALLBACK_DOMAINS_FILE", "data/403_fallback_domains.json")
)
if not FALLBACK_DOMAINS_FILE.is_absolute():
    FALLBACK_DOMAINS_FILE = PROJECT_ROOT / FALLBACK_DOMAINS_FILE

# Phase 1: speak last article (TTS + Telegram audio)
TTS_ENABLED = _bool("TTS_ENABLED", True)
TTS_MODEL = os.environ.get("TTS_MODEL", "KittenML/kitten-tts-mini-0.8").strip()
TTS_VOICE = os.environ.get("TTS_VOICE", "Jasper").strip()
TTS_CHUNK_CHARS = _int("TTS_CHUNK_CHARS", 3500)
TTS_NORMALIZE_ENABLED = _bool("TTS_NORMALIZE_ENABLED", True)
TTS_REPLACEMENTS_FILE = resolve_project_path(
    os.environ.get("TTS_REPLACEMENTS_FILE", "config/tts_replacements.json")
)
# Short ALL-CAPS tokens (no tts_replacements rule): Ollama decides acronym vs emphasis
TTS_ACRONYM_ENABLED = _bool("TTS_ACRONYM_ENABLED", True)
TTS_ACRONYM_OLLAMA_ENABLED = _bool("TTS_ACRONYM_OLLAMA_ENABLED", True)
TTS_ACRONYM_MIN_LETTERS = _int("TTS_ACRONYM_MIN_LETTERS", 2)
TTS_ACRONYM_MAX_LETTERS = _int("TTS_ACRONYM_MAX_LETTERS", 5)
TTS_ACRONYM_OLLAMA_TIMEOUT = _int("TTS_ACRONYM_OLLAMA_TIMEOUT", 60)
# Month abbreviations (Jan → January): Ollama decides month vs name/other
TTS_MONTH_ENABLED = _bool("TTS_MONTH_ENABLED", True)
TTS_MONTH_OLLAMA_ENABLED = _bool("TTS_MONTH_OLLAMA_ENABLED", True)
TTS_MONTH_OLLAMA_TIMEOUT = _int("TTS_MONTH_OLLAMA_TIMEOUT", 60)
TTS_MONTH_DATE_FALLBACK = _bool("TTS_MONTH_DATE_FALLBACK", True)
# Spoken "From {site} dot com" intro/outro on article audio (requires source domain)
TTS_SOURCE_BRANDING_ENABLED = _bool("TTS_SOURCE_BRANDING_ENABLED", True)
# Silence prepended before narration (milliseconds)
TTS_LEAD_SILENCE_MS = _int("TTS_LEAD_SILENCE_MS", 1000)
# Crossfade between TTS chunks to reduce clicks at stitch points (milliseconds)
TTS_CHUNK_CROSSFADE_MS = _int("TTS_CHUNK_CROSSFADE_MS", 50)
# Final MP3 encode: sample rate and CBR bitrate (better mobile decoder compatibility)
TTS_MP3_SAMPLE_RATE = _int("TTS_MP3_SAMPLE_RATE", 44100)
TTS_MP3_BITRATE = os.environ.get("TTS_MP3_BITRATE", "128k").strip() or "128k"
# Ollama suggestions for /pronounce and "Fix a word" button
PRONUNCIATION_SUGGEST_ENABLED = _bool("PRONUNCIATION_SUGGEST_ENABLED", True)
PRONUNCIATION_SUGGEST_COUNT = _int("PRONUNCIATION_SUGGEST_COUNT", 4)
PRONUNCIATION_OLLAMA_TIMEOUT = _int("PRONUNCIATION_OLLAMA_TIMEOUT", 120)
LAST_ARTICLE_TTL_SECONDS = _int("LAST_ARTICLE_TTL_SECONDS", 72 * 3600)
ARTICLE_CACHE_DIR = Path(os.environ.get("ARTICLE_CACHE_DIR", "data/article_cache"))
if not ARTICLE_CACHE_DIR.is_absolute():
    ARTICLE_CACHE_DIR = PROJECT_ROOT / ARTICLE_CACHE_DIR
TEST_ARTICLES_DIR = Path(os.environ.get("TEST_ARTICLES_DIR", "test_articles"))
if not TEST_ARTICLES_DIR.is_absolute():
    TEST_ARTICLES_DIR = PROJECT_ROOT / TEST_ARTICLES_DIR


def ensure_test_articles_dir() -> Path:
    """Create TEST_ARTICLES_DIR if missing; return the path."""
    TEST_ARTICLES_DIR.mkdir(parents=True, exist_ok=True)
    return TEST_ARTICLES_DIR
AUDIO_OUTPUT_DIR = Path(os.environ.get("AUDIO_OUTPUT_DIR", "data/audio"))
if not AUDIO_OUTPUT_DIR.is_absolute():
    AUDIO_OUTPUT_DIR = PROJECT_ROOT / AUDIO_OUTPUT_DIR
# Running averages for TTS throughput (words/sec, chars/sec)
NERD_STATS_FILE = Path(os.environ.get("NERD_STATS_FILE", "data/tts_nerd_stats.json"))
if not NERD_STATS_FILE.is_absolute():
    NERD_STATS_FILE = PROJECT_ROOT / NERD_STATS_FILE
# Per-user Telegram toggles (nerd flash, TTS ETA, …)
USER_SETTINGS_FILE = Path(
    os.environ.get("USER_SETTINGS_FILE", "data/user_settings.json")
)
if not USER_SETTINGS_FILE.is_absolute():
    USER_SETTINGS_FILE = PROJECT_ROOT / USER_SETTINGS_FILE
# Last antibot-blocked URL per user (Retry via Chrome survives bot restarts)
LAST_BLOCKED_FILE = Path(
    os.environ.get("LAST_BLOCKED_FILE", "data/last_blocked.json")
)
if not LAST_BLOCKED_FILE.is_absolute():
    LAST_BLOCKED_FILE = PROJECT_ROOT / LAST_BLOCKED_FILE
# Telegram send_audio limit (bytes); split into parts if larger
TELEGRAM_AUDIO_MAX_BYTES = _int("TELEGRAM_AUDIO_MAX_BYTES", 48 * 1024 * 1024)

# Phase 2: overnight briefing → Google Drive
BRIEFING_ENABLED = _bool("BRIEFING_ENABLED", False)
BRIEFING_CONFIG_FILE = resolve_project_path(
    os.environ.get("BRIEFING_CONFIG_FILE", "briefing.yaml")
)
GOOGLE_DRIVE_FOLDER_ID = os.environ.get("GOOGLE_DRIVE_FOLDER_ID", "").strip()
GOOGLE_APPLICATION_CREDENTIALS = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
BRIEFING_RETENTION_DAYS = _int("BRIEFING_RETENTION_DAYS", 7)
BRIEFING_OUTPUT_DIR = Path(os.environ.get("BRIEFING_OUTPUT_DIR", "data/briefings"))
if not BRIEFING_OUTPUT_DIR.is_absolute():
    BRIEFING_OUTPUT_DIR = PROJECT_ROOT / BRIEFING_OUTPUT_DIR
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").strip()
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.1:8b").strip()
BRIEFING_TARGET_MINUTES = _int("BRIEFING_TARGET_MINUTES", 60)
BRIEFING_WORDS_PER_MINUTE = _int("BRIEFING_WORDS_PER_MINUTE", 150)

# Deep research (GUI): Google News topic → Ollama article
RESEARCH_MAX_ARTICLES = _int("RESEARCH_MAX_ARTICLES", 10)
RESEARCH_TARGET_WORDS = _int("RESEARCH_TARGET_WORDS", 1000)
RESEARCH_OLLAMA_TIMEOUT = _int("RESEARCH_OLLAMA_TIMEOUT", 300)

# ClickBaitDeflate: summarize clickbait articles via local Ollama
CLICKBAITDEFLATE_FILE = Path(
    os.environ.get("CLICKBAITDEFLATE_FILE", "data/clickbaitdeflate_domains.json")
)
if not CLICKBAITDEFLATE_FILE.is_absolute():
    CLICKBAITDEFLATE_FILE = PROJECT_ROOT / CLICKBAITDEFLATE_FILE
CLICKBAITDEFLATE_PROMPT_FILE = resolve_project_path(
    os.environ.get(
        "CLICKBAITDEFLATE_PROMPT_FILE", "config/clickbaitdeflate_prompt.txt"
    )
)
CLICKBAITDEFLATE_OLLAMA_TIMEOUT = _int("CLICKBAITDEFLATE_OLLAMA_TIMEOUT", 300)
CLICKBAITDEFLATE_MAX_ARTICLE_CHARS = _int("CLICKBAITDEFLATE_MAX_ARTICLE_CHARS", 12000)

# Blog watchlist: poll RSS/WordPress and notify on new posts
WATCHLIST_ENABLED = _bool("WATCHLIST_ENABLED", True)
WATCHLIST_FILE = Path(os.environ.get("WATCHLIST_FILE", "data/watchlist.json"))
if not WATCHLIST_FILE.is_absolute():
    WATCHLIST_FILE = PROJECT_ROOT / WATCHLIST_FILE
WATCHLIST_TICK_SECONDS = _int("WATCHLIST_TICK_SECONDS", 60)
WATCHLIST_DEFAULT_INTERVAL_MINUTES = _int("WATCHLIST_DEFAULT_INTERVAL_MINUTES", 60)
# Local-time quiet hours: no automatic polls or Telegram digests (manual /watch_check still runs).
WATCHLIST_DND_ENABLED = _bool("WATCHLIST_DND_ENABLED", True)
WATCHLIST_DND_START_HOUR = _int("WATCHLIST_DND_START_HOUR", 0)
WATCHLIST_DND_END_HOUR = _int("WATCHLIST_DND_END_HOUR", 4)
