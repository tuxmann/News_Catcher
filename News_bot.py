"""Telegram bot: URL in, article text out."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import httpx
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    Message,
    MessageEntity,
    Update,
)
from telegram.error import TelegramError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

from newscatcher import config
from newscatcher.article_filters import (
    add_eliminate_phrase,
    load_eliminate_phrases,
    normalize_site_key,
    remove_eliminate_phrase,
)
from newscatcher.article_format import format_paragraphs_for_telegram
from newscatcher.fixaword_store import (
    FixAWordEntry,
    add_entry as add_fixaword_entry,
    get_entry as get_fixaword_entry,
    list_entries as list_fixaword_entries,
    remove_entry as remove_fixaword_entry,
)
from newscatcher.workarounds_store import add_workaround, load_workarounds
from newscatcher.article_cache import load_last_article, purge_expired as purge_article_cache, save_last_article
from newscatcher.article_export import (
    domain_to_display_name,
    is_save_to_disk_phrase,
    save_article_text_file,
    telegram_audio_filename,
)
from newscatcher.clickbaitdeflate import deflate_article
from newscatcher.clickbaitdeflate_store import (
    add_clickbait_domain,
    load_clickbait_domains,
    remove_clickbait_domain,
)
from newscatcher.domains_store import (
    add_bad_domain,
    bad_domain_refusal_message,
    host_allowed,
    host_is_bad,
    is_valid_registrable_domain,
    load_bad_domains,
    load_domains,
    normalize_registrable_hint,
    registrable_domain_from_url,
    save_bad_domains,
    save_domains,
)
from newscatcher.article_strip import (
    SiteStripRules,
    add_html_selector,
    domain_is_watchlisted,
    load_strip_rules,
    remove_site_rules,
    set_trailing_emphasis,
    watchlist_domains,
)
from newscatcher.extract import extract_article
from newscatcher.article_recover import recover_extracted_article
from newscatcher.fetch import (
    FetchError,
    FetchOk,
    FetchOversizeKnown,
    FetchOversizeUnknown,
    fetch_url,
)
from newscatcher.fetch_403 import try_browser_only_fetch
from newscatcher.fetch_timing_store import (
    estimate_fetch_seconds,
    format_slow_fetch_notice,
    record_fetch_seconds,
)
from newscatcher.gui_service import deep_research
from newscatcher.pronunciation_suggest import suggest_pronunciations
from newscatcher.research import (
    RESEARCH_LENGTH_PRESETS,
    ResearchOptions,
    answer_research_followup,
    is_google_news_coverage_url,
    is_research_article_url,
    split_research_display,
)
from newscatcher.nerd_stats_store import (
    estimate_gen_seconds,
    format_eta_suffix,
    format_nerd_flash,
    format_nerdstats_report,
    load_nerd_stats,
    record_full_article_sample,
)
from newscatcher.tts import (
    build_narration_text,
    is_speak_phrase,
    split_mp3_for_telegram,
    synthesize_pronunciation_sample,
    synthesize_to_mp3,
)
from newscatcher.tts_branding import build_deep_research_outro_text
from newscatcher.tts_normalize import (
    add_literal_replacement,
    find_literal_replacements,
    remove_literal_replacement,
)
from newscatcher.user_settings_store import (
    UserSettings,
    format_settings_text,
    load_user_settings,
    toggle_user_setting,
)
from newscatcher.watchlist import (
    CandidatePost,
    check_site,
    domain_hint_from_user_input,
    format_site_digest,
)
from newscatcher.watchlist_store import (
    format_quiet_hours,
    is_quiet_hours,
    DEFAULT_CHECK_INTERVAL_MINUTES,
    WatchedSite,
    get_site,
    load_watchlist,
    normalize_check_interval,
    remove_site,
    set_interval,
    site_is_due,
    upsert_site,
)


def _antibot_domain_hint(domain: str) -> list[str]:
    """Extra tips when a known hard anti-bot stack still blocks after bypasses."""
    d = domain.lower()
    if d in ("reuters.com",) or d.endswith(".reuters.com"):
        return [
            "",
            "Reuters uses DataDome. Bypass uses headed Chrome with a persistent profile "
            "(PLAYWRIGHT_HEADLESS=0, DISPLAY set). If it still fails, tap "
            "Retry via Chrome on this message.",
        ]
    if d in ("nytimes.com",) or d.endswith(".nytimes.com"):
        return [
            "",
            "NYT uses DataDome. Bypass needs headed Chrome with a persistent profile "
            "(PLAYWRIGHT_HEADLESS=0, DISPLAY set; profile in PLAYWRIGHT_USER_DATA_DIR). "
            "/fix_403 alone will not help if the browser challenge never clears.",
        ]
    if d in ("telegraph.co.uk",) or d.endswith(".telegraph.co.uk"):
        return [
            "",
            "Telegraph uses Akamai/TollBit. Headed Chrome usually works automatically "
            "(PLAYWRIGHT_HEADLESS=0 with DISPLAY). If it still fails, disable any VPN "
            "on the bot machine.",
        ]
    return []


def _fetch_error_reply(exc: FetchError) -> str:
    s = str(exc)
    is_401 = s == "HTTP 401" or s.startswith("HTTP 401")
    is_antibot = (
        is_401
        or bool(exc.blocked_domain)
        or s.startswith("HTTP 402")
        or s.startswith("HTTP 403")
    )
    if not is_antibot:
        return s

    domain = exc.blocked_domain or "this site"
    tried = exc.tried_strategies
    code = "401" if is_401 else "403"
    if s.startswith("HTTP "):
        parts = s.split()
        if len(parts) >= 2 and parts[1].isdigit():
            code = parts[1]

    if code == "401":
        lines = [
            f"HTTP 401 — {domain} blocked the request (often Reuters/DataDome).",
        ]
    else:
        lines = [
            f"HTTP {code} — {domain} blocked plain HTTP (anti-bot / paywall probe).",
        ]
    if tried:
        lines.append("Tried: " + ", ".join(tried) + ".")
    elif code == "401":
        lines.append(
            "Bypass not run yet — set ANTIBOT_FALLBACK_STATUSES=401,402,403 in .env "
            "and restart the bot."
        )
    lines.extend(
        [
            "",
            "Send the article URL again (bypass runs automatically), tap "
            "Retry via Chrome, or:",
            f"/fix_403 {domain}",
            "  — record the domain and retry the last blocked URL",
            "",
            "If it keeps failing:",
            "• USER_AGENT in .env must be a full Chrome string (see .env.example)",
            "• pip install curl_cffi patchright && patchright install chromium",
        ]
    )
    lines.extend(_antibot_domain_hint(domain))
    return "\n".join(lines)


logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    level=logging.INFO,
)
# python-telegram-bot polls via httpx; keep those request lines off INFO.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

# Keep in sync with CommandHandler registrations in main().
_BOT_COMMAND_NAMES = frozenset(
    {
        "start",
        "list_domains",
        "add_domain",
        "remove_domain",
        "list_bad_domains",
        "remove_bad_domain",
        "override_bad_domain",
        "fix_403",
        "pronounce",
        "add_pronunciation",
        "find_pronunciation",
        "delete_pronunciation",
        "fixaword",
        "fixaword_list",
        "list_workarounds",
        "speak",
        "research",
        "nevermind",
        "nerdstats",
        "settings",
        "watch_add",
        "watch_list",
        "watch_remove",
        "watch_interval",
        "watch_check",
        "eliminate_phrase",
        "list_eliminate_phrases",
        "remove_eliminate_phrase",
        "strip_rule",
        "list_strip_rules",
        "remove_strip_rule",
        "clickbaitdeflate",
        "list_clickbaitdeflate",
        "remove_clickbaitdeflate",
    }
)


def _leading_command_name(text: str) -> str | None:
    if not text.startswith("/"):
        return None
    segment = text.split(None, 1)[0]
    if "@" in segment:
        segment = segment.split("@", 1)[0]
    name = segment[1:]
    return name.lower() if name else None


class UnlistedSlashCommandFilter(filters.MessageFilter):
    """Leading /command entity for a command this bot does not implement."""

    __slots__ = ()

    def filter(self, message: Message) -> bool:
        text = message.text
        if not text:
            return False
        ents = message.entities
        if not ents or ents[0].offset != 0 or ents[0].type != MessageEntity.BOT_COMMAND:
            return False
        cmd = _leading_command_name(text)
        return cmd is not None and cmd not in _BOT_COMMAND_NAMES


UNLISTED_SLASH_COMMAND = UnlistedSlashCommandFilter()

PENDING_OVERSIZE: dict[str, "PendingOversize"] = {}
PENDING_DOMAIN_ADD: dict[str, "PendingDomainAdd"] = {}
PENDING_CLICKBAIT_ADD: dict[str, "PendingClickbaitAdd"] = {}
PENDING_DOMAIN_BAD: dict[str, "PendingDomainBad"] = {}
PENDING_PRONUNCIATION: dict[str, "PendingPronunciation"] = {}
PRONUNCIATION_BATCHES: dict[str, list[tuple[str, int, int]]] = {}
PENDING_WORD_FIX: dict[int, "PendingWordFix"] = {}
PENDING_SPEAK_PHRASE: dict[int, "PendingSpeakPhrase"] = {}
PENDING_RULE_ACTION: dict[str, "PendingRuleAction"] = {}
PENDING_FIND_SESSION: dict[str, "PendingFindSession"] = {}
PENDING_WATCH_POST: dict[str, "PendingWatchPost"] = {}
PENDING_ELIMINATE_PHRASE: dict[int, "PendingEliminatePhrase"] = {}
PENDING_ELIMINATE_DELETE: dict[str, "PendingEliminateDelete"] = {}
PENDING_COMMAND: dict[int, "PendingCommand"] = {}
PENDING_RESEARCH_CHAT: dict[int, "PendingResearchChat"] = {}
PENDING_SOMETHING_WRONG: dict[str, "PendingSomethingWrong"] = {}
PENDING_FIXAWORD_ADD: dict[str, "PendingFixAWordAdd"] = {}
# Last article-action keyboard per user: (chat_id, message_id, markup)
LAST_ARTICLE_ACTION_MSG: dict[int, tuple[int, int, InlineKeyboardMarkup]] = {}

_COMMAND_PENDING_TTL = 30 * 60
_RESEARCH_CHAT_TTL = 24 * 3600

# Inline actions after an article is delivered (callback_data must be <= 64 bytes).
_CALLBACK_SPEAK = "a:speak"
_CALLBACK_SAVE = "a:save"
_CALLBACK_READ = "a:read"
_CALLBACK_ELIMINATE = "a:elim"
_CALLBACK_WORD_FIX = "a:wordfix"
_CALLBACK_WORD_FIX_RETRY = "wf:retry"
_CALLBACK_WORD_FIX_FEEDBACK = "wf:feedback"
_CALLBACK_WORD_FIX_CUSTOM = "wf:custom"
_CALLBACK_SPEAK_PHRASE = "s:phrase"
_CALLBACK_RETRY_CHROME = "abr:chrome"
# "Something wrong?" menu: sw (open), swb (bad domain), swf (workarounds), swx (back).
# Fix-a-Word list: fwa (add), fwg (get), fwf (fix), fwr (regenerate),
# fwm (remove menu), fwb (back to list), fwd (delete one).

WORD_FIX_HELP = (
    "How fix-a-word works:\n"
    "1. Reply with the word or phrase that sounds wrong in the audio.\n"
    "2. Ollama suggests spellings — you'll get a short audio clip for each.\n"
    "3. Tap Save on the sample you like (writes to tts_replacements.json).\n"
    "4. Not happy? Tap Retry, Send feedback, or My spelling to try your own.\n\n"
    "Send /nevermind anytime to cancel and wait for the next article URL.\n\n"
    "Example words: Polish, U.S., a.m., Mesa"
)


@dataclass
class PendingOversize:
    user_id: int
    url: str
    expires_monotonic: float


@dataclass
class PendingPronunciation:
    user_id: int
    from_text: str
    to_text: str
    expires_monotonic: float
    chat_id: int
    message_id: int
    batch_id: str


@dataclass
class PendingDomainAdd:
    user_id: int
    url: str
    domain: str
    expires_monotonic: float


@dataclass
class PendingClickbaitAdd:
    """Offer to add a domain to the ClickBaitDeflate list after /clickbaitdeflate."""

    user_id: int
    url: str
    domain: str
    expires_monotonic: float


@dataclass
class PendingDomainBad:
    user_id: int
    domain: str
    url: str
    expires_monotonic: float


@dataclass
class PendingWordFix:
    """Word-fix session: awaiting word, feedback, or follow-up after samples."""

    user_id: int
    article_title: str | None
    article_text: str | None
    from_text: str | None = None
    tried_spellings: list[str] = field(default_factory=list)
    step: str = "awaiting_word"
    expires_monotonic: float = 0.0


@dataclass
class PendingSpeakPhrase:
    """Waiting for a test sentence after tapping Test phrase."""

    user_id: int
    expires_monotonic: float


@dataclass
class PendingRuleAction:
    """Find-pronunciation match: pronounce or delete an existing rule."""

    user_id: int
    from_text: str
    to_text: str
    expires_monotonic: float


@dataclass
class PendingFindSession:
    """Session after /find_pronunciation: confirm pronounce-all."""

    user_id: int
    matches: list[tuple[str, str]]
    expires_monotonic: float


@dataclass
class PendingWatchPost:
    """Watchlist digest: Read or Speak one or all new posts from a site."""

    user_id: int
    domain: str
    posts: list[CandidatePost]
    action: str | None = None
    expires_monotonic: float = 0.0


@dataclass
class PendingEliminatePhrase:
    """Interactive /eliminate_phrase: website first, then phrase."""

    user_id: int
    domain: str | None = None
    step: str = "awaiting_website"
    expires_monotonic: float = 0.0


@dataclass
class PendingEliminateDelete:
    user_id: int
    domain: str
    phrase: str
    expires_monotonic: float


@dataclass
class PendingCommand:
    """Multi-step Telegram command (research, watch_add, etc.)."""

    user_id: int
    command: str
    step: str
    data: dict = field(default_factory=dict)
    expires_monotonic: float = 0.0


@dataclass
class PendingSomethingWrong:
    """URL a user flagged via "Something wrong?" (bad domain / find workarounds)."""

    user_id: int
    url: str
    domain: str
    back_markup: InlineKeyboardMarkup
    expires_monotonic: float = 0.0


@dataclass
class PendingFixAWordAdd:
    """Article + audio from a finished speak, waiting for "Add to Fix a Word list"."""

    user_id: int
    url: str
    title: str | None
    text: str
    audio_paths: list[Path]
    expires_monotonic: float = 0.0


@dataclass
class PendingResearchChat:
    """Follow-up Q&A after a deep-research article."""

    user_id: int
    topic: str
    headline: str
    article_body: str
    source_titles: list[str]
    source_urls: list[str]
    history: list[tuple[str, str]] = field(default_factory=list)
    expires_monotonic: float = 0.0


def _allowed_user(user_id: int) -> bool:
    if not config.ALLOWED_TELEGRAM_USER_IDS:
        return False
    return user_id in config.ALLOWED_TELEGRAM_USER_IDS


def _two_column_rows(
    buttons: list[InlineKeyboardButton],
) -> list[list[InlineKeyboardButton]]:
    """Pack short inline buttons into rows of two."""
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(buttons), 2):
        rows.append(buttons[i : i + 2])
    return rows


def _read_article_button() -> InlineKeyboardButton:
    return InlineKeyboardButton("Read article", callback_data=_CALLBACK_READ)


def _read_article_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_read_article_button()]])


def _flatten_keyboard_buttons(
    markup: InlineKeyboardMarkup | None,
) -> list[InlineKeyboardButton]:
    if markup is None:
        return []
    return [button for row in markup.inline_keyboard for button in row]


def _is_article_actions_markup(markup: InlineKeyboardMarkup | None) -> bool:
    datas = {
        button.callback_data for button in _flatten_keyboard_buttons(markup)
    }
    return bool(
        datas
        & {
            _CALLBACK_SPEAK,
            _CALLBACK_SAVE,
            _CALLBACK_ELIMINATE,
            _CALLBACK_READ,
        }
    )


def _keyboard_with_read_instead_of_speak(
    markup: InlineKeyboardMarkup | None,
) -> InlineKeyboardMarkup:
    """Replace Speak to me with Read article, keeping the other action buttons."""
    buttons: list[InlineKeyboardButton] = []
    saw_read = False
    for button in _flatten_keyboard_buttons(markup):
        if button.callback_data == _CALLBACK_SPEAK:
            if not saw_read:
                buttons.append(_read_article_button())
                saw_read = True
            continue
        if button.callback_data == _CALLBACK_READ:
            saw_read = True
        buttons.append(button)
    if not saw_read:
        buttons.insert(0, _read_article_button())
    return InlineKeyboardMarkup(_two_column_rows(buttons))


def _keyboard_with_speak_instead_of_read(
    markup: InlineKeyboardMarkup | None,
) -> InlineKeyboardMarkup:
    """Restore Speak to me after a failed speak, unless Speak only hid it."""
    buttons: list[InlineKeyboardButton] = []
    saw_speak = False
    for button in _flatten_keyboard_buttons(markup):
        if button.callback_data == _CALLBACK_READ:
            if not saw_speak:
                buttons.append(
                    InlineKeyboardButton("Speak to me", callback_data=_CALLBACK_SPEAK)
                )
                saw_speak = True
            continue
        if button.callback_data == _CALLBACK_SPEAK:
            saw_speak = True
        buttons.append(button)
    if not saw_speak:
        buttons.insert(
            0, InlineKeyboardButton("Speak to me", callback_data=_CALLBACK_SPEAK)
        )
    return InlineKeyboardMarkup(_two_column_rows(buttons))


def _remember_article_action_message(user_id: int, message: Message) -> None:
    markup = message.reply_markup
    if markup is None:
        LAST_ARTICLE_ACTION_MSG.pop(user_id, None)
        return
    LAST_ARTICLE_ACTION_MSG[user_id] = (message.chat_id, message.message_id, markup)


def _swap_pending_article_back_markups(user_id: int, *, generating: bool) -> None:
    speak_only = load_user_settings(config.USER_SETTINGS_FILE, user_id).speak_only
    for pending in PENDING_SOMETHING_WRONG.values():
        if pending.user_id != user_id:
            continue
        if generating or speak_only:
            pending.back_markup = _keyboard_with_read_instead_of_speak(
                pending.back_markup
            )
        else:
            pending.back_markup = _keyboard_with_speak_instead_of_read(
                pending.back_markup
            )


async def _edit_article_action_markup(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    chat_id: int,
    message_id: int,
    markup: InlineKeyboardMarkup,
) -> None:
    try:
        await context.bot.edit_message_reply_markup(
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=markup,
        )
    except TelegramError:
        pass


async def _set_article_actions_generating(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    generating: bool,
) -> None:
    """Swap Speak to me ↔ Read article on the latest article keyboard."""
    if not update.effective_user:
        return
    user_id = update.effective_user.id
    speak_only = load_user_settings(config.USER_SETTINGS_FILE, user_id).speak_only
    _swap_pending_article_back_markups(user_id, generating=generating)

    targets: list[tuple[int, int, InlineKeyboardMarkup | None]] = []
    query = update.callback_query
    if (
        query
        and query.message
        and _is_article_actions_markup(query.message.reply_markup)
    ):
        targets.append(
            (
                query.message.chat_id,
                query.message.message_id,
                query.message.reply_markup,
            )
        )
    stored = LAST_ARTICLE_ACTION_MSG.get(user_id)
    if stored is not None:
        chat_id, message_id, stored_markup = stored
        if not any(item[0] == chat_id and item[1] == message_id for item in targets):
            targets.append((chat_id, message_id, stored_markup))

    latest_markup: InlineKeyboardMarkup | None = None
    latest_ids: tuple[int, int] | None = None
    for chat_id, message_id, current in targets:
        if generating or speak_only:
            markup = _keyboard_with_read_instead_of_speak(current)
        else:
            markup = _keyboard_with_speak_instead_of_read(current)
        await _edit_article_action_markup(
            context,
            chat_id=chat_id,
            message_id=message_id,
            markup=markup,
        )
        latest_markup = markup
        latest_ids = (chat_id, message_id)
    if latest_ids is not None and latest_markup is not None:
        LAST_ARTICLE_ACTION_MSG[user_id] = (
            latest_ids[0],
            latest_ids[1],
            latest_markup,
        )


def _article_actions_keyboard(
    *,
    block_token: str | None = None,
    wrong_token: str | None = None,
    speak_only: bool = False,
    generating: bool = False,
) -> InlineKeyboardMarkup:
    buttons: list[InlineKeyboardButton] = []
    if speak_only or generating:
        buttons.append(_read_article_button())
    else:
        buttons.append(
            InlineKeyboardButton("Speak to me", callback_data=_CALLBACK_SPEAK)
        )
    buttons.extend(
        [
            InlineKeyboardButton("Save to disk", callback_data=_CALLBACK_SAVE),
            InlineKeyboardButton(
                "Eliminate phrase", callback_data=_CALLBACK_ELIMINATE
            ),
        ]
    )
    if block_token:
        buttons.append(
            InlineKeyboardButton("Block website", callback_data=f"b:{block_token}")
        )
    if wrong_token:
        buttons.append(
            InlineKeyboardButton("Something wrong?", callback_data=f"sw:{wrong_token}")
        )
    return InlineKeyboardMarkup(_two_column_rows(buttons))


def _something_wrong_menu_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        _two_column_rows(
            [
                InlineKeyboardButton(
                    "Add to bad domains", callback_data=f"swb:{token}"
                ),
                InlineKeyboardButton(
                    "Add to Find Workarounds List", callback_data=f"swf:{token}"
                ),
                InlineKeyboardButton("Back", callback_data=f"swx:{token}"),
            ]
        )
    )


def _word_fix_followup_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        _two_column_rows(
            [
                InlineKeyboardButton("Retry", callback_data=_CALLBACK_WORD_FIX_RETRY),
                InlineKeyboardButton(
                    "Send feedback", callback_data=_CALLBACK_WORD_FIX_FEEDBACK
                ),
                InlineKeyboardButton(
                    "My spelling", callback_data=_CALLBACK_WORD_FIX_CUSTOM
                ),
            ]
        )
    )


async def _send_word_fix_followup(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    chat_id: int,
    user_id: int,
    article_title: str | None,
    article_text: str | None,
    from_text: str,
    tried_spellings: list[str],
    message: str = (
        "Tap Save on a sample you like, or use the buttons below for more options.\n"
        "Send /nevermind to cancel and wait for the next article URL."
    ),
) -> None:
    _pending_word_fix_put(
        user_id,
        article_title,
        article_text,
        from_text=from_text,
        tried_spellings=tried_spellings,
        step="after_samples",
    )
    await context.bot.send_message(
        chat_id,
        message,
        reply_markup=_word_fix_followup_keyboard(),
    )


def _after_audio_keyboard(
    fixaword_token: str | None = None,
    *,
    include_read_article: bool = False,
) -> InlineKeyboardMarkup:
    buttons: list[InlineKeyboardButton] = []
    if include_read_article:
        buttons.append(
            InlineKeyboardButton("Read article", callback_data=_CALLBACK_READ)
        )
    buttons.append(InlineKeyboardButton("Fix a word", callback_data=_CALLBACK_WORD_FIX))
    if fixaword_token:
        buttons.append(
            InlineKeyboardButton(
                "Add article to Fix a Word list",
                callback_data=f"fwa:{fixaword_token}",
            )
        )
    return InlineKeyboardMarkup(_two_column_rows(buttons))


def _settings_keyboard(settings: UserSettings) -> InlineKeyboardMarkup:
    flash = "ON" if settings.show_nerd_flash else "OFF"
    eta = "ON" if settings.show_tts_eta else "OFF"
    speak = "ON" if settings.speak_only else "OFF"
    return InlineKeyboardMarkup(
        _two_column_rows(
            [
                InlineKeyboardButton(f"Nerd flash: {flash}", callback_data="ns:flash"),
                InlineKeyboardButton(f"TTS ETA: {eta}", callback_data="ns:eta"),
                InlineKeyboardButton(f"Speak only: {speak}", callback_data="ns:speak"),
            ]
        )
    )


def _speak_phrase_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Test phrase", callback_data=_CALLBACK_SPEAK_PHRASE)]]
    )


def _action_chat_id(update: Update) -> int | None:
    if update.effective_chat:
        return update.effective_chat.id
    query = update.callback_query
    if query and query.message:
        return query.message.chat_id
    return None


async def _bot_send_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    *,
    chat_id: int | None = None,
) -> None:
    cid = chat_id if chat_id is not None else _action_chat_id(update)
    if cid is None:
        return
    await context.bot.send_message(cid, text)


async def _send_audio(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    audio: InputFile | object,
    **kwargs: object,
) -> Message | None:
    """
    Send audio with generous upload timeouts.

    Returns the Telegram Message on success, or None on TimedOut (the file may
    still arrive — python-telegram-bot defaults are too short for large MP3s).
    """
    try:
        return await context.bot.send_audio(
            chat_id,
            audio=audio,
            write_timeout=float(config.TELEGRAM_WRITE_TIMEOUT),
            read_timeout=float(config.TELEGRAM_READ_TIMEOUT),
            **kwargs,
        )
    except TimedOut:
        logger.warning(
            "send_audio timed out for chat %s (Telegram may still deliver the file)",
            chat_id,
        )
        return None


# Between logical paragraphs packed into one Telegram message (extract uses \n\n already).
PARAGRAPH_GAP = "\n\n"

# Reserve room for "123 of 456\n\n" prefix (Telegram hard limit 4096).
_HEADER_RESERVE = 32
_TELEGRAM_HARD_MAX = 4096


def _split_paragraphs(text: str) -> list[str]:
    """Logical paragraphs (blank-line separated); preserves inner single newlines."""
    text = text.strip()
    if not text:
        return []
    return [p.strip() for p in re.split(r"\n\s*\n+", text) if p.strip()]


def _split_words_only(s: str, max_len: int) -> list[str]:
    """Split on whitespace only; each segment length <= max_len when possible."""
    words = s.split()
    if not words:
        return []
    out: list[str] = []
    cur: list[str] = []
    ln = 0
    for w in words:
        need = len(w) + (1 if cur else 0)
        if ln + need <= max_len:
            cur.append(w)
            ln += need
            continue
        if cur:
            out.append(" ".join(cur))
            cur = []
            ln = 0
        if len(w) <= max_len:
            cur = [w]
            ln = len(w)
        else:
            out.append(w)
    if cur:
        out.append(" ".join(cur))
    return out


def _split_long_block(s: str, max_len: int) -> list[str]:
    """
    Break a block that exceeds max_len: prefer sentence boundaries, then words.
    Never splits inside a word unless a single word exceeds max_len.
    """
    s = s.strip()
    if len(s) <= max_len:
        return [s]
    sentences = re.split(r"(?<=[.!?…])\s+", s)
    if len(sentences) <= 1:
        return _split_words_only(s, max_len)
    out: list[str] = []
    buf = ""
    for sent in sentences:
        sent = sent.strip()
        if not sent:
            continue
        trial = sent if not buf else f"{buf} {sent}"
        if len(trial) <= max_len:
            buf = trial
        else:
            if buf:
                out.append(buf)
            if len(sent) <= max_len:
                buf = sent
            else:
                out.extend(_split_words_only(sent, max_len))
                buf = ""
    if buf:
        out.append(buf)
    return out


def _atomic_units_for_chunking(paragraphs: list[str], max_unit_len: int) -> list[str]:
    units: list[str] = []
    for p in paragraphs:
        if len(p) <= max_unit_len:
            units.append(p)
        else:
            units.extend(_split_long_block(p, max_unit_len))
    return units


def _pack_units_into_chunks(units: list[str], max_body_len: int) -> list[str]:
    """Concatenate whole units with PARAGRAPH_GAP; never split a unit."""
    if not units:
        return []
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    gap_len = len(PARAGRAPH_GAP)

    for u in units:
        extra = len(u) + (gap_len if cur else 0)
        if cur_len + extra <= max_body_len:
            cur.append(u)
            cur_len += extra
            continue
        if cur:
            chunks.append(PARAGRAPH_GAP.join(cur))
        cur = [u]
        cur_len = len(u)

    if cur:
        chunks.append(PARAGRAPH_GAP.join(cur))
    return chunks


def _format_article_chunks(text: str, max_message_len: int) -> list[str]:
    """
    Build Telegram messages: each starts with 'i of n\\n\\n' and contains only
    whole paragraphs (or sentence/word splits when one paragraph is too long).
    """
    max_message_len = min(max_message_len, _TELEGRAM_HARD_MAX)
    paragraphs = _split_paragraphs(text)
    if not paragraphs:
        return []

    def build_with_body_budget(body_budget: int) -> list[str]:
        units = _atomic_units_for_chunking(paragraphs, body_budget)
        bodies = _pack_units_into_chunks(units, body_budget)
        total = len(bodies)
        messages: list[str] = []
        for i, body in enumerate(bodies):
            prefix = f"{i + 1} of {total}\n\n"
            messages.append(prefix + body)
        return messages

    body_budget = max(256, max_message_len - _HEADER_RESERVE)
    messages = build_with_body_budget(body_budget)
    while any(len(m) > max_message_len for m in messages) and body_budget > 256:
        body_budget = max(256, body_budget - 50)
        messages = build_with_body_budget(body_budget)
    return messages


def _extract_first_url(text: str) -> str | None:
    m = URL_RE.search(text)
    return m.group(0).rstrip(").,;") if m else None


def _pending_domain_put(user_id: int, url: str, domain: str) -> tuple[str, InlineKeyboardMarkup]:
    token = secrets.token_hex(8)
    PENDING_DOMAIN_ADD[token] = PendingDomainAdd(
        user_id=user_id,
        url=url,
        domain=domain,
        expires_monotonic=time.monotonic() + config.PENDING_OVERSIZE_TTL,
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Add to list", callback_data=f"y:{token}"),
                InlineKeyboardButton("No", callback_data=f"n:{token}"),
            ]
        ]
    )
    return token, kb


def _pending_clickbait_add_put(
    user_id: int, url: str, domain: str
) -> tuple[str, InlineKeyboardMarkup]:
    token = secrets.token_hex(8)
    PENDING_CLICKBAIT_ADD[token] = PendingClickbaitAdd(
        user_id=user_id,
        url=url,
        domain=domain,
        expires_monotonic=time.monotonic() + config.PENDING_OVERSIZE_TTL,
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Add to ClickBaitDeflate", callback_data=f"cbd:y:{token}"
                ),
                InlineKeyboardButton("No", callback_data=f"cbd:n:{token}"),
            ]
        ]
    )
    return token, kb


def _pending_clickbait_add_get(token: str) -> PendingClickbaitAdd | None:
    pending = PENDING_CLICKBAIT_ADD.get(token)
    if pending is None:
        return None
    if time.monotonic() > pending.expires_monotonic:
        PENDING_CLICKBAIT_ADD.pop(token, None)
        return None
    return pending


def _pending_clickbait_add_remove(token: str) -> None:
    PENDING_CLICKBAIT_ADD.pop(token, None)


def _pending_put(user_id: int, url: str) -> tuple[str, InlineKeyboardMarkup]:
    token = secrets.token_hex(8)
    PENDING_OVERSIZE[token] = PendingOversize(
        user_id=user_id,
        url=url,
        expires_monotonic=time.monotonic() + config.PENDING_OVERSIZE_TTL,
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Proceed", callback_data=f"p:{token}"),
                InlineKeyboardButton("Cancel", callback_data=f"x:{token}"),
            ]
        ]
    )
    return token, kb


def _purge_expired_pending() -> None:
    now = time.monotonic()
    dead = [k for k, v in PENDING_OVERSIZE.items() if now > v.expires_monotonic]
    for k in dead:
        del PENDING_OVERSIZE[k]
    dead_d = [k for k, v in PENDING_DOMAIN_ADD.items() if now > v.expires_monotonic]
    for k in dead_d:
        del PENDING_DOMAIN_ADD[k]
    dead_cbd = [k for k, v in PENDING_CLICKBAIT_ADD.items() if now > v.expires_monotonic]
    for k in dead_cbd:
        del PENDING_CLICKBAIT_ADD[k]
    dead_b = [k for k, v in PENDING_DOMAIN_BAD.items() if now > v.expires_monotonic]
    for k in dead_b:
        del PENDING_DOMAIN_BAD[k]
    dead_p = [k for k, v in PENDING_PRONUNCIATION.items() if now > v.expires_monotonic]
    for k in dead_p:
        del PENDING_PRONUNCIATION[k]
    expired_users = [uid for uid, v in PENDING_WORD_FIX.items() if now > v.expires_monotonic]
    for uid in expired_users:
        del PENDING_WORD_FIX[uid]
    expired_speak = [uid for uid, v in PENDING_SPEAK_PHRASE.items() if now > v.expires_monotonic]
    for uid in expired_speak:
        del PENDING_SPEAK_PHRASE[uid]
    dead_ra = [k for k, v in PENDING_RULE_ACTION.items() if now > v.expires_monotonic]
    for k in dead_ra:
        del PENDING_RULE_ACTION[k]
    dead_fs = [k for k, v in PENDING_FIND_SESSION.items() if now > v.expires_monotonic]
    for k in dead_fs:
        del PENDING_FIND_SESSION[k]
    dead_w = [k for k, v in PENDING_WATCH_POST.items() if now > v.expires_monotonic]
    for k in dead_w:
        del PENDING_WATCH_POST[k]
    expired_elim = [
        uid for uid, v in PENDING_ELIMINATE_PHRASE.items() if now > v.expires_monotonic
    ]
    for uid in expired_elim:
        del PENDING_ELIMINATE_PHRASE[uid]
    dead_ed = [k for k, v in PENDING_ELIMINATE_DELETE.items() if now > v.expires_monotonic]
    for k in dead_ed:
        del PENDING_ELIMINATE_DELETE[k]
    expired_cmd = [uid for uid, v in PENDING_COMMAND.items() if now > v.expires_monotonic]
    for uid in expired_cmd:
        del PENDING_COMMAND[uid]
    expired_rc = [uid for uid, v in PENDING_RESEARCH_CHAT.items() if now > v.expires_monotonic]
    for uid in expired_rc:
        del PENDING_RESEARCH_CHAT[uid]
    for pending_map in (PENDING_SOMETHING_WRONG, PENDING_FIXAWORD_ADD):
        for k in [k for k, v in pending_map.items() if now > v.expires_monotonic]:
            del pending_map[k]


def _pending_rule_action_put(user_id: int, from_text: str, to_text: str) -> str:
    token = secrets.token_hex(6)
    PENDING_RULE_ACTION[token] = PendingRuleAction(
        user_id=user_id,
        from_text=from_text,
        to_text=to_text,
        expires_monotonic=time.monotonic() + config.PENDING_OVERSIZE_TTL,
    )
    return token


def _pending_rule_action_get(token: str) -> PendingRuleAction | None:
    p = PENDING_RULE_ACTION.get(token)
    if p is None:
        return None
    if time.monotonic() > p.expires_monotonic:
        del PENDING_RULE_ACTION[token]
        return None
    return p


def _pending_find_session_put(user_id: int, matches: list[tuple[str, str]]) -> str:
    token = secrets.token_hex(6)
    PENDING_FIND_SESSION[token] = PendingFindSession(
        user_id=user_id,
        matches=matches,
        expires_monotonic=time.monotonic() + config.PENDING_OVERSIZE_TTL,
    )
    return token


def _pending_find_session_get(token: str) -> PendingFindSession | None:
    p = PENDING_FIND_SESSION.get(token)
    if p is None:
        return None
    if time.monotonic() > p.expires_monotonic:
        del PENDING_FIND_SESSION[token]
        return None
    return p


_WATCH_PENDING_TTL = 12 * 3600


def _pending_watch_post_put(
    user_id: int, domain: str, posts: list[CandidatePost]
) -> str:
    token = secrets.token_hex(6)
    PENDING_WATCH_POST[token] = PendingWatchPost(
        user_id=user_id,
        domain=domain,
        posts=list(posts),
        expires_monotonic=time.monotonic() + _WATCH_PENDING_TTL,
    )
    return token


def _pending_watch_post_get(token: str) -> PendingWatchPost | None:
    p = PENDING_WATCH_POST.get(token)
    if p is None:
        return None
    if time.monotonic() > p.expires_monotonic:
        del PENDING_WATCH_POST[token]
        return None
    return p


def _pending_eliminate_phrase_put(
    user_id: int,
    *,
    domain: str | None = None,
    step: str = "awaiting_website",
) -> None:
    PENDING_ELIMINATE_PHRASE[user_id] = PendingEliminatePhrase(
        user_id=user_id,
        domain=domain,
        step=step,
        expires_monotonic=time.monotonic() + config.PENDING_OVERSIZE_TTL,
    )


def _pending_eliminate_phrase_get(user_id: int) -> PendingEliminatePhrase | None:
    pending = PENDING_ELIMINATE_PHRASE.get(user_id)
    if pending is None:
        return None
    if time.monotonic() > pending.expires_monotonic:
        del PENDING_ELIMINATE_PHRASE[user_id]
        return None
    return pending


def _pending_eliminate_phrase_clear(user_id: int) -> None:
    PENDING_ELIMINATE_PHRASE.pop(user_id, None)


def _pending_command_put(
    user_id: int,
    command: str,
    *,
    step: str,
    data: dict | None = None,
) -> None:
    PENDING_COMMAND[user_id] = PendingCommand(
        user_id=user_id,
        command=command,
        step=step,
        data=dict(data or {}),
        expires_monotonic=time.monotonic() + _COMMAND_PENDING_TTL,
    )


def _pending_command_get(user_id: int) -> PendingCommand | None:
    pending = PENDING_COMMAND.get(user_id)
    if pending is None:
        return None
    if time.monotonic() > pending.expires_monotonic:
        del PENDING_COMMAND[user_id]
        return None
    return pending


def _pending_command_clear(user_id: int) -> None:
    PENDING_COMMAND.pop(user_id, None)


def _research_chat_put(
    user_id: int,
    *,
    topic: str,
    headline: str,
    article_body: str,
    source_titles: list[str],
    source_urls: list[str],
) -> None:
    PENDING_RESEARCH_CHAT[user_id] = PendingResearchChat(
        user_id=user_id,
        topic=topic,
        headline=headline,
        article_body=article_body,
        source_titles=list(source_titles),
        source_urls=list(source_urls),
        expires_monotonic=time.monotonic() + _RESEARCH_CHAT_TTL,
    )


def _pending_research_chat_get(user_id: int) -> PendingResearchChat | None:
    pending = PENDING_RESEARCH_CHAT.get(user_id)
    if pending is None:
        return None
    if time.monotonic() > pending.expires_monotonic:
        del PENDING_RESEARCH_CHAT[user_id]
        return None
    return pending


def _pending_research_chat_clear(user_id: int) -> None:
    PENDING_RESEARCH_CHAT.pop(user_id, None)


def _research_article_count_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("10", callback_data="rc:10"),
                InlineKeyboardButton("25", callback_data="rc:25"),
                InlineKeyboardButton("50", callback_data="rc:50"),
            ]
        ]
    )


def _research_length_keyboard() -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(label, callback_data=f"rl:{key}")
        for key, (label, _) in RESEARCH_LENGTH_PRESETS.items()
    ]
    return InlineKeyboardMarkup(_two_column_rows(buttons))


def _watch_interval_keyboard(*, prefix: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        _two_column_rows(
            [
                InlineKeyboardButton("15 min", callback_data=f"{prefix}:15"),
                InlineKeyboardButton("30 min", callback_data=f"{prefix}:30"),
                InlineKeyboardButton("60 min", callback_data=f"{prefix}:60"),
                InlineKeyboardButton("120 min", callback_data=f"{prefix}:120"),
                InlineKeyboardButton(
                    f"Default ({_watch_interval_default()} min)",
                    callback_data=f"{prefix}:default",
                ),
            ]
        )
    )


def _pending_eliminate_delete_put(user_id: int, domain: str, phrase: str) -> str:
    token = secrets.token_hex(6)
    PENDING_ELIMINATE_DELETE[token] = PendingEliminateDelete(
        user_id=user_id,
        domain=domain,
        phrase=phrase,
        expires_monotonic=time.monotonic() + config.PENDING_OVERSIZE_TTL,
    )
    return token


def _pending_eliminate_delete_get(token: str) -> PendingEliminateDelete | None:
    p = PENDING_ELIMINATE_DELETE.get(token)
    if p is None:
        return None
    if time.monotonic() > p.expires_monotonic:
        del PENDING_ELIMINATE_DELETE[token]
        return None
    return p


def _pending_pronunciation_put(
    user_id: int,
    from_text: str,
    to_text: str,
    *,
    chat_id: int,
    message_id: int,
    batch_id: str,
) -> str:
    token = secrets.token_urlsafe(8)
    PENDING_PRONUNCIATION[token] = PendingPronunciation(
        user_id=user_id,
        from_text=from_text,
        to_text=to_text,
        expires_monotonic=time.monotonic() + config.PENDING_OVERSIZE_TTL,
        chat_id=chat_id,
        message_id=message_id,
        batch_id=batch_id,
    )
    return token


def _pending_pronunciation_get(token: str) -> PendingPronunciation | None:
    p = PENDING_PRONUNCIATION.get(token)
    if p is None:
        return None
    if time.monotonic() > p.expires_monotonic:
        del PENDING_PRONUNCIATION[token]
        return None
    return p


def _pending_pronunciation_remove(token: str) -> None:
    PENDING_PRONUNCIATION.pop(token, None)


def _clear_user_interactive_state(user_id: int) -> None:
    """Drop word-fix / speak-phrase / pronunciation sample sessions."""
    PENDING_WORD_FIX.pop(user_id, None)
    PENDING_SPEAK_PHRASE.pop(user_id, None)
    PENDING_ELIMINATE_PHRASE.pop(user_id, None)
    _pending_command_clear(user_id)
    _pending_research_chat_clear(user_id)
    batch_ids = {p.batch_id for p in PENDING_PRONUNCIATION.values() if p.user_id == user_id}
    for token in [t for t, p in PENDING_PRONUNCIATION.items() if p.user_id == user_id]:
        _pending_pronunciation_remove(token)
    for batch_id in batch_ids:
        PRONUNCIATION_BATCHES.pop(batch_id, None)


async def _delete_other_pronunciation_samples(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    batch_id: str,
    keep_token: str,
) -> None:
    entries = PRONUNCIATION_BATCHES.pop(batch_id, [])
    for token, chat_id, message_id in entries:
        if token == keep_token:
            continue
        _pending_pronunciation_remove(token)
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
        except TelegramError:
            pass


def _pending_word_fix_put(
    user_id: int,
    article_title: str | None,
    article_text: str | None,
    *,
    from_text: str | None = None,
    tried_spellings: list[str] | None = None,
    step: str = "awaiting_word",
) -> None:
    existing = PENDING_WORD_FIX.get(user_id)
    PENDING_WORD_FIX[user_id] = PendingWordFix(
        user_id=user_id,
        article_title=article_title,
        article_text=article_text,
        from_text=from_text,
        tried_spellings=(
            list(tried_spellings)
            if tried_spellings is not None
            else (list(existing.tried_spellings) if existing else [])
        ),
        step=step,
        expires_monotonic=time.monotonic() + config.PENDING_OVERSIZE_TTL,
    )


def _pending_word_fix_get(user_id: int) -> PendingWordFix | None:
    pending = PENDING_WORD_FIX.get(user_id)
    if pending is None:
        return None
    if time.monotonic() > pending.expires_monotonic:
        del PENDING_WORD_FIX[user_id]
        return None
    return pending


def _pending_word_fix_clear(user_id: int) -> None:
    PENDING_WORD_FIX.pop(user_id, None)


def _pending_word_fix_pop(user_id: int) -> PendingWordFix | None:
    pending = _pending_word_fix_get(user_id)
    if pending is not None:
        del PENDING_WORD_FIX[user_id]
    return pending


def _pending_speak_phrase_put(user_id: int) -> None:
    PENDING_SPEAK_PHRASE[user_id] = PendingSpeakPhrase(
        user_id=user_id,
        expires_monotonic=time.monotonic() + config.PENDING_OVERSIZE_TTL,
    )


def _pending_speak_phrase_get(user_id: int) -> PendingSpeakPhrase | None:
    pending = PENDING_SPEAK_PHRASE.get(user_id)
    if pending is None:
        return None
    if time.monotonic() > pending.expires_monotonic:
        del PENDING_SPEAK_PHRASE[user_id]
        return None
    return pending


def _pending_speak_phrase_clear(user_id: int) -> None:
    PENDING_SPEAK_PHRASE.pop(user_id, None)


def _article_context_snippet(title: str | None, text: str, word: str) -> str:
    """Short context for Ollama disambiguation."""
    parts: list[str] = []
    if title:
        parts.append(f"Title: {title}")
    needle = word.casefold()
    for para in re.split(r"\n\s*\n+", text):
        if needle in para.casefold():
            parts.append(para.strip()[:500])
            break
    else:
        parts.append(text.strip()[:400])
    return "\n".join(parts)


def _pending_get(token: str) -> PendingOversize | None:
    p = PENDING_OVERSIZE.get(token)
    if p is None:
        return None
    if time.monotonic() > p.expires_monotonic:
        del PENDING_OVERSIZE[token]
        return None
    return p


def _pending_remove(token: str) -> None:
    PENDING_OVERSIZE.pop(token, None)


def _pending_domain_get(token: str) -> PendingDomainAdd | None:
    p = PENDING_DOMAIN_ADD.get(token)
    if p is None:
        return None
    if time.monotonic() > p.expires_monotonic:
        del PENDING_DOMAIN_ADD[token]
        return None
    return p


def _pending_domain_remove(token: str) -> None:
    PENDING_DOMAIN_ADD.pop(token, None)


def _pending_domain_bad_put(user_id: int, domain: str, url: str) -> tuple[str, InlineKeyboardMarkup]:
    token = secrets.token_hex(8)
    PENDING_DOMAIN_BAD[token] = PendingDomainBad(
        user_id=user_id,
        domain=domain,
        url=url,
        expires_monotonic=time.monotonic() + config.PENDING_OVERSIZE_TTL,
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Block website", callback_data=f"b:{token}"),
                InlineKeyboardButton("Keep on list", callback_data=f"k:{token}"),
            ]
        ]
    )
    return token, kb


def _pending_domain_bad_get(token: str) -> PendingDomainBad | None:
    p = PENDING_DOMAIN_BAD.get(token)
    if p is None:
        return None
    if time.monotonic() > p.expires_monotonic:
        del PENDING_DOMAIN_BAD[token]
        return None
    return p


def _pending_domain_bad_remove(token: str) -> None:
    PENDING_DOMAIN_BAD.pop(token, None)


def _flag_domain_for_url(url: str) -> str:
    """Registrable domain for a URL, falling back to its hostname."""
    return registrable_domain_from_url(url) or (urlparse(url).hostname or "").lower()


def _pending_something_wrong_put(
    user_id: int,
    url: str,
    *,
    block_token: str | None = None,
    speak_only: bool = False,
    generating: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    """Register a URL for the "Something wrong?" menu; return (token, article keyboard)."""
    token = secrets.token_hex(8)
    # The back button restores whichever keyboard the button was shown on.
    kb = _article_actions_keyboard(
        block_token=block_token,
        wrong_token=token,
        speak_only=speak_only,
        generating=generating,
    )
    PENDING_SOMETHING_WRONG[token] = PendingSomethingWrong(
        user_id=user_id,
        url=url,
        domain=_flag_domain_for_url(url),
        back_markup=kb,
        expires_monotonic=time.monotonic() + config.LAST_ARTICLE_TTL_SECONDS,
    )
    return token, kb


def _something_wrong_only_keyboard(user_id: int, url: str) -> InlineKeyboardMarkup:
    """Keyboard for fetch error replies: Retry via Chrome + Something wrong?"""
    token = secrets.token_hex(8)
    kb = InlineKeyboardMarkup(
        _two_column_rows(
            [
                InlineKeyboardButton(
                    "Retry via Chrome", callback_data=_CALLBACK_RETRY_CHROME
                ),
                InlineKeyboardButton("Something wrong?", callback_data=f"sw:{token}"),
            ]
        )
    )
    PENDING_SOMETHING_WRONG[token] = PendingSomethingWrong(
        user_id=user_id,
        url=url,
        domain=_flag_domain_for_url(url),
        back_markup=kb,
        expires_monotonic=time.monotonic() + config.LAST_ARTICLE_TTL_SECONDS,
    )
    return kb


def _error_markup(update: Update, url: str) -> InlineKeyboardMarkup | None:
    if not update.effective_user or not url:
        return None
    return _something_wrong_only_keyboard(update.effective_user.id, url)


def _load_last_blocked_disk(user_id: int) -> dict[str, str | None]:
    path = config.LAST_BLOCKED_FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    users = data.get("users", data) if isinstance(data, dict) else {}
    if not isinstance(users, dict):
        return {}
    entry = users.get(str(user_id))
    return entry if isinstance(entry, dict) else {}


def _save_last_blocked_disk(user_id: int, url: str, domain: str | None) -> None:
    path = config.LAST_BLOCKED_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict = {"users": {}}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("users"), dict):
                payload = raw
        except (OSError, json.JSONDecodeError):
            payload = {"users": {}}
    payload.setdefault("users", {})[str(user_id)] = {
        "url": url,
        "domain": domain,
    }
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _remember_last_blocked(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    url: str,
    domain: str | None,
    user_id: int | None = None,
) -> None:
    """Store last antibot-blocked URL for /fix_403 and Retry via Chrome."""
    d = domain or registrable_domain_from_url(url)
    context.user_data["last_403"] = {
        "url": url,
        "domain": d,
    }
    if user_id is not None:
        try:
            _save_last_blocked_disk(user_id, url, d)
        except OSError:
            logger.debug("could not persist last blocked URL", exc_info=True)


def _recall_last_blocked(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> dict:
    pending = context.user_data.get("last_403") or {}
    if pending.get("url"):
        return pending
    disk = _load_last_blocked_disk(user_id)
    if disk.get("url"):
        context.user_data["last_403"] = {
            "url": disk.get("url"),
            "domain": disk.get("domain"),
        }
        return context.user_data["last_403"]
    return {}


async def _offer_mark_domain_bad(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    domain: str,
    url: str,
    reason: str,
) -> None:
    if not update.effective_user:
        return
    _, kb = _pending_domain_bad_put(update.effective_user.id, domain, url)
    await _reply_on_chat(
        update,
        context,
        f"{reason}\n\n"
        f"Can't get a usable article from {domain}?\n"
        "Block website adds it to domains_bad.json and removes it from the approved list.",
        reply_markup=kb,
    )


def _format_size(num: int) -> str:
    if num >= 1024 * 1024:
        return f"{num / (1024 * 1024):.2f} MB"
    if num >= 1024:
        return f"{num / 1024:.1f} KB"
    return f"{num} bytes"


async def _process_fetched_html(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    html_bytes: bytes,
    final_url: str,
    content_type: str | None,
    *,
    domain_trial: str | None = None,
) -> None:
    chat_id = update.effective_chat.id
    if content_type and "html" not in content_type.lower() and "xml" not in content_type.lower():
        await context.bot.send_message(
            chat_id,
            "Warning: response may not be HTML; extraction might be poor.",
        )
    try:
        article = extract_article(html_bytes, final_url)
        article = await recover_extracted_article(html_bytes, final_url, article)
    except Exception as e:
        logger.exception("extract failed")
        await context.bot.send_message(
            chat_id,
            f"Could not extract article text: {e}",
            reply_markup=_error_markup(update, final_url),
        )
        if domain_trial:
            await _offer_mark_domain_bad(
                update,
                context,
                domain=domain_trial,
                url=final_url,
                reason=f"Could not extract article text: {e}",
            )
        return

    if not article.text.strip():
        await context.bot.send_message(
            chat_id,
            "No article body found in the HTML (paywall, JS-only page, or unsupported layout).",
            reply_markup=_error_markup(update, final_url),
        )
        if domain_trial:
            await _offer_mark_domain_bad(
                update,
                context,
                domain=domain_trial,
                url=final_url,
                reason="No article body found in the HTML.",
            )
        return

    header_parts = [f"URL: {final_url}"]
    if article.title:
        header_parts.append(f"Title: {article.title}")
    if article.author:
        header_parts.append(f"Author: {article.author}")
    if article.date:
        header_parts.append(f"Date: {article.date}")
    await context.bot.send_message(chat_id, "\n".join(header_parts))

    speak_only = False
    if update.effective_user:
        speak_only = load_user_settings(
            config.USER_SETTINGS_FILE, update.effective_user.id
        ).speak_only

    if not speak_only:
        for msg in _format_article_chunks(
            format_paragraphs_for_telegram(article.text),
            config.TELEGRAM_CHUNK_CHARS,
        ):
            try:
                await context.bot.send_message(chat_id, msg, parse_mode="HTML")
            except TelegramError:
                await context.bot.send_message(chat_id, msg)

    if update.effective_user:
        save_last_article(
            config.ARTICLE_CACHE_DIR,
            update.effective_user.id,
            final_url,
            article.title,
            article.text,
        )

    if not speak_only and config.CAPTURE_ARTICLE_IMAGES and article.images:
        for idx, image in enumerate(article.images, start=1):
            # Telegram photo captions are limited to 1024 chars.
            base_caption = image.caption or f"Image {idx}"
            caption = base_caption[:1024]
            try:
                await context.bot.send_photo(chat_id, photo=image.url, caption=caption)
            except TelegramError:
                # If Telegram cannot fetch the image URL, send a fallback text line.
                await context.bot.send_message(chat_id, f"{caption}\n{image.url}")

    if update.effective_user:
        block_token: str | None = None
        if domain_trial:
            block_token, _ = _pending_domain_bad_put(
                update.effective_user.id,
                domain_trial,
                final_url,
            )
        _, actions_kb = _pending_something_wrong_put(
            update.effective_user.id,
            final_url,
            block_token=block_token,
            speak_only=speak_only,
            generating=speak_only,
        )
        next_msg = (
            "Speak-only is on — sending audio next."
            if speak_only
            else "What would you like to do next?"
        )
        actions_msg = await context.bot.send_message(
            chat_id,
            next_msg,
            reply_markup=actions_kb,
        )
        _remember_article_action_message(update.effective_user.id, actions_msg)
        if speak_only:
            _schedule_speak(update, context)


async def _start_eliminate_phrase_prompt(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    chat_id: int,
) -> None:
    """Prompt for a phrase to strip, using the last article's site when known."""
    domain: str | None = None
    cached = load_last_article(
        config.ARTICLE_CACHE_DIR,
        user_id,
        ttl_seconds=config.LAST_ARTICLE_TTL_SECONDS,
    )
    if cached and cached.url:
        domain = normalize_site_key(cached.url)
        if domain and not is_valid_registrable_domain(domain):
            domain = None

    if domain:
        _pending_eliminate_phrase_put(
            user_id, domain=domain, step="awaiting_phrase"
        )
        await context.bot.send_message(
            chat_id,
            f"What phrase should I strip from {domain} articles?\n\n"
            "Example: CLICK HERE TO DOWNLOAD THE FOX NEWS APP\n\n"
            "Send /nevermind to cancel.",
        )
        return

    _pending_eliminate_phrase_put(
        user_id, domain=None, step="awaiting_website"
    )
    await context.bot.send_message(
        chat_id,
        "What website should this phrase be removed from?\n\n"
        "Example: foxnews.com\n\n"
        "Send /nevermind to cancel.",
    )


async def _start_word_fix_prompt(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    chat_id: int,
    brief: bool = False,
    article: tuple[str | None, str] | None = None,
) -> None:
    """Start fix-a-word. `article` is (title, text); default is the last cached article."""
    if article is not None:
        title, text = article
    else:
        cached = load_last_article(
            config.ARTICLE_CACHE_DIR,
            user_id,
            ttl_seconds=config.LAST_ARTICLE_TTL_SECONDS,
        )
        title, text = (cached.title, cached.text) if cached else (None, None)
    _pending_word_fix_put(user_id, title, text)
    if brief:
        await context.bot.send_message(
            chat_id,
            "Which word or phrase sounds wrong in that clip?",
        )
    else:
        await context.bot.send_message(chat_id, WORD_FIX_HELP)
        await context.bot.send_message(
            chat_id,
            "Reply with the word or short phrase that sounds wrong in the audio.",
        )


async def cmd_fixaword(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    chat_id = update.effective_chat.id if update.effective_chat else None
    if chat_id is None:
        return
    await _start_word_fix_prompt(
        context,
        user_id=update.effective_user.id,
        chat_id=chat_id,
    )


async def _prompt_research_topic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id if update.effective_user else 0
    _pending_command_put(user_id, "research", step="awaiting_topic")
    await _reply_on_chat(
        update,
        context,
        "What do you want to research?\n\n"
        "You can send a topic phrase or a Google News Full Coverage link.\n"
        "Send /nevermind to cancel.",
    )


async def _prompt_research_article_count(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, query: str
) -> None:
    user_id = update.effective_user.id if update.effective_user else 0
    _pending_command_put(
        user_id,
        "research",
        step="awaiting_article_count",
        data={"query": query},
    )
    preview = query if len(query) <= 120 else query[:117] + "…"
    await _reply_on_chat(
        update,
        context,
        f"Researching: {preview}\n\nHow many source articles should I read?",
        reply_markup=_research_article_count_keyboard(),
    )


async def _prompt_research_length(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, query: str, max_articles: int
) -> None:
    user_id = update.effective_user.id if update.effective_user else 0
    _pending_command_put(
        user_id,
        "research",
        step="awaiting_length",
        data={"query": query, "max_articles": max_articles},
    )
    await _reply_on_chat(
        update,
        context,
        f"Reading up to {max_articles} articles.\n\n"
        "How long should the finished article be?",
        reply_markup=_research_length_keyboard(),
    )


async def cmd_research(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized to use this bot.")
        return
    args = context.args or []
    query = " ".join(args).strip()
    if not query:
        await _prompt_research_topic(update, context)
        return
    await _prompt_research_article_count(update, context, query=query)


def _schedule_research(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    query: str,
    *,
    options: ResearchOptions | None = None,
) -> None:
    task = asyncio.create_task(
        _run_research(update, context, query, options=options),
        name="deep-research",
    )
    tasks: set[asyncio.Task] = context.application.bot_data.setdefault("research_tasks", set())
    tasks.add(task)

    def _done(t: asyncio.Task) -> None:
        tasks.discard(t)
        if not t.cancelled():
            exc = t.exception()
            if exc is not None:
                logger.error("Background research task failed: %s", exc, exc_info=exc)

    task.add_done_callback(_done)


async def _deliver_research_outcome(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    display_text: str,
    warning: str | None,
) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if chat_id is None:
        return

    article_part, sources_part = split_research_display(display_text)
    header_lines: list[str] = []
    body_lines: list[str] = []
    for line in article_part.splitlines():
        if line.startswith(("Research topic:", "Headline:")):
            header_lines.append(line)
        elif line.strip() or body_lines:
            body_lines.append(line)
    header = "\n".join(header_lines).strip()
    body = "\n".join(body_lines).strip()

    speak_only = False
    if update.effective_user:
        speak_only = load_user_settings(
            config.USER_SETTINGS_FILE, update.effective_user.id
        ).speak_only

    if header:
        await context.bot.send_message(chat_id, header)
    if body and not speak_only:
        for msg in _format_article_chunks(
            format_paragraphs_for_telegram(body),
            config.TELEGRAM_CHUNK_CHARS,
        ):
            try:
                await context.bot.send_message(chat_id, msg, parse_mode="HTML")
            except TelegramError:
                await context.bot.send_message(chat_id, msg)
    if sources_part and not speak_only:
        for msg in _format_article_chunks(sources_part, config.TELEGRAM_CHUNK_CHARS):
            try:
                await context.bot.send_message(chat_id, msg, parse_mode="HTML")
            except TelegramError:
                await context.bot.send_message(chat_id, msg)

    if warning:
        await context.bot.send_message(chat_id, warning)

    ready_msg = (
        "Speak-only is on — sending research audio next.\n"
        "Ask me follow-up questions about this article in plain text, "
        "or send /nevermind when you're done."
        if speak_only
        else (
            "Research article ready. Tap Speak to me for audio (Deep research outro).\n"
            "Ask me follow-up questions about this article in plain text, "
            "or send /nevermind when you're done."
        )
    )
    actions_msg = await context.bot.send_message(
        chat_id,
        ready_msg,
        reply_markup=_article_actions_keyboard(
            speak_only=speak_only,
            generating=speak_only,
        ),
    )
    if update.effective_user:
        _remember_article_action_message(update.effective_user.id, actions_msg)
    if speak_only:
        _schedule_speak(update, context)


async def _run_research(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    query: str,
    *,
    options: ResearchOptions | None = None,
) -> None:
    if not update.effective_user:
        return
    chat_id = _action_chat_id(update)
    if chat_id is None:
        return

    user_id = update.effective_user.id
    _pending_word_fix_clear(user_id)
    _pending_speak_phrase_clear(user_id)
    _pending_eliminate_phrase_clear(user_id)
    _pending_command_clear(user_id)
    _pending_research_chat_clear(user_id)

    status_message: Message | None = None
    try:
        status_message = await context.bot.send_message(chat_id, "Starting deep research…")
    except TelegramError:
        status_message = None
    loop = asyncio.get_running_loop()

    def on_progress(msg: str) -> None:
        if status_message is None:
            return

        async def edit_status() -> None:
            try:
                await status_message.edit_text(msg)
            except TelegramError:
                pass

        asyncio.run_coroutine_threadsafe(edit_status(), loop)

    try:
        outcome = await asyncio.to_thread(
            deep_research,
            query,
            user_id=user_id,
            on_progress=on_progress,
            options=options,
        )
    except Exception as exc:
        logger.exception("deep research failed")
        await context.bot.send_message(chat_id, f"Research failed: {exc}")
        return

    if outcome.kind != "ok" or not outcome.article:
        await context.bot.send_message(chat_id, outcome.error or "Research failed.")
        return

    headline = outcome.article.title or "Research"
    body = outcome.article.text or ""
    _research_chat_put(
        user_id,
        topic=query,
        headline=headline,
        article_body=body,
        source_titles=list(outcome.source_titles),
        source_urls=list(outcome.source_urls),
    )

    if status_message is not None:
        try:
            await status_message.delete()
        except TelegramError:
            pass

    await _deliver_research_outcome(
        update,
        context,
        display_text=outcome.article.display_text,
        warning=outcome.warning,
    )


async def cmd_speak(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Speak a single test phrase with current pronunciation rules."""
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    if not config.TTS_ENABLED:
        await update.message.reply_text("Text-to-speech is disabled on this bot.")
        return

    args = context.args or []
    if not args:
        _pending_command_put(update.effective_user.id, "speak", step="awaiting_phrase")
        await update.message.reply_text(
            "What phrase should I speak?\n\n"
            "Example: The train arrives at 5 a.m.\n\n"
            "Send /nevermind to cancel."
        )
        return

    phrase = " ".join(args).strip()
    await _run_speak_phrase(update, context, phrase)


async def cmd_nevermind(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cancel word-fix / speak-phrase sessions and return to waiting for a URL."""
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    user_id = update.effective_user.id
    had_word_fix = user_id in PENDING_WORD_FIX
    had_speak = user_id in PENDING_SPEAK_PHRASE
    had_elim = user_id in PENDING_ELIMINATE_PHRASE
    had_samples = any(p.user_id == user_id for p in PENDING_PRONUNCIATION.values())
    had_command = user_id in PENDING_COMMAND
    had_research_chat = user_id in PENDING_RESEARCH_CHAT
    _clear_user_interactive_state(user_id)
    if not (
        had_word_fix
        or had_speak
        or had_samples
        or had_elim
        or had_command
        or had_research_chat
    ):
        await update.message.reply_text(
            "Nothing to cancel. Send me a news article URL when you're ready."
        )
        return
    await update.message.reply_text(
        "Okay — cancelled. Send me a news article URL when you're ready."
    )


async def cmd_nerdstats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    stats = load_nerd_stats(config.NERD_STATS_FILE)
    await update.message.reply_text(format_nerdstats_report(stats))


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    settings = load_user_settings(
        config.USER_SETTINGS_FILE, update.effective_user.id
    )
    await update.message.reply_text(
        format_settings_text(settings),
        reply_markup=_settings_keyboard(settings),
    )


async def on_settings_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not update.effective_user:
        return
    if not _allowed_user(update.effective_user.id):
        await query.answer("Not authorized.", show_alert=True)
        return
    data = query.data or ""
    key_map = {
        "ns:flash": "show_nerd_flash",
        "ns:eta": "show_tts_eta",
        "ns:speak": "speak_only",
    }
    setting_key = key_map.get(data)
    if not setting_key:
        await query.answer()
        return
    try:
        settings = toggle_user_setting(
            config.USER_SETTINGS_FILE,
            update.effective_user.id,
            setting_key,
        )
    except ValueError:
        await query.answer("Unknown setting.", show_alert=True)
        return
    await query.answer("Updated.")
    try:
        await query.edit_message_text(
            format_settings_text(settings),
            reply_markup=_settings_keyboard(settings),
        )
    except TelegramError:
        await context.bot.send_message(
            update.effective_user.id,
            format_settings_text(settings),
            reply_markup=_settings_keyboard(settings),
        )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized to use this bot.")
        return
    domain_note = (
        "If the site is not on your list yet, I will ask whether to add its domain.\n\n"
        if config.ASK_ADD_DOMAIN
        else "Unknown sites are added to your approved list automatically.\n\n"
    )
    await update.message.reply_text(
        "Send me a message containing a news article URL (HTTPS, approved domain). "
        "I will fetch and return readable text.\n\n"
        + domain_note
        + "After each article you can tap Speak to me, Save to disk, "
        "or Eliminate phrase (or type the speak/save phrases).\n"
        "Deep research: /research — I'll ask for a topic, article count, and length\n"
        "  or send a Google News Full Coverage link\n"
        "After a research article, ask follow-up questions in plain text.\n"
        "ClickBaitDeflate: /clickbaitdeflate <url> — meat-only brief via local AI\n"
        "  Pasting a URL from a listed clickbait site does the same automatically.\n"
        "  /list_clickbaitdeflate, /remove_clickbaitdeflate\n"
        "After audio is ready, tap Fix a word or send /fixaword to tune pronunciation.\n"
        "While audio is generating, tap Read article to get the article text.\n"
        "With Speak only on, tap Read article during or after the audio to see the skipped text.\n"
        "Tap Add article to Fix a Word list to save the article + audio for later; "
        "get them back with /fixaword_list.\n"
        "Tap Something wrong? under an article to add the site to the bad domains "
        "or Find Workarounds list (/list_workarounds).\n\n"
        "Commands: /list_domains, /add_domain, /remove_domain, /list_bad_domains, "
        "/override_bad_domain, /fix_403\n"
        "TTS: /speak — test a phrase, then fix-a-word; /fixaword — fix pronunciation in last audio\n"
        "     /pronounce — preview pronunciation samples for a word\n"
        "     /find_pronunciation <word> — find saved rules; pronounce or delete\n"
        "     /delete_pronunciation <from> — remove a rule from tts_replacements.json\n"
        "     /add_pronunciation <from> <to> — add a rule without audio preview\n"
        "     /nerdstats — TTS throughput averages (words/sec, chars/sec)\n"
        "     /settings — toggle nerd flash, TTS ETA, and speak-only\n"
        "     /nevermind — cancel fix-a-word or other in-progress prompts\n"
        "Filter: /eliminate_phrase — I'll ask for the website, then the phrase to strip\n"
        "        /list_eliminate_phrases [site], /remove_eliminate_phrase <site> <phrase>\n"
        "        /strip_rule — ad/disclaimer filters for watched blogs (italic + CSS)\n"
        "        /list_strip_rules, /remove_strip_rule\n"
        "Watch: /watch_add — I'll ask for the site (and check interval)\n"
        "       /watch_remove and /watch_interval work the same way\n"
        "       No automatic checks during do-not-disturb hours (default 12am–4am local)\n"
        "       /watch_list, /watch_check"
    )


async def cmd_list_domains(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    domains = sorted(load_domains(config.DOMAINS_FILE))
    if not domains:
        await update.message.reply_text("No approved domains configured.")
        return
    await update.message.reply_text("Approved domains:\n" + "\n".join(domains))


def _parse_pin_domain(args: list[str], *, usage_cmd: str) -> tuple[bool, str | None]:
    """
    If ADMIN_PIN is set: args should be [PIN, domain].
    Else: args should be [domain].
    Returns (ok, domain_or_error_message).
    """
    if config.ADMIN_PIN:
        if len(args) < 2:
            return False, f"Usage: {usage_cmd} <PIN> <domain>"
        pin, domain = args[0], args[1]
        if pin != config.ADMIN_PIN:
            return False, "Invalid PIN."
        return True, domain
    if len(args) < 1:
        return False, f"Usage: {usage_cmd} <domain>"
    return True, args[0]


async def cmd_add_domain(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    args = context.args or []
    ok, domain_or_err = _parse_pin_domain(args, usage_cmd="/add_domain")
    if not ok and not args:
        step = "awaiting_pin" if config.ADMIN_PIN else "awaiting_domain"
        _pending_command_put(update.effective_user.id, "add_domain", step=step)
        if config.ADMIN_PIN:
            await update.message.reply_text(
                "What is your admin PIN?\n\nSend /nevermind to cancel."
            )
        else:
            await update.message.reply_text(
                "Which domain should I add?\n\nSend /nevermind to cancel."
            )
        return
    if not ok:
        await update.message.reply_text(domain_or_err or "Bad request.")
        return
    domain = normalize_registrable_hint(domain_or_err or "")
    if not is_valid_registrable_domain(domain):
        await update.message.reply_text("Invalid domain.")
        return
    current = load_domains(config.DOMAINS_FILE)
    current.add(domain)
    save_domains(config.DOMAINS_FILE, current)
    await update.message.reply_text(f"Added domain: {domain}")


async def cmd_fix_403(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Record a 403-blocked domain and retry the last failed URL (or show usage)."""
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return

    args = context.args or []
    pending = _recall_last_blocked(context, update.effective_user.id)
    url: str | None = None
    domain: str | None = None

    if args:
        arg = args[0].strip()
        if arg.lower().startswith("http://") or arg.lower().startswith("https://"):
            url = arg
            domain = registrable_domain_from_url(url)
        else:
            domain = normalize_registrable_hint(arg)
    else:
        url = pending.get("url")
        domain = pending.get("domain")

    if not domain or not is_valid_registrable_domain(domain):
        _pending_command_put(
            update.effective_user.id, "fix_403", step="awaiting_domain"
        )
        hint = ""
        if pending.get("domain"):
            hint = (
                f"\n\nOr send /fix_403 right after a blocked article "
                f"(retries {pending['domain']})."
            )
        await update.message.reply_text(
            "Which domain should I record for 403 bypass?\n"
            "Example: politico.com"
            + hint
            + "\n\nSend /nevermind to cancel."
        )
        return

    from newscatcher.fallback_domains_store import record_fallback_domain

    record_fallback_domain(domain)
    await update.message.reply_text(
        f"Recorded {domain} for 403 bypass. "
        + ("Fetching article…" if url else "Send the article URL to fetch it.")
    )

    if url:
        await _deliver_user_url_fetch(
            update, context, url, offer_domain_prompt=False
        )


async def cmd_remove_domain(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    args = context.args or []
    ok, domain_or_err = _parse_pin_domain(args, usage_cmd="/remove_domain")
    if not ok and not args:
        step = "awaiting_pin" if config.ADMIN_PIN else "awaiting_domain"
        _pending_command_put(update.effective_user.id, "remove_domain", step=step)
        if config.ADMIN_PIN:
            await update.message.reply_text(
                "What is your admin PIN?\n\nSend /nevermind to cancel."
            )
        else:
            await update.message.reply_text(
                "Which domain should I remove?\n\nSend /nevermind to cancel."
            )
        return
    if not ok:
        await update.message.reply_text(domain_or_err or "Bad request.")
        return
    domain = normalize_registrable_hint(domain_or_err or "")
    current = load_domains(config.DOMAINS_FILE)
    if domain not in current:
        await update.message.reply_text("Domain not in list.")
        return
    current.discard(domain)
    save_domains(config.DOMAINS_FILE, current)
    await update.message.reply_text(f"Removed domain: {domain}")


async def cmd_list_bad_domains(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    domains = sorted(load_bad_domains(config.DOMAINS_BAD_FILE))
    if not domains:
        await update.message.reply_text("No bad domains recorded.")
        return
    await update.message.reply_text("Bad domains (extraction failed):\n" + "\n".join(domains))


async def cmd_remove_bad_domain(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return

    args = list(context.args or [])
    pending = context.user_data.get("last_bad_domain") or {}
    domain: str | None = None

    # Tapping /remove_bad_domain in a refusal message sends no args — use the
    # domain from the URL that was just blocked.
    if not args and pending.get("domain"):
        domain = normalize_registrable_hint(str(pending["domain"]))
    else:
        ok, domain_or_err = _parse_pin_domain(args, usage_cmd="/remove_bad_domain")
        if not ok:
            hint = ""
            if pending.get("domain"):
                hint = (
                    f"\n\nOr send /remove_bad_domain right after a blocked article "
                    f"(removes {pending['domain']})."
                )
            await update.message.reply_text((domain_or_err or "Bad request.") + hint)
            return
        domain = normalize_registrable_hint(domain_or_err or "")

    if not domain or not is_valid_registrable_domain(domain):
        _pending_command_put(
            update.effective_user.id, "remove_bad_domain", step="awaiting_domain"
        )
        hint = ""
        if pending.get("domain"):
            hint = (
                f"\n\nOr send /remove_bad_domain right after a blocked article "
                f"(removes {pending['domain']})."
            )
        await update.message.reply_text(
            "Which domain should I remove from the bad list?\n"
            "Example: phys.org"
            + hint
            + "\n\nSend /nevermind to cancel."
        )
        return

    bad = load_bad_domains(config.DOMAINS_BAD_FILE)
    if domain not in bad:
        await update.message.reply_text("Domain not on the bad list.")
        return
    bad.discard(domain)
    save_bad_domains(config.DOMAINS_BAD_FILE, bad)
    context.user_data.pop("last_bad_domain", None)
    await update.message.reply_text(
        f"Removed {domain} from the bad list. "
        "Use /add_domain if you want it on the approved list again."
    )


async def cmd_override_bad_domain(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Temporarily allow a bad-list domain for troubleshooting (does not edit domains_bad.json)."""
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return

    args = context.args or []
    pending = context.user_data.get("last_bad_domain") or {}
    url: str | None = None
    domain: str | None = None

    if args:
        arg = args[0].strip()
        if arg.lower().startswith("http://") or arg.lower().startswith("https://"):
            url = arg
            domain = registrable_domain_from_url(url)
        else:
            domain = normalize_registrable_hint(arg)
            if len(args) > 1:
                maybe_url = args[1].strip()
                if maybe_url.lower().startswith("http://") or maybe_url.lower().startswith(
                    "https://"
                ):
                    url = maybe_url
    else:
        url = pending.get("url")
        domain = pending.get("domain")

    if not domain or not is_valid_registrable_domain(domain):
        _pending_command_put(
            update.effective_user.id, "override_bad_domain", step="awaiting_domain"
        )
        hint = ""
        if pending.get("domain"):
            hint = (
                f"\n\nOr send /override_bad_domain right after a blocked article "
                f"(retries {pending['domain']})."
            )
        await update.message.reply_text(
            "Which bad-list domain should I temporarily override?\n"
            "Example: phys.org"
            + hint
            + "\n\nSend /nevermind to cancel."
        )
        return

    overrides: set[str] = context.user_data.setdefault("bad_domain_overrides", set())
    overrides.add(domain)

    await update.message.reply_text(
        f"Temporary override enabled for {domain} (this session only; "
        "domains_bad.json is unchanged). "
        + ("Fetching article…" if url else "Send the article URL to fetch it.")
    )

    if url:
        await _deliver_user_url_fetch(
            update,
            context,
            url,
            offer_domain_prompt=False,
            ignore_bad_domain=True,
        )


@asynccontextmanager
async def _slow_fetch_notice(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    domain: str | None,
):
    """Tell the user quickly when a fetch is slow, and record request-to-finish time."""
    chat_id = _action_chat_id(update)
    started = time.perf_counter()
    done = asyncio.Event()
    notice: Message | None = None

    async def _notify_if_slow() -> None:
        nonlocal notice
        eta = estimate_fetch_seconds(config.FETCH_TIMING_FILE, domain)
        known_slow = eta is not None and eta >= config.FETCH_KNOWN_SLOW_SECONDS
        if not known_slow:
            try:
                await asyncio.wait_for(
                    done.wait(),
                    timeout=max(0.1, config.FETCH_SLOW_NOTICE_SECONDS),
                )
                return
            except asyncio.TimeoutError:
                pass
        if done.is_set() or chat_id is None:
            return
        try:
            notice = await context.bot.send_message(
                chat_id,
                format_slow_fetch_notice(domain, eta),
            )
        except TelegramError:
            notice = None

    task = asyncio.create_task(_notify_if_slow())
    try:
        yield
    finally:
        done.set()
        try:
            await task
        except Exception:
            logger.debug("slow fetch notice task failed", exc_info=True)
        elapsed = time.perf_counter() - started
        try:
            record_fetch_seconds(config.FETCH_TIMING_FILE, domain, elapsed)
        except OSError:
            logger.debug("could not record fetch timing", exc_info=True)
        if notice is not None:
            try:
                await notice.delete()
            except TelegramError:
                pass


async def _reply_on_chat(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    em = update.effective_message
    chat = update.effective_chat
    if not chat:
        return
    if em:
        await em.reply_text(text, reply_markup=reply_markup)
    else:
        await context.bot.send_message(chat.id, text, reply_markup=reply_markup)


async def _deliver_clickbaitdeflate(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    url: str,
    *,
    offer_add_to_list: bool,
) -> None:
    """Fetch an article and send an Ollama ClickBaitDeflate brief."""
    _purge_expired_pending()
    client: httpx.AsyncClient = context.application.bot_data["http_client"]
    domains = set(load_domains(config.DOMAINS_FILE))
    bad_domains = load_bad_domains(config.DOMAINS_BAD_FILE)
    clickbait_domains = load_clickbait_domains(config.CLICKBAITDEFLATE_FILE)
    overrides: set[str] = context.user_data.get("bad_domain_overrides") or set()
    chat = update.effective_chat
    if not chat:
        return

    trial_domain = registrable_domain_from_url(url)
    host = (urlparse(url).hostname or "").lower()
    overridden = bool(
        (host and host_allowed(host, overrides))
        or (trial_domain and trial_domain in overrides)
    )
    if host and host_is_bad(host, bad_domains) and not overridden:
        label = trial_domain or host
        if update.effective_user:
            context.user_data["last_bad_domain"] = {
                "url": url,
                "domain": label if is_valid_registrable_domain(label) else host,
            }
        await _reply_on_chat(
            update,
            context,
            bad_domain_refusal_message(label, for_bot=True),
        )
        return

    # Trial registrable domain for this fetch when not yet on the allowlist
    # (command path, or listed clickbait domain missing from domains.json).
    if (
        trial_domain
        and is_valid_registrable_domain(trial_domain)
        and trial_domain not in domains
        and (
            offer_add_to_list
            or host_allowed(host, clickbait_domains)
            or overridden
        )
    ):
        domains.add(trial_domain)

    async with _slow_fetch_notice(update, context, domain=trial_domain):
        await context.bot.send_chat_action(chat_id=chat.id, action="typing")
        try:
            result = await fetch_url(
                client,
                url,
                config.FETCH_SOFT_MAX_BYTES,
                domains,
                allow_http=config.ALLOW_HTTP,
                max_redirects=config.MAX_REDIRECTS,
                user_agent=config.USER_AGENT,
            )
        except FetchError as e:
            if update.effective_user and (
                e.blocked_domain
                or str(e).startswith("HTTP 401")
                or str(e).startswith("HTTP 402")
                or str(e).startswith("HTTP 403")
            ):
                _remember_last_blocked(
                    context,
                    url=getattr(e, "blocked_url", None) or url,
                    domain=e.blocked_domain,
                    user_id=update.effective_user.id,
                )
            if str(e) == "Domain is not on the approved list.":
                reject = getattr(e, "rejected_url", None) or url
                domain = registrable_domain_from_url(reject)
                if domain and is_valid_registrable_domain(domain):
                    await _reply_on_chat(
                        update,
                        context,
                        f"The domain {domain} is not on your approved list.\n"
                        "Add it with /add_domain, or use /clickbaitdeflate again after "
                        "approving the site.",
                    )
                    return
            err_text = _fetch_error_reply(e)
            await _reply_on_chat(
                update, context, err_text, reply_markup=_error_markup(update, url)
            )
            return
        except (httpx.HTTPError, OSError) as e:
            logger.exception("ClickBaitDeflate fetch failed")
            await _reply_on_chat(
                update,
                context,
                f"Network error: {e}",
                reply_markup=_error_markup(update, url),
            )
            return

        if isinstance(result, (FetchOversizeKnown, FetchOversizeUnknown)):
            await _reply_on_chat(
                update,
                context,
                "This article is too large for ClickBaitDeflate. "
                "Try the normal article fetch instead (paste the URL without the command).",
            )
            return

        if not isinstance(result, FetchOk):
            await _reply_on_chat(update, context, "Unexpected fetch result.")
            return

        final_url = result.final_url
        try:
            article = extract_article(result.content, final_url)
            article = await recover_extracted_article(result.content, final_url, article)
        except Exception as e:
            logger.exception("ClickBaitDeflate extract failed")
            await _reply_on_chat(
                update,
                context,
                f"Could not extract article text: {e}",
                reply_markup=_error_markup(update, final_url),
            )
            return

        if not article.text.strip():
            await _reply_on_chat(
                update,
                context,
                "No article body found in the HTML (paywall, JS-only page, or unsupported layout).",
                reply_markup=_error_markup(update, final_url),
            )
            return

    status_message: Message | None = None
    try:
        status_message = await context.bot.send_message(
            chat.id, "Deflating clickbait…"
        )
    except TelegramError:
        status_message = None

    try:
        brief, warning = await asyncio.to_thread(
            deflate_article,
            title=article.title,
            text=article.text,
            url=final_url,
        )
    except Exception as exc:
        logger.exception("ClickBaitDeflate Ollama failed")
        if status_message is not None:
            try:
                await status_message.delete()
            except TelegramError:
                pass
        await _reply_on_chat(update, context, f"ClickBaitDeflate failed: {exc}")
        return

    if status_message is not None:
        try:
            await status_message.delete()
        except TelegramError:
            pass

    header_parts = [f"URL: {final_url}"]
    if article.title:
        header_parts.append(f"Title: {article.title}")
    await context.bot.send_message(chat.id, "\n".join(header_parts))

    for msg in _format_article_chunks(
        format_paragraphs_for_telegram(brief),
        config.TELEGRAM_CHUNK_CHARS,
    ):
        try:
            await context.bot.send_message(chat.id, msg, parse_mode="HTML")
        except TelegramError:
            await context.bot.send_message(chat.id, msg)

    if warning:
        await context.bot.send_message(chat.id, warning)

    domain = trial_domain or registrable_domain_from_url(final_url)
    if (
        offer_add_to_list
        and update.effective_user
        and domain
        and is_valid_registrable_domain(domain)
        and domain not in clickbait_domains
        and not host_allowed(host or domain, clickbait_domains)
    ):
        _, kb = _pending_clickbait_add_put(
            update.effective_user.id, final_url, domain
        )
        await context.bot.send_message(
            chat.id,
            f"Add {domain} to the ClickBaitDeflate list?\n"
            "Future links from this site will be deflated automatically.",
            reply_markup=kb,
        )


async def cmd_clickbaitdeflate(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    args = context.args or []
    raw = " ".join(args).strip()
    url = _extract_first_url(raw) if raw else None
    if not url:
        _pending_command_put(
            update.effective_user.id,
            "clickbaitdeflate",
            step="awaiting_url",
        )
        await update.message.reply_text(
            "Send the article URL to deflate.\n\nSend /nevermind to cancel."
        )
        return
    await _deliver_clickbaitdeflate(
        update, context, url, offer_add_to_list=True
    )


async def cmd_list_clickbaitdeflate(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    domains = sorted(load_clickbait_domains(config.CLICKBAITDEFLATE_FILE))
    if not domains:
        await update.message.reply_text(
            "No ClickBaitDeflate domains yet. Use /clickbaitdeflate <url> and "
            "accept the prompt to add one."
        )
        return
    await update.message.reply_text(
        "ClickBaitDeflate domains:\n" + "\n".join(f"• {d}" for d in domains)
    )


async def cmd_remove_clickbaitdeflate(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    args = context.args or []
    if not args:
        _pending_command_put(
            update.effective_user.id,
            "remove_clickbaitdeflate",
            step="awaiting_domain",
        )
        await update.message.reply_text(
            "Which ClickBaitDeflate domain should I remove?\n\n"
            "Send /nevermind to cancel."
        )
        return
    domain = domain_hint_from_user_input(args[0])
    if not domain:
        await update.message.reply_text("Could not parse domain.")
        return
    domain = normalize_registrable_hint(domain)
    if remove_clickbait_domain(config.CLICKBAITDEFLATE_FILE, domain):
        await update.message.reply_text(
            f"Removed {domain} from the ClickBaitDeflate list."
        )
    else:
        await update.message.reply_text(
            f"{domain} is not on the ClickBaitDeflate list."
        )


async def on_clickbait_add_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.data or not update.effective_user:
        return
    _purge_expired_pending()
    data = query.data
    # cbd:y:<token> or cbd:n:<token>
    if not data.startswith("cbd:") or data.count(":") < 2:
        await query.answer()
        return
    _, action, token = data.split(":", 2)
    if action not in ("y", "n"):
        await query.answer()
        return

    pending = _pending_clickbait_add_get(token)
    if pending is None:
        await query.answer()
        await query.edit_message_text("This confirmation expired or is invalid.")
        return
    if pending.user_id != update.effective_user.id:
        await query.answer("Not your request.", show_alert=True)
        return

    await query.answer()
    _pending_clickbait_add_remove(token)

    if action == "n":
        await query.edit_message_text(
            "Okay, domain not added to ClickBaitDeflate."
        )
        return

    domain = normalize_registrable_hint(pending.domain)
    if not is_valid_registrable_domain(domain):
        await query.edit_message_text(
            "That domain label is invalid; use /clickbaitdeflate again later."
        )
        return

    add_clickbait_domain(config.CLICKBAITDEFLATE_FILE, domain)
    approved = load_domains(config.DOMAINS_FILE)
    if domain not in approved:
        approved.add(domain)
        save_domains(config.DOMAINS_FILE, approved)
        await query.edit_message_text(
            f"Added {domain} to ClickBaitDeflate and the approved domain list."
        )
    else:
        await query.edit_message_text(f"Added {domain} to ClickBaitDeflate.")


async def _deliver_user_url_fetch(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    url: str,
    *,
    offer_domain_prompt: bool,
    domain_trial: str | None = None,
    ignore_bad_domain: bool = False,
) -> None:
    _purge_expired_pending()
    client: httpx.AsyncClient = context.application.bot_data["http_client"]
    domains = set(load_domains(config.DOMAINS_FILE))
    bad_domains = load_bad_domains(config.DOMAINS_BAD_FILE)
    overrides: set[str] = context.user_data.get("bad_domain_overrides") or set()
    chat = update.effective_chat
    if not chat:
        return

    trial_domain = domain_trial or registrable_domain_from_url(url)
    host = (urlparse(url).hostname or "").lower()
    overridden = bool(
        ignore_bad_domain
        or (host and host_allowed(host, overrides))
        or (trial_domain and trial_domain in overrides)
    )
    if host and host_is_bad(host, bad_domains) and not overridden:
        label = trial_domain or host
        if update.effective_user:
            context.user_data["last_bad_domain"] = {
                "url": url,
                "domain": label if is_valid_registrable_domain(label) else host,
            }
        await _reply_on_chat(
            update,
            context,
            bad_domain_refusal_message(label, for_bot=True),
        )
        return

    if overridden and trial_domain and is_valid_registrable_domain(trial_domain):
        domains.add(trial_domain)

    async with _slow_fetch_notice(update, context, domain=trial_domain):
        await context.bot.send_chat_action(chat_id=chat.id, action="typing")
        try:
            result = await fetch_url(
                client,
                url,
                config.FETCH_SOFT_MAX_BYTES,
                domains,
                allow_http=config.ALLOW_HTTP,
                max_redirects=config.MAX_REDIRECTS,
                user_agent=config.USER_AGENT,
            )
        except FetchError as e:
            if update.effective_user and (
                e.blocked_domain
                or str(e).startswith("HTTP 401")
                or str(e).startswith("HTTP 402")
                or str(e).startswith("HTTP 403")
            ):
                _remember_last_blocked(
                    context,
                    url=getattr(e, "blocked_url", None) or url,
                    domain=e.blocked_domain,
                    user_id=update.effective_user.id,
                )
            if offer_domain_prompt and str(e) == "Domain is not on the approved list.":
                reject = getattr(e, "rejected_url", None) or url
                domain = registrable_domain_from_url(reject)
                if domain and is_valid_registrable_domain(domain):
                    current = load_domains(config.DOMAINS_FILE)
                    bad = load_bad_domains(config.DOMAINS_BAD_FILE)
                    if domain in bad and domain not in overrides:
                        if update.effective_user:
                            context.user_data["last_bad_domain"] = {
                                "url": url,
                                "domain": domain,
                            }
                        await _reply_on_chat(
                            update,
                            context,
                            bad_domain_refusal_message(domain, for_bot=True),
                        )
                        return
                    if domain not in current and update.effective_user:
                        if not config.ASK_ADD_DOMAIN:
                            current.add(domain)
                            save_domains(config.DOMAINS_FILE, current)
                            await _reply_on_chat(
                                update,
                                context,
                                f"Added {domain} to the approved list. Fetching…",
                            )
                            await _deliver_user_url_fetch(
                                update,
                                context,
                                url,
                                offer_domain_prompt=False,
                                domain_trial=domain,
                            )
                            return
                        _, kb = _pending_domain_put(
                            update.effective_user.id,
                            url,
                            domain,
                        )
                        await _reply_on_chat(
                            update,
                            context,
                            f"The domain {domain} is not on your approved list.\n\n"
                            "Add it so links to this site work?",
                            reply_markup=kb,
                        )
                        return
            err_text = _fetch_error_reply(e)
            await _reply_on_chat(
                update, context, err_text, reply_markup=_error_markup(update, url)
            )
            if domain_trial:
                await _offer_mark_domain_bad(
                    update,
                    context,
                    domain=domain_trial,
                    url=url,
                    reason=err_text,
                )
            return
        except (httpx.HTTPError, OSError) as e:
            logger.exception("fetch failed")
            await _reply_on_chat(
                update,
                context,
                f"Network error: {e}",
                reply_markup=_error_markup(update, url),
            )
            return

        if isinstance(result, FetchOversizeKnown):
            soft = result.soft_limit
            msg = (
                f"Response size is about {_format_size(result.content_length)} "
                f"(soft limit {_format_size(soft)}). Proceed up to "
                f"{_format_size(config.FETCH_HARD_MAX_BYTES)}?"
            )
            if not update.effective_user:
                return
            _, kb = _pending_put(update.effective_user.id, result.final_url)
            await _reply_on_chat(update, context, msg, reply_markup=kb)
            return

        if isinstance(result, FetchOversizeUnknown):
            msg = (
                f"Download exceeded soft limit ({_format_size(result.soft_limit)}) "
                f"after {_format_size(result.bytes_read)} (total size unknown). "
                f"Proceed and refetch up to {_format_size(config.FETCH_HARD_MAX_BYTES)}?"
            )
            if not update.effective_user:
                return
            _, kb = _pending_put(update.effective_user.id, result.final_url)
            await _reply_on_chat(update, context, msg, reply_markup=kb)
            return

        if isinstance(result, FetchOk):
            await _process_fetched_html(
                update,
                context,
                result.content,
                result.final_url,
                result.content_type,
                domain_trial=domain_trial,
            )


async def ignore_unlisted_slash_command(
    _update: Update, _context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Consume updates for other bots' commands in the same chat; do not reply."""
    return


async def _run_save_to_disk(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user:
        return
    user_id = update.effective_user.id
    chat_id = _action_chat_id(update)
    if chat_id is None:
        return

    purge_article_cache(config.ARTICLE_CACHE_DIR, config.LAST_ARTICLE_TTL_SECONDS)
    cached = load_last_article(
        config.ARTICLE_CACHE_DIR,
        user_id,
        ttl_seconds=config.LAST_ARTICLE_TTL_SECONDS,
    )
    if cached is None:
        await _bot_send_text(
            update,
            context,
            "No recent article. Send a news URL first, then ask me to save it.",
            chat_id=chat_id,
        )
        return

    try:
        path = save_article_text_file(cached, config.TEST_ARTICLES_DIR)
    except OSError as e:
        logger.exception("save to disk failed")
        await _bot_send_text(update, context, f"Could not save file: {e}", chat_id=chat_id)
        return

    await _bot_send_text(update, context, f"Saved to:\n{path}", chat_id=chat_id)


def _schedule_speak(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Run TTS in the background so fetches and other commands are not blocked."""
    task = asyncio.create_task(
        _run_speak(update, context),
        name="speak-article",
    )
    tasks: set[asyncio.Task] = context.application.bot_data.setdefault("speak_tasks", set())
    tasks.add(task)

    def _done(t: asyncio.Task) -> None:
        tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            logger.error("Background speak task failed: %s", exc, exc_info=exc)

    task.add_done_callback(_done)


async def _run_speak_phrase(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    phrase: str,
) -> None:
    """Synthesize and send a short test clip (no intro/outro branding)."""
    if not update.effective_user:
        return
    phrase = phrase.strip()
    if not phrase:
        return

    chat_id = _action_chat_id(update)
    user_id = update.effective_user.id
    if chat_id is None:
        return

    if not config.TTS_ENABLED:
        await _bot_send_text(
            update, context, "Text-to-speech is disabled on this bot.", chat_id=chat_id
        )
        return

    await _bot_send_text(update, context, "Generating test audio…", chat_id=chat_id)
    await context.bot.send_chat_action(chat_id=chat_id, action="upload_audio")

    config.AUDIO_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = config.AUDIO_OUTPUT_DIR / f"speak_test_{user_id}_{int(time.time())}.mp3"

    try:
        await asyncio.to_thread(
            synthesize_to_mp3,
            phrase,
            out_path,
            title=None,
            source_domain=None,
            chunk_chars=1000,
            lead_silence_ms=0,
        )
    except Exception as e:
        logger.exception("speak phrase TTS failed")
        await _bot_send_text(update, context, f"Could not generate audio: {e}", chat_id=chat_id)
        return

    title = phrase[:64]
    try:
        with out_path.open("rb") as audio_file:
            await _send_audio(
                context,
                chat_id,
                audio_file,
                title=title,
                performer="News Catcher",
            )
    except TelegramError as e:
        await _bot_send_text(update, context, f"Could not send audio: {e}", chat_id=chat_id)
        return
    finally:
        out_path.unlink(missing_ok=True)

    save_last_article(
        config.ARTICLE_CACHE_DIR,
        user_id,
        "speak:test",
        "Test phrase",
        phrase,
    )
    await _start_word_fix_prompt(
        context, user_id=user_id, chat_id=chat_id, brief=True
    )


async def _send_cached_article_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    chat_id: int,
) -> None:
    """Send the last cached article body (used by speak-only Read article)."""
    purge_article_cache(config.ARTICLE_CACHE_DIR, config.LAST_ARTICLE_TTL_SECONDS)
    cached = load_last_article(
        config.ARTICLE_CACHE_DIR,
        user_id,
        ttl_seconds=config.LAST_ARTICLE_TTL_SECONDS,
    )
    if cached is None or not cached.text.strip():
        await _bot_send_text(
            update,
            context,
            "No recent article. Send a news URL first, then tap Read article.",
            chat_id=chat_id,
        )
        return

    for msg in _format_article_chunks(
        format_paragraphs_for_telegram(cached.text),
        config.TELEGRAM_CHUNK_CHARS,
    ):
        try:
            await context.bot.send_message(chat_id, msg, parse_mode="HTML")
        except TelegramError:
            await context.bot.send_message(chat_id, msg)

    if is_research_article_url(cached.url):
        pending = _pending_research_chat_get(user_id)
        if pending is not None and pending.source_titles:
            lines = ["SOURCES"]
            for title, url in zip(pending.source_titles, pending.source_urls):
                lines.append(f"• {title}")
                if url:
                    lines.append(f"  {url}")
            for msg in _format_article_chunks(
                "\n".join(lines),
                config.TELEGRAM_CHUNK_CHARS,
            ):
                try:
                    await context.bot.send_message(chat_id, msg, parse_mode="HTML")
                except TelegramError:
                    await context.bot.send_message(chat_id, msg)


async def _run_speak(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user:
        return
    user_id = update.effective_user.id
    chat_id = _action_chat_id(update)
    if chat_id is None:
        return

    if not config.TTS_ENABLED:
        await _bot_send_text(
            update, context, "Text-to-speech is disabled on this bot.", chat_id=chat_id
        )
        return

    purge_article_cache(config.ARTICLE_CACHE_DIR, config.LAST_ARTICLE_TTL_SECONDS)
    cached = load_last_article(
        config.ARTICLE_CACHE_DIR,
        user_id,
        ttl_seconds=config.LAST_ARTICLE_TTL_SECONDS,
    )
    if cached is None:
        await _bot_send_text(
            update,
            context,
            "No recent article. Send a news URL first, then ask me to speak.",
            chat_id=chat_id,
        )
        return

    user_settings = load_user_settings(config.USER_SETTINGS_FILE, user_id)
    eta_suffix = ""
    if user_settings.show_tts_eta:
        approx_chars = len(build_narration_text(cached.title, cached.text))
        eta_suffix = format_eta_suffix(
            estimate_gen_seconds(config.NERD_STATS_FILE, approx_chars)
        )
    await _set_article_actions_generating(update, context, generating=True)
    await context.bot.send_message(
        chat_id,
        "🎵Generating audio… this may take a few minutes."
        f"{eta_suffix} "
        "You can fetch another article while you wait. "
        "Tap Read article if you want the text now.",
        reply_markup=_read_article_keyboard(),
    )
    await context.bot.send_chat_action(chat_id=chat_id, action="upload_audio")

    source_domain = registrable_domain_from_url(cached.url)
    tts_kwargs: dict = {}
    if is_research_article_url(cached.url):
        tts_kwargs["outro_text"] = build_deep_research_outro_text()
        source_domain = None
    config.AUDIO_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out_name = telegram_audio_filename(source_domain, cached.title)
    out_path = config.AUDIO_OUTPUT_DIR / f"{user_id}_{int(time.time())}_{out_name}"

    try:
        tts_result = await asyncio.to_thread(
            synthesize_to_mp3,
            cached.text,
            out_path,
            title=cached.title,
            source_domain=source_domain,
            **tts_kwargs,
        )
    except Exception as e:
        logger.exception("TTS failed")
        await _set_article_actions_generating(update, context, generating=False)
        await _bot_send_text(update, context, f"Could not generate audio: {e}", chat_id=chat_id)
        return

    stats = record_full_article_sample(
        config.NERD_STATS_FILE,
        gen_seconds=tts_result.gen_seconds,
        word_count=tts_result.word_count,
        char_count=tts_result.char_count,
    )
    out_path = tts_result.path

    parts = split_mp3_for_telegram(out_path, config.TELEGRAM_AUDIO_MAX_BYTES)
    title = (cached.title or "Article")[:64]
    performer = domain_to_display_name(
        source_domain,
        fallback="Deep research" if is_research_article_url(cached.url) else "News Catcher",
    )
    total = len(parts)
    for i, part in enumerate(parts, start=1):
        part_title = f"{title} ({i}/{total})" if total > 1 else title
        filename = telegram_audio_filename(
            source_domain, cached.title, part=i, total=total
        )
        try:
            with part.open("rb") as audio_file:
                await _send_audio(
                    context,
                    chat_id,
                    InputFile(audio_file, filename=filename),
                    title=part_title,
                    performer=performer,
                )
        except TelegramError as e:
            await _set_article_actions_generating(update, context, generating=False)
            await _bot_send_text(update, context, f"Could not send audio: {e}", chat_id=chat_id)
            return

    if user_settings.show_nerd_flash:
        await _bot_send_text(
            update,
            context,
            format_nerd_flash(
                gen_seconds=tts_result.gen_seconds,
                word_count=tts_result.word_count,
                char_count=tts_result.char_count,
                stats=stats,
            ),
            chat_id=chat_id,
        )

    fixaword_token = secrets.token_hex(8)
    PENDING_FIXAWORD_ADD[fixaword_token] = PendingFixAWordAdd(
        user_id=user_id,
        url=cached.url,
        title=cached.title,
        text=cached.text,
        audio_paths=list(parts),
        expires_monotonic=time.monotonic() + config.LAST_ARTICLE_TTL_SECONDS,
    )
    after_audio_msg = (
        "🎵Anything sound wrong? Tap Read article for the skipped text, "
        "Fix a word to tune pronunciation, or add this article to your "
        "Fix a Word list to come back to it later."
        if user_settings.speak_only
        else (
            "🎵Anything sound wrong? Tap Fix a word to tune pronunciation, "
            "or add this article to your Fix a Word list to come back to it later."
        )
    )
    await context.bot.send_message(
        chat_id,
        after_audio_msg,
        reply_markup=_after_audio_keyboard(
            fixaword_token,
            include_read_article=user_settings.speak_only,
        ),
    )


async def _handle_save_to_disk_request(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await _run_save_to_disk(update, context)


async def _resolve_pronunciation_alternatives(
    from_text: str,
    alternatives: list[str],
    *,
    article_context: str | None = None,
    user_feedback: str | None = None,
    avoid_spellings: list[str] | None = None,
) -> tuple[list[str], str | None, str | None]:
    """Use explicit alts, or ask Ollama. Returns (alts, warning, error)."""
    alts = [a.strip() for a in alternatives if a.strip()]
    if alts:
        return alts, None, None
    if not config.PRONUNCIATION_SUGGEST_ENABLED:
        return [], None, "Pronunciation suggestions are disabled (PRONUNCIATION_SUGGEST_ENABLED=0)."
    result = await asyncio.to_thread(
        suggest_pronunciations,
        from_text,
        article_context=article_context,
        user_feedback=user_feedback,
        avoid_spellings=avoid_spellings,
    )
    return result.suggestions, result.warning, result.error


async def _send_pronunciation_samples(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    chat_id: int,
    user_id: int,
    from_text: str,
    alternatives: list[str],
) -> None:
    if not alternatives:
        await context.bot.send_message(
            chat_id,
            f"No pronunciation suggestions for {from_text!r}. "
            "Try /pronounce with spellings, or check that Ollama is running.",
        )
        return

    await context.bot.send_message(
        chat_id,
        f"Generating {len(alternatives)} sample(s) for {from_text!r}…",
    )
    config.AUDIO_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    batch_id = secrets.token_hex(8)
    PRONUNCIATION_BATCHES[batch_id] = []

    for alt in alternatives:
        out_path = config.AUDIO_OUTPUT_DIR / f"pronounce_{user_id}_{secrets.token_hex(4)}.mp3"
        try:
            await asyncio.to_thread(
                synthesize_pronunciation_sample,
                alt,
                out_path,
            )
        except Exception as e:
            logger.exception("pronunciation sample failed")
            await context.bot.send_message(
                chat_id,
                f"Could not synthesize {alt!r}: {e}",
            )
            continue

        label = f"Save: {from_text!r} → {alt!r}"
        if len(label) > 60:
            label = f"Save → {alt!r}"
        try:
            with out_path.open("rb") as audio_file:
                sent = await _send_audio(
                    context,
                    chat_id,
                    audio_file,
                    title=f"Pronounce: {alt}",
                    caption=(
                        f"Hear how {alt!r} sounds.\n"
                        f"Tap Save to write {from_text!r} → {alt!r} "
                        f"in tts_replacements.json (whole word).\n"
                        f"Use Save · ignore case for case-insensitive matching."
                    ),
                )
        except TelegramError as e:
            await context.bot.send_message(chat_id, f"Could not send sample for {alt!r}: {e}")
            continue
        finally:
            out_path.unlink(missing_ok=True)

        if sent is None:
            continue

        token = _pending_pronunciation_put(
            user_id,
            from_text,
            alt,
            chat_id=chat_id,
            message_id=sent.message_id,
            batch_id=batch_id,
        )
        PRONUNCIATION_BATCHES[batch_id].append((token, chat_id, sent.message_id))
        save_row = [
            InlineKeyboardButton(label, callback_data=f"r:{token}"),
            InlineKeyboardButton("Save · ignore case", callback_data=f"ri:{token}"),
        ]
        try:
            await context.bot.edit_message_reply_markup(
                chat_id=chat_id,
                message_id=sent.message_id,
                reply_markup=InlineKeyboardMarkup([save_row]),
            )
        except TelegramError:
            pass


async def _run_word_fix_for_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    from_text: str,
    article_context: str | None,
    article_title: str | None = None,
    article_text: str | None = None,
    user_feedback: str | None = None,
    avoid_spellings: list[str] | None = None,
    show_followup: bool = True,
) -> None:
    chat_id = _action_chat_id(update)
    user_id = update.effective_user.id if update.effective_user else None
    if chat_id is None or user_id is None:
        return

    if not config.TTS_ENABLED:
        await _bot_send_text(
            update, context, "Text-to-speech is disabled on this bot.", chat_id=chat_id
        )
        return

    if user_feedback:
        await _bot_send_text(
            update,
            context,
            "Sending your feedback to Ollama and generating new samples…",
            chat_id=chat_id,
        )
    elif not avoid_spellings:
        await _bot_send_text(
            update,
            context,
            f"Asking Ollama for pronunciation ideas for {from_text!r}…",
            chat_id=chat_id,
        )
    else:
        await _bot_send_text(
            update,
            context,
            f"Retrying with new spelling ideas for {from_text!r}…",
            chat_id=chat_id,
        )

    alternatives, ollama_warning, ollama_error = await _resolve_pronunciation_alternatives(
        from_text,
        [],
        article_context=article_context,
        user_feedback=user_feedback,
        avoid_spellings=avoid_spellings,
    )
    if ollama_warning:
        await _bot_send_text(update, context, ollama_warning, chat_id=chat_id)
    if ollama_error:
        await _bot_send_text(update, context, ollama_error, chat_id=chat_id)
        if show_followup:
            await _send_word_fix_followup(
                context,
                chat_id=chat_id,
                user_id=user_id,
                article_title=article_title,
                article_text=article_text,
                from_text=from_text,
                tried_spellings=list(avoid_spellings or []),
                message=(
                    f"Ollama had no ideas for {from_text!r}. "
                    "Tap My spelling to try your own, or Retry / Send feedback."
                ),
            )
        return
    if not alternatives:
        if show_followup:
            await _send_word_fix_followup(
                context,
                chat_id=chat_id,
                user_id=user_id,
                article_title=article_title,
                article_text=article_text,
                from_text=from_text,
                tried_spellings=list(avoid_spellings or []),
                message=(
                    f"No new Ollama suggestions for {from_text!r}. "
                    "Tap My spelling to try your own."
                ),
            )
        return

    tried = list(avoid_spellings or [])
    for alt in alternatives:
        if alt not in tried:
            tried.append(alt)

    await _send_pronunciation_samples(
        context,
        chat_id=chat_id,
        user_id=user_id,
        from_text=from_text,
        alternatives=alternatives,
    )

    if show_followup:
        await _send_word_fix_followup(
            context,
            chat_id=chat_id,
            user_id=user_id,
            article_title=article_title,
            article_text=article_text,
            from_text=from_text,
            tried_spellings=tried,
        )


async def cmd_add_pronunciation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    args = context.args or []
    if len(args) < 2:
        if not args:
            _pending_command_put(
                update.effective_user.id, "add_pronunciation", step="awaiting_from"
            )
            await update.message.reply_text(
                "Which word or phrase should be replaced?\n\nSend /nevermind to cancel."
            )
            return
        _pending_command_put(
            update.effective_user.id,
            "add_pronunciation",
            step="awaiting_to",
            data={"from_text": args[0]},
        )
        await update.message.reply_text(
            f"How should {args[0]!r} be pronounced?\n\nSend /nevermind to cancel."
        )
        return
    from_text = args[0]
    to_text = " ".join(args[1:])
    try:
        added = add_literal_replacement(from_text, to_text)
    except ValueError as e:
        await update.message.reply_text(str(e))
        return
    path = config.TTS_REPLACEMENTS_FILE.resolve()
    if added:
        await update.message.reply_text(
            f"Added pronunciation rule:\n  {from_text!r} → {to_text!r}\n\nSaved to {path}",
            reply_markup=_speak_phrase_keyboard(),
        )
    else:
        await update.message.reply_text(
            f"Updated existing rule:\n  {from_text!r} → {to_text!r}\n\nSaved to {path}",
            reply_markup=_speak_phrase_keyboard(),
        )


async def cmd_find_pronunciation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Search tts_replacements.json for similar rules; offer pronounce / delete."""
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    args = context.args or []
    if not args:
        _pending_command_put(
            update.effective_user.id, "find_pronunciation", step="awaiting_query"
        )
        await update.message.reply_text(
            "Which word or fragment should I search for?\n\nSend /nevermind to cancel."
        )
        return

    query = " ".join(args).strip()
    matches = find_literal_replacements(query, limit=8)
    if not matches:
        await update.message.reply_text(
            f"No saved rules close to {query!r}.\n"
            "Try /pronounce to create one, or /add_pronunciation <from> <to>."
        )
        return

    user_id = update.effective_user.id
    chat_id = update.effective_chat.id if update.effective_chat else None
    if chat_id is None:
        return

    lines = [f"Closest rules for {query!r}:"]
    rows: list[list[InlineKeyboardButton]] = []
    match_pairs: list[tuple[str, str]] = []
    for i, rule in enumerate(matches, start=1):
        lines.append(f"{i}. {rule.from_text!r} → {rule.to_text!r}")
        match_pairs.append((rule.from_text, rule.to_text))
        token = _pending_rule_action_put(user_id, rule.from_text, rule.to_text)
        rows.append(
            [
                InlineKeyboardButton(
                    f"Pronounce {i}", callback_data=f"rp:{token}"
                ),
                InlineKeyboardButton(
                    f"Delete {i}", callback_data=f"rd:{token}"
                ),
            ]
        )

    session = _pending_find_session_put(user_id, match_pairs)
    rows.append(
        [
            InlineKeyboardButton("Yes — pronounce any", callback_data=f"ra:{session}"),
            InlineKeyboardButton("No", callback_data=f"rn:{session}"),
        ]
    )
    await update.message.reply_text(
        "\n".join(lines) + "\n\nPronounce any of these?",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def cmd_delete_pronunciation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    args = context.args or []
    if not args:
        _pending_command_put(
            update.effective_user.id, "delete_pronunciation", step="awaiting_from"
        )
        await update.message.reply_text(
            "Which pronunciation rule should I delete?\n\nSend /nevermind to cancel."
        )
        return
    from_text = " ".join(args).strip()
    # Exact delete first; if missing, offer closest matches.
    try:
        removed = remove_literal_replacement(from_text)
    except ValueError as e:
        await update.message.reply_text(str(e))
        return
    if removed:
        await update.message.reply_text(
            f"Deleted rule for {from_text!r} from {config.TTS_REPLACEMENTS_FILE.resolve()}"
        )
        return

    matches = find_literal_replacements(from_text, limit=5)
    if not matches:
        await update.message.reply_text(f"No rule found for {from_text!r}.")
        return
    lines = [
        f"No exact rule for {from_text!r}. Closest matches — tap Delete, "
        "or retry with the exact `from` text:"
    ]
    buttons: list[InlineKeyboardButton] = []
    for i, rule in enumerate(matches, start=1):
        lines.append(f"{i}. {rule.from_text!r} → {rule.to_text!r}")
        token = _pending_rule_action_put(
            update.effective_user.id, rule.from_text, rule.to_text
        )
        buttons.append(
            InlineKeyboardButton(f"Delete {i}", callback_data=f"rd:{token}")
        )
    await update.message.reply_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(_two_column_rows(buttons)),
    )


async def on_rule_action_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.data or not update.effective_user:
        return
    if not _allowed_user(update.effective_user.id):
        await query.answer("Not authorized.", show_alert=True)
        return

    data = query.data
    if data.startswith("ra:") or data.startswith("rn:"):
        session = _pending_find_session_get(data[3:])
        if session is None:
            await query.answer("Session expired. Run /find_pronunciation again.", show_alert=True)
            return
        if session.user_id != update.effective_user.id:
            await query.answer("Not your request.", show_alert=True)
            return
        await query.answer()
        chat_id = _action_chat_id(update)
        if chat_id is None:
            return
        if data.startswith("rn:"):
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except TelegramError:
                pass
            await context.bot.send_message(
                chat_id,
                "Okay — use Delete on a row above if you want to remove a rule.",
            )
            return
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        await context.bot.send_message(chat_id, "Generating samples for matched rules…")
        for from_text, to_text in session.matches:
            await _send_pronunciation_samples(
                context,
                chat_id=chat_id,
                user_id=session.user_id,
                from_text=from_text,
                alternatives=[to_text],
            )
        return

    if not (data.startswith("rp:") or data.startswith("rd:")):
        return
    action = data[:2]
    token = data[3:]
    pending = _pending_rule_action_get(token)
    if pending is None:
        await query.answer("Expired. Run /find_pronunciation again.", show_alert=True)
        return
    if pending.user_id != update.effective_user.id:
        await query.answer("Not your request.", show_alert=True)
        return

    await query.answer()
    chat_id = _action_chat_id(update)
    if chat_id is None:
        return

    if action == "rd":
        PENDING_RULE_ACTION.pop(token, None)
        try:
            removed = remove_literal_replacement(pending.from_text)
        except ValueError as e:
            await context.bot.send_message(chat_id, str(e))
            return
        if removed:
            await context.bot.send_message(
                chat_id,
                f"Deleted {pending.from_text!r} → {pending.to_text!r}",
            )
        else:
            await context.bot.send_message(
                chat_id, f"Rule {pending.from_text!r} was already gone."
            )
        return

    # pronounce one
    await context.bot.send_message(
        chat_id,
        f"Playing saved pronunciation:\n  {pending.from_text!r} → {pending.to_text!r}",
    )
    await _send_pronunciation_samples(
        context,
        chat_id=chat_id,
        user_id=pending.user_id,
        from_text=pending.from_text,
        alternatives=[pending.to_text],
    )


async def cmd_pronounce(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Generate short audio samples for spelling alternatives; save via inline button."""
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    if not config.TTS_ENABLED:
        await update.message.reply_text("Text-to-speech is disabled on this bot.")
        return

    args = context.args or []
    if len(args) < 1:
        _pending_command_put(update.effective_user.id, "pronounce", step="awaiting_word")
        await update.message.reply_text(
            "Which word should I help you pronounce?\n\nSend /nevermind to cancel."
        )
        return

    from_text = args[0]
    alternatives = args[1:]
    chat_id = update.effective_chat.id if update.effective_chat else None
    if chat_id is None:
        return

    article_context: str | None = None
    if len(alternatives) == 0:
        cached = load_last_article(
            config.ARTICLE_CACHE_DIR,
            update.effective_user.id,
            ttl_seconds=config.LAST_ARTICLE_TTL_SECONDS,
        )
        if cached:
            article_context = _article_context_snippet(cached.title, cached.text, from_text)

    if not alternatives and config.PRONUNCIATION_SUGGEST_ENABLED:
        await update.message.reply_text(
            f"Asking Ollama for pronunciation ideas for {from_text!r}…"
        )

    resolved, ollama_warning, ollama_error = await _resolve_pronunciation_alternatives(
        from_text,
        alternatives,
        article_context=article_context,
    )
    if ollama_warning:
        await update.message.reply_text(ollama_warning)
    if ollama_error:
        await update.message.reply_text(ollama_error)
        return
    if not resolved:
        await update.message.reply_text(
            f"No suggestions for {from_text!r}. "
            f"Add spellings: /pronounce {from_text} your-spelling"
        )
        return

    await _send_pronunciation_samples(
        context,
        chat_id=chat_id,
        user_id=update.effective_user.id,
        from_text=from_text,
        alternatives=resolved,
    )


async def on_pronunciation_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.data or not update.effective_user:
        return
    data = query.data
    if data.startswith("ri:"):
        ignore_case = True
        token = data[3:]
    elif data.startswith("r:"):
        ignore_case = False
        token = data[2:]
    else:
        return
    pending = _pending_pronunciation_get(token)
    if pending is None:
        await query.answer("This sample expired. Run /pronounce again.", show_alert=True)
        return
    if pending.user_id != update.effective_user.id:
        await query.answer("Not your request.", show_alert=True)
        return

    await query.answer()
    _pending_pronunciation_remove(token)
    await _delete_other_pronunciation_samples(
        context, batch_id=pending.batch_id, keep_token=token
    )
    try:
        added = add_literal_replacement(
            pending.from_text,
            pending.to_text,
            whole_word=True,
            ignore_case=ignore_case,
        )
    except ValueError as e:
        await query.edit_message_caption(caption=f"Failed to save: {e}")
        return

    path = config.TTS_REPLACEMENTS_FILE.resolve()
    verb = "Added" if added else "Updated"
    case_note = "ignore case" if ignore_case else "case sensitive"
    await query.edit_message_caption(
        caption=(
            f"{verb} in tts_replacements.json:\n"
            f"  {pending.from_text!r} → {pending.to_text!r}\n"
            f"  whole word · {case_note}\n"
            f"File: {path}\n\n"
            "Tap Test phrase or send /speak <sentence> to hear it spoken."
        ),
        reply_markup=_speak_phrase_keyboard(),
    )


async def on_speak_phrase_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.data or not update.effective_user:
        return
    if not _allowed_user(update.effective_user.id):
        await query.answer("Not authorized.", show_alert=True)
        return
    if query.data != _CALLBACK_SPEAK_PHRASE:
        return

    await query.answer()
    chat_id = _action_chat_id(update)
    if chat_id is None:
        return

    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass

    _pending_speak_phrase_put(update.effective_user.id)
    await context.bot.send_message(
        chat_id,
        "Reply with a sentence to test, or send:\n"
        "/speak The train arrives at 5 a.m.",
    )


async def on_word_fix_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.data or not update.effective_user:
        return
    if not _allowed_user(update.effective_user.id):
        await query.answer("Not authorized.", show_alert=True)
        return

    data = query.data
    if data not in (
        _CALLBACK_WORD_FIX_RETRY,
        _CALLBACK_WORD_FIX_FEEDBACK,
        _CALLBACK_WORD_FIX_CUSTOM,
    ):
        return

    user_id = update.effective_user.id
    pending = _pending_word_fix_get(user_id)
    if pending is None or not pending.from_text:
        await query.answer("Session expired. Send /fixaword to start again.", show_alert=True)
        return

    await query.answer()
    chat_id = _action_chat_id(update)
    if chat_id is None:
        return

    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass

    if data == _CALLBACK_WORD_FIX_FEEDBACK:
        _pending_word_fix_put(
            user_id,
            pending.article_title,
            pending.article_text,
            from_text=pending.from_text,
            tried_spellings=pending.tried_spellings,
            step="awaiting_feedback",
        )
        await context.bot.send_message(
            chat_id,
            f"Tell Ollama what sounded wrong with the samples for {pending.from_text!r}, "
            "and what kind of spelling to try.\n\n"
            "Example: \"Too robotic — try something that sounds like the country, not the adjective.\"",
        )
        return

    if data == _CALLBACK_WORD_FIX_CUSTOM:
        _pending_word_fix_put(
            user_id,
            pending.article_title,
            pending.article_text,
            from_text=pending.from_text,
            tried_spellings=pending.tried_spellings,
            step="awaiting_custom_spelling",
        )
        await context.bot.send_message(
            chat_id,
            f"Reply with how you want {pending.from_text!r} to sound when read aloud.\n\n"
            "Examples:\n"
            "  a.m. → ay em\n"
            "  U.S. → United States\n"
            "  Polish → Poleish",
        )
        return

    article_context = _article_context_snippet(
        pending.article_title,
        pending.article_text or "",
        pending.from_text,
    )
    await _run_word_fix_for_text(
        update,
        context,
        from_text=pending.from_text,
        article_context=article_context,
        article_title=pending.article_title,
        article_text=pending.article_text,
        avoid_spellings=pending.tried_spellings,
    )


async def on_article_action_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.data or not update.effective_user:
        return
    if not _allowed_user(update.effective_user.id):
        await query.answer("Not authorized.", show_alert=True)
        return

    data = query.data
    if data not in (
        _CALLBACK_SPEAK,
        _CALLBACK_SAVE,
        _CALLBACK_ELIMINATE,
        _CALLBACK_WORD_FIX,
        _CALLBACK_READ,
    ):
        await query.answer()
        return

    await query.answer()
    if data == _CALLBACK_READ:
        markup = query.message.reply_markup if query.message else None
        if markup is not None:
            kept = [
                button
                for row in markup.inline_keyboard
                for button in row
                if button.callback_data != _CALLBACK_READ
            ]
            try:
                await query.edit_message_reply_markup(
                    reply_markup=(
                        InlineKeyboardMarkup(_two_column_rows(kept)) if kept else None
                    )
                )
            except TelegramError:
                pass
        user_id = update.effective_user.id
        chat_id = _action_chat_id(update)
        if chat_id is None:
            return
        await _send_cached_article_text(
            update, context, user_id=user_id, chat_id=chat_id
        )
        return

    if data == _CALLBACK_SPEAK:
        _schedule_speak(update, context)
        return

    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass

    if data == _CALLBACK_SAVE:
        await _run_save_to_disk(update, context)
    elif data == _CALLBACK_ELIMINATE:
        user_id = update.effective_user.id
        chat_id = _action_chat_id(update)
        if chat_id is None:
            return
        await _start_eliminate_phrase_prompt(
            context, user_id=user_id, chat_id=chat_id
        )
    elif data == _CALLBACK_WORD_FIX:
        user_id = update.effective_user.id
        chat_id = _action_chat_id(update)
        if chat_id is None:
            return
        await _start_word_fix_prompt(context, user_id=user_id, chat_id=chat_id)


async def on_something_wrong_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """"Something wrong?" menu: open, back, add to bad domains, add to workarounds list."""
    query = update.callback_query
    if not query or not query.data or not update.effective_user:
        return
    if not _allowed_user(update.effective_user.id):
        await query.answer("Not authorized.", show_alert=True)
        return
    _purge_expired_pending()
    action, _, token = query.data.partition(":")
    pending = PENDING_SOMETHING_WRONG.get(token)
    if pending is None:
        await query.answer("This menu expired. Send the URL again.", show_alert=True)
        return
    if pending.user_id != update.effective_user.id:
        await query.answer("Not your request.", show_alert=True)
        return

    if action == "sw":
        await query.answer()
        try:
            await query.edit_message_reply_markup(
                reply_markup=_something_wrong_menu_keyboard(token)
            )
        except TelegramError:
            pass
        return
    if action == "swx":
        await query.answer()
        try:
            await query.edit_message_reply_markup(reply_markup=pending.back_markup)
        except TelegramError:
            pass
        return
    if action not in ("swb", "swf"):
        await query.answer()
        return

    domain = normalize_registrable_hint(pending.domain)
    if not is_valid_registrable_domain(domain):
        await query.answer("Could not work out this site's domain.", show_alert=True)
        return

    await query.answer()
    PENDING_SOMETHING_WRONG.pop(token, None)
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass

    if action == "swb":
        add_bad_domain(config.DOMAINS_BAD_FILE, config.DOMAINS_FILE, domain)
        text = (
            f"Added {domain} to the bad domains list and removed it from the "
            "approved list.\nUndo with /remove_bad_domain."
        )
    else:
        is_new = add_workaround(config.WORKAROUNDS_FILE, domain, pending.url)
        text = (
            f"Added {domain} to the Find Workarounds list."
            if is_new
            else f"{domain} was already on the Find Workarounds list; saved this URL too."
        ) + "\nSee all with /list_workarounds."
    await _bot_send_text(update, context, text)


async def cmd_list_workarounds(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    sites = load_workarounds(config.WORKAROUNDS_FILE)
    if not sites:
        await update.message.reply_text(
            "The Find Workarounds list is empty. Tap Something wrong? under an "
            "article to add a site."
        )
        return
    lines = ["Sites needing a workaround:"]
    for site in sites:
        lines.append(f"\n• {site['domain']}")
        for url in (site.get("urls") or [])[-3:]:
            lines.append(f"    {url}")
    text = "\n".join(lines)
    if len(text) > 4000:
        text = text[:3990] + "\n…"
    await update.message.reply_text(text, disable_web_page_preview=True)


def _fixaword_entry_keyboard(entry_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        _two_column_rows(
            [
                InlineKeyboardButton("Fix a word", callback_data=f"fwf:{entry_id}"),
                InlineKeyboardButton(
                    "Regenerate audio", callback_data=f"fwr:{entry_id}"
                ),
                InlineKeyboardButton("Remove from list", callback_data=f"fwd:{entry_id}"),
            ]
        )
    )


def _fixaword_entry_label(entry: FixAWordEntry) -> str:
    return (entry.title or "Untitled").strip()


def _fixaword_open_button_label(entry: FixAWordEntry) -> str:
    """Button text: 'Fix' + first three title words + '…'."""
    words = re.findall(r"\w+", _fixaword_entry_label(entry), flags=re.UNICODE)[:3]
    stub = " ".join(words) if words else "Untitled"
    return f"Fix {stub}…"[:64]


def _fixaword_list_lines(entries: list[FixAWordEntry]) -> list[str]:
    lines: list[str] = []
    for i, entry in enumerate(entries, start=1):
        when = time.strftime("%Y-%m-%d", time.localtime(entry.saved_at))
        site = _flag_domain_for_url(entry.url) if entry.url.startswith("http") else ""
        audio = "audio" if entry.audio_paths else "no audio"
        lines.append(
            f"{i}. {_fixaword_entry_label(entry)}\n"
            f"    {site + ', ' if site else ''}{when}, {audio}"
        )
    return lines


def _fixaword_list_message(
    entries: list[FixAWordEntry],
) -> tuple[str, InlineKeyboardMarkup]:
    """Main list: Fix <title stub> per article, Remove at the bottom."""
    lines = [
        "Saved Fix a Word articles (newest first).\n"
        "Tap a Fix button to get the article and audio, or Remove… to choose one to delete:"
    ]
    lines.extend(_fixaword_list_lines(entries))
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                _fixaword_open_button_label(entry),
                callback_data=f"fwg:{entry.id}",
            )
        ]
        for entry in entries
    ]
    rows.append(
        [InlineKeyboardButton("Remove…", callback_data="fwm")]
    )
    return "\n".join(lines)[:4000], InlineKeyboardMarkup(rows)


def _fixaword_remove_picker_message(
    entries: list[FixAWordEntry],
) -> tuple[str, InlineKeyboardMarkup]:
    """Removal picker: one Remove button per article, plus Back."""
    lines = [
        "Which article should I remove from the Fix a Word list?\n"
        "Tap one to delete it, or Back to return to the list:"
    ]
    lines.extend(_fixaword_list_lines(entries))
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                f"Remove {i}: {_fixaword_entry_label(entry)}"[:60],
                callback_data=f"fwd:{entry.id}",
            )
        ]
        for i, entry in enumerate(entries, start=1)
    ]
    rows.append([InlineKeyboardButton("Back", callback_data="fwb")])
    return "\n".join(lines)[:4000], InlineKeyboardMarkup(rows)


async def cmd_fixaword_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    entries = list_fixaword_entries(config.FIXAWORD_DIR, update.effective_user.id)
    if not entries:
        await update.message.reply_text(
            "No saved articles yet. After audio is generated, tap "
            "Add article to Fix a Word list."
        )
        return
    text, markup = _fixaword_list_message(entries[:30])
    await update.message.reply_text(text, reply_markup=markup)


async def _send_fixaword_entry(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, entry: FixAWordEntry
) -> None:
    title = _fixaword_entry_label(entry)
    # Audio first so you can listen while the text follows.
    header = []
    if entry.url:
        header.append(f"URL: {entry.url}")
    if entry.title:
        header.append(f"Title: {entry.title}")
    if header:
        await context.bot.send_message(chat_id, "\n".join(header))

    source_domain = registrable_domain_from_url(entry.url) if entry.url else None
    performer = domain_to_display_name(source_domain, fallback="News Catcher")
    paths = entry.audio_paths
    total = len(paths)
    if not paths:
        await context.bot.send_message(chat_id, "(No audio was saved for this article.)")
    for i, path in enumerate(paths, start=1):
        part_title = f"{title[:64]} ({i}/{total})" if total > 1 else title[:64]
        with path.open("rb") as audio_file:
            await _send_audio(
                context,
                chat_id,
                InputFile(
                    audio_file,
                    filename=telegram_audio_filename(
                        source_domain, entry.title, part=i, total=total
                    ),
                ),
                title=part_title,
                performer=performer,
            )

    for msg in _format_article_chunks(
        format_paragraphs_for_telegram(entry.read_text()),
        config.TELEGRAM_CHUNK_CHARS,
    ):
        try:
            await context.bot.send_message(chat_id, msg, parse_mode="HTML")
        except TelegramError:
            await context.bot.send_message(chat_id, msg)

    await context.bot.send_message(
        chat_id,
        "Tap Fix a word to correct a pronunciation in this article.",
        reply_markup=_fixaword_entry_keyboard(entry.id),
    )


def _fixaword_callback_datas(query) -> list[str]:
    if not query.message or not query.message.reply_markup:
        return []
    return [
        btn.callback_data or ""
        for row in query.message.reply_markup.inline_keyboard
        for btn in row
    ]


async def on_fixaword_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Fix a Word: add, get, fix, regenerate, remove menu/picker/delete, back."""
    query = update.callback_query
    if not query or not query.data or not update.effective_user:
        return
    user_id = update.effective_user.id
    if not _allowed_user(user_id):
        await query.answer("Not authorized.", show_alert=True)
        return
    chat_id = _action_chat_id(update)
    if chat_id is None:
        return
    _purge_expired_pending()
    action, _, ref = query.data.partition(":")

    if action == "fwa":
        pending = PENDING_FIXAWORD_ADD.get(ref)
        if pending is None:
            await query.answer("This button expired. Generate the audio again.", show_alert=True)
            return
        if pending.user_id != user_id:
            await query.answer("Not your request.", show_alert=True)
            return
        await query.answer()
        PENDING_FIXAWORD_ADD.pop(ref, None)
        speak_only = load_user_settings(
            config.USER_SETTINGS_FILE, user_id
        ).speak_only
        try:
            await query.edit_message_reply_markup(
                reply_markup=_after_audio_keyboard(include_read_article=speak_only)
            )
        except TelegramError:
            pass
        try:
            entry, created = await asyncio.to_thread(
                add_fixaword_entry,
                config.FIXAWORD_DIR,
                user_id,
                pending.url,
                pending.title,
                pending.text,
                pending.audio_paths,
            )
        except OSError as e:
            logger.exception("fixaword save failed")
            await _bot_send_text(update, context, f"Could not save: {e}", chat_id=chat_id)
            return
        note = "Added to" if created else "Updated in"
        extra = "" if entry.audio_paths else "\n(The audio file was no longer on disk; saved the article only.)"
        await _bot_send_text(
            update,
            context,
            f"{note} your Fix a Word list: {_fixaword_entry_label(entry)}\n"
            f"Folder: {entry.folder}\nGet it back anytime with /fixaword_list.{extra}",
            chat_id=chat_id,
        )
        return

    if action in ("fwm", "fwb"):
        entries = list_fixaword_entries(config.FIXAWORD_DIR, user_id)[:30]
        await query.answer()
        try:
            if not entries:
                await query.edit_message_text("The Fix a Word list is empty.")
            elif action == "fwm":
                text, markup = _fixaword_remove_picker_message(entries)
                await query.edit_message_text(text, reply_markup=markup)
            else:
                text, markup = _fixaword_list_message(entries)
                await query.edit_message_text(text, reply_markup=markup)
        except TelegramError:
            pass
        return

    entry = get_fixaword_entry(config.FIXAWORD_DIR, user_id, ref)
    if entry is None:
        await query.answer("That article is no longer on your list.", show_alert=True)
        return

    if action == "fwd":
        label = _fixaword_entry_label(entry)
        datas = _fixaword_callback_datas(query)
        in_remove_picker = any(d == "fwb" for d in datas)
        await asyncio.to_thread(remove_fixaword_entry, config.FIXAWORD_DIR, user_id, ref)
        remaining = list_fixaword_entries(config.FIXAWORD_DIR, user_id)[:30]
        await query.answer(f"Removed: {label}")
        try:
            if in_remove_picker and remaining:
                text, markup = _fixaword_remove_picker_message(remaining)
                await query.edit_message_text(text, reply_markup=markup)
            elif in_remove_picker:
                await query.edit_message_text(
                    f"Removed: {label}\n\nThe Fix a Word list is empty."
                )
            else:
                await query.edit_message_reply_markup(reply_markup=None)
                await _bot_send_text(
                    update,
                    context,
                    f"Removed from your Fix a Word list: {label}",
                    chat_id=chat_id,
                )
        except TelegramError:
            pass
        return

    await query.answer()

    if action == "fwg":
        try:
            await _send_fixaword_entry(context, chat_id, entry)
        except (OSError, TelegramError) as e:
            logger.exception("fixaword send failed")
            await _bot_send_text(update, context, f"Could not send: {e}", chat_id=chat_id)
    elif action == "fwf":
        try:
            text = entry.read_text()
        except OSError as e:
            await _bot_send_text(update, context, f"Could not read article: {e}", chat_id=chat_id)
            return
        await _start_word_fix_prompt(
            context,
            user_id=user_id,
            chat_id=chat_id,
            article=(entry.title, text),
        )
    elif action == "fwr":
        try:
            text = entry.read_text()
        except OSError as e:
            await _bot_send_text(update, context, f"Could not read article: {e}", chat_id=chat_id)
            return
        # _run_speak reads the cached "last article"; point it at this one.
        save_last_article(
            config.ARTICLE_CACHE_DIR, user_id, entry.url, entry.title, text
        )
        _schedule_speak(update, context)


async def _answer_research_question(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    chat: PendingResearchChat,
    question: str,
) -> None:
    if not update.message:
        return
    from briefing.synthesize import ArticleSnippet

    await update.message.reply_text("Thinking…")
    sources = [
        ArticleSnippet(
            title=title,
            url=url,
            source=urlparse(url).hostname or "",
            text="",
        )
        for title, url in zip(chat.source_titles, chat.source_urls)
    ]
    try:
        answer, warning = await asyncio.to_thread(
            answer_research_followup,
            topic=chat.topic,
            headline=chat.headline,
            article_body=chat.article_body,
            sources=sources,
            question=question,
            conversation_history=chat.history,
        )
    except Exception as exc:
        logger.exception("research follow-up failed")
        await update.message.reply_text(f"Could not answer that: {exc}")
        return
    if warning:
        await update.message.reply_text(warning)
    chat.history.append((question, answer))
    chat.expires_monotonic = time.monotonic() + _RESEARCH_CHAT_TTL
    PENDING_RESEARCH_CHAT[chat.user_id] = chat
    for msg in _format_article_chunks(answer, config.TELEGRAM_CHUNK_CHARS):
        try:
            await update.message.reply_text(msg)
        except TelegramError:
            await update.message.reply_text(msg)


async def _handle_pending_command_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE, text: str
) -> bool:
    if not update.effective_user or not update.message:
        return False
    user_id = update.effective_user.id
    pending = _pending_command_get(user_id)
    if pending is None:
        return False
    if text.startswith("/"):
        await update.message.reply_text(
            "Still finishing that command. Reply with plain text, or send /nevermind to cancel."
        )
        return True

    command = pending.command
    step = pending.step

    if command == "research" and step == "awaiting_topic":
        if not text.strip():
            await update.message.reply_text("Please send a topic or Google News Full Coverage link.")
            return True
        _pending_command_clear(user_id)
        await _prompt_research_article_count(update, context, query=text.strip())
        return True

    if command == "speak" and step == "awaiting_phrase":
        _pending_command_clear(user_id)
        await _run_speak_phrase(update, context, text)
        return True

    if command == "pronounce" and step == "awaiting_word":
        _pending_command_clear(user_id)
        context.args = [text.strip()]
        await cmd_pronounce(update, context)
        return True

    if command == "add_pronunciation" and step == "awaiting_from":
        from_text = text.strip()
        if not from_text:
            await update.message.reply_text("Send the word or phrase to replace.")
            return True
        _pending_command_put(
            user_id,
            "add_pronunciation",
            step="awaiting_to",
            data={"from_text": from_text},
        )
        await update.message.reply_text(f"How should {from_text!r} be pronounced?")
        return True

    if command == "add_pronunciation" and step == "awaiting_to":
        from_text = str(pending.data.get("from_text") or "").strip()
        to_text = text.strip()
        if not from_text or not to_text:
            _pending_command_clear(user_id)
            await update.message.reply_text("Session expired. Send /add_pronunciation again.")
            return True
        _pending_command_clear(user_id)
        context.args = [from_text, to_text]
        await cmd_add_pronunciation(update, context)
        return True

    if command == "find_pronunciation" and step == "awaiting_query":
        _pending_command_clear(user_id)
        context.args = text.split()
        await cmd_find_pronunciation(update, context)
        return True

    if command == "delete_pronunciation" and step == "awaiting_from":
        _pending_command_clear(user_id)
        context.args = text.split()
        await cmd_delete_pronunciation(update, context)
        return True

    if command in {"add_domain", "remove_domain"} and step == "awaiting_pin":
        if text.strip() != config.ADMIN_PIN:
            await update.message.reply_text("Invalid PIN. Try again or send /nevermind.")
            return True
        _pending_command_put(
            user_id, command, step="awaiting_domain", data={"pin": text.strip()}
        )
        await update.message.reply_text("Which domain?")
        return True

    if command == "add_domain" and step == "awaiting_domain":
        _pending_command_clear(user_id)
        context.args = [text.strip()] if not config.ADMIN_PIN else [config.ADMIN_PIN, text.strip()]
        await cmd_add_domain(update, context)
        return True

    if command == "remove_domain" and step == "awaiting_domain":
        _pending_command_clear(user_id)
        context.args = [text.strip()] if not config.ADMIN_PIN else [config.ADMIN_PIN, text.strip()]
        await cmd_remove_domain(update, context)
        return True

    if command == "watch_add" and step == "awaiting_website":
        domain = domain_hint_from_user_input(text)
        if not domain or not is_valid_registrable_domain(domain):
            await update.message.reply_text(
                "That doesn't look like a valid domain. Try hackaday.com"
            )
            return True
        domain = normalize_registrable_hint(domain)
        _pending_command_put(
            user_id,
            "watch_add",
            step="awaiting_interval",
            data={"domain": domain},
        )
        await update.message.reply_text(
            f"How often should I check {domain}?",
            reply_markup=_watch_interval_keyboard(prefix="wa"),
        )
        return True

    if command == "watch_remove" and step == "awaiting_website":
        domain = domain_hint_from_user_input(text)
        if not domain:
            await update.message.reply_text("Could not parse domain.")
            return True
        domain = normalize_registrable_hint(domain)
        _pending_command_clear(user_id)
        context.args = [domain]
        await cmd_watch_remove(update, context)
        return True

    if command == "watch_interval" and step == "awaiting_website":
        domain = domain_hint_from_user_input(text)
        if not domain:
            await update.message.reply_text("Could not parse domain.")
            return True
        domain = normalize_registrable_hint(domain)
        _pending_command_put(
            user_id,
            "watch_interval",
            step="awaiting_interval",
            data={"domain": domain},
        )
        await update.message.reply_text(
            f"How often should I check {domain}?",
            reply_markup=_watch_interval_keyboard(prefix="wi"),
        )
        return True

    if command == "fix_403" and step == "awaiting_domain":
        _pending_command_clear(user_id)
        context.args = text.split()
        await cmd_fix_403(update, context)
        return True

    if command == "remove_bad_domain" and step == "awaiting_domain":
        _pending_command_clear(user_id)
        context.args = text.split()
        await cmd_remove_bad_domain(update, context)
        return True

    if command == "override_bad_domain" and step == "awaiting_domain":
        _pending_command_clear(user_id)
        context.args = text.split()
        await cmd_override_bad_domain(update, context)
        return True

    if command == "strip_rule" and step == "awaiting_website":
        domain = normalize_site_key(text) or domain_hint_from_user_input(text)
        if not domain or not is_valid_registrable_domain(domain):
            await update.message.reply_text(
                "That doesn't look like a website. Try electrek.co"
            )
            return True
        domain = normalize_registrable_hint(domain)
        if not domain_is_watchlisted(domain):
            watched = ", ".join(sorted(watchlist_domains())) or "(none)"
            await update.message.reply_text(
                f"{domain} is not on your blog watchlist.\n"
                "Strip rules only apply to watched sites for now.\n"
                f"Currently watching: {watched}\n\n"
                "Add it with /watch_add first, then /strip_rule again."
            )
            return True
        _pending_command_put(
            user_id,
            "strip_rule",
            step="awaiting_action",
            data={"domain": domain},
        )
        await update.message.reply_text(
            f"Configure strip rules for {domain}. Reply with one of:\n\n"
            "• italic — drop trailing wholly-italic paragraphs (Electrek-style ads)\n"
            "• a CSS selector — e.g. .disclaimer-affiliate\n"
            "• done — finish\n\n"
            "Send /nevermind to cancel."
        )
        return True

    if command == "strip_rule" and step == "awaiting_action":
        domain = str(pending.data.get("domain") or "").strip()
        if not domain:
            _pending_command_clear(user_id)
            await update.message.reply_text("Session expired. Send /strip_rule again.")
            return True
        reply = text.strip()
        low = reply.casefold()
        if low in {"done", "finish", "ok"}:
            _pending_command_clear(user_id)
            rules = load_strip_rules().get(domain)
            if rules is None:
                await update.message.reply_text(f"No strip rules saved for {domain}.")
            else:
                await update.message.reply_text(_format_strip_rules_summary(domain, rules))
            return True
        if low in {"italic", "trailing italic", "emphasis"}:
            rules = set_trailing_emphasis(domain, True)
            await update.message.reply_text(
                f"Enabled trailing-italic stripping for {domain}.\n\n"
                "Add a CSS selector next, or reply done.\n"
                f"Current: {_format_strip_rules_summary(domain, rules)}"
            )
            return True
        # Treat as CSS selector
        try:
            added = add_html_selector(domain, reply)
        except ValueError as e:
            await update.message.reply_text(str(e))
            return True
        rules = load_strip_rules().get(domain)
        verb = "Added" if added else "Already had"
        await update.message.reply_text(
            f"{verb} selector {reply!r} for {domain}.\n"
            "Add another, reply italic, or done.\n\n"
            + (
                _format_strip_rules_summary(domain, rules)
                if rules
                else "(no rules)"
            )
        )
        return True

    if command == "remove_strip_rule" and step == "awaiting_website":
        domain = normalize_site_key(text) or domain_hint_from_user_input(text)
        if not domain:
            await update.message.reply_text("Could not parse domain.")
            return True
        domain = normalize_registrable_hint(domain)
        _pending_command_clear(user_id)
        if remove_site_rules(domain):
            await update.message.reply_text(f"Removed all strip rules for {domain}.")
        else:
            await update.message.reply_text(f"No strip rules found for {domain}.")
        return True

    if command == "clickbaitdeflate" and step == "awaiting_url":
        url = _extract_first_url(text)
        if not url:
            await update.message.reply_text(
                "Please send a URL (https://…), or /nevermind to cancel."
            )
            return True
        _pending_command_clear(user_id)
        await _deliver_clickbaitdeflate(
            update, context, url, offer_add_to_list=True
        )
        return True

    if command == "remove_clickbaitdeflate" and step == "awaiting_domain":
        domain = domain_hint_from_user_input(text)
        if not domain:
            await update.message.reply_text("Could not parse domain.")
            return True
        _pending_command_clear(user_id)
        context.args = [domain]
        await cmd_remove_clickbaitdeflate(update, context)
        return True

    return False


def _format_strip_rules_summary(domain: str, rules: SiteStripRules) -> str:
    lines = [f"{domain}:"]
    lines.append(
        f"  trailing italic: {'on' if rules.drop_trailing_emphasis_paragraphs else 'off'}"
    )
    if rules.html_selectors:
        lines.append("  CSS selectors:")
        for sel in rules.html_selectors:
            lines.append(f"    • {sel}")
    else:
        lines.append("  CSS selectors: (none)")
    return "\n".join(lines)


async def cmd_strip_rule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    watched = sorted(watchlist_domains())
    _pending_command_put(
        update.effective_user.id, "strip_rule", step="awaiting_website"
    )
    hint = ", ".join(watched) if watched else "(none yet — /watch_add a blog first)"
    await update.message.reply_text(
        "Which watched website should get ad/disclaimer strip rules?\n\n"
        f"Watchlist: {hint}\n\n"
        "Send /nevermind to cancel."
    )


async def cmd_list_strip_rules(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    rules = load_strip_rules()
    if not rules:
        await update.message.reply_text(
            "No strip rules yet. Electrek is seeded in data/article_strip_rules.json "
            "when present. Use /strip_rule to configure a watched site."
        )
        return
    watched = watchlist_domains()
    blocks = []
    for domain, site_rules in sorted(rules.items()):
        active = "active" if domain in watched or domain_is_watchlisted(domain) else "inactive (not on watchlist)"
        blocks.append(
            _format_strip_rules_summary(domain, site_rules) + f"\n  status: {active}"
        )
    await update.message.reply_text(
        "Article strip rules (apply only while the site is on /watch_list):\n\n"
        + "\n\n".join(blocks)
    )


async def cmd_remove_strip_rule(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    args = context.args or []
    if args:
        domain = normalize_site_key(args[0]) or domain_hint_from_user_input(args[0])
        if not domain:
            await update.message.reply_text("Could not parse domain.")
            return
        if remove_site_rules(domain):
            await update.message.reply_text(f"Removed all strip rules for {domain}.")
        else:
            await update.message.reply_text(f"No strip rules found for {domain}.")
        return
    _pending_command_put(
        update.effective_user.id, "remove_strip_rule", step="awaiting_website"
    )
    await update.message.reply_text(
        "Which website's strip rules should I remove?\n\nSend /nevermind to cancel."
    )


async def on_research_config_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.data or not update.effective_user:
        return
    if not _allowed_user(update.effective_user.id):
        await query.answer("Not authorized.", show_alert=True)
        return
    data = query.data
    user_id = update.effective_user.id
    pending = _pending_command_get(user_id)
    if pending is None or pending.command != "research":
        await query.answer("Session expired. Send /research again.", show_alert=True)
        return

    if data.startswith("rc:"):
        try:
            count = int(data[3:])
        except ValueError:
            await query.answer("Invalid choice.", show_alert=True)
            return
        if count not in (10, 25, 50):
            await query.answer("Invalid choice.", show_alert=True)
            return
        query_text = str(pending.data.get("query") or "").strip()
        if not query_text:
            await query.answer("Session expired.", show_alert=True)
            return
        await query.answer()
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        await _prompt_research_length(
            update, context, query=query_text, max_articles=count
        )
        return

    if data.startswith("rl:"):
        key = data[3:]
        preset = RESEARCH_LENGTH_PRESETS.get(key)
        if preset is None:
            await query.answer("Invalid choice.", show_alert=True)
            return
        query_text = str(pending.data.get("query") or "").strip()
        try:
            max_articles = int(pending.data.get("max_articles") or 10)
        except (TypeError, ValueError):
            max_articles = 10
        if not query_text:
            await query.answer("Session expired.", show_alert=True)
            return
        label, words = preset
        opts = ResearchOptions(
            max_articles=max_articles,
            target_words=words,
            length_label=label,
        ).normalized()
        _pending_command_clear(user_id)
        await query.answer()
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        chat_id = _action_chat_id(update)
        if chat_id is not None:
            await context.bot.send_message(
                chat_id,
                f"Starting research on {query_text!r} "
                f"({opts.max_articles} articles, {opts.length_label})…",
            )
        _schedule_research(update, context, query_text, options=opts)


async def on_watch_interval_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.data or not update.effective_user:
        return
    if not _allowed_user(update.effective_user.id):
        await query.answer("Not authorized.", show_alert=True)
        return
    data = query.data
    user_id = update.effective_user.id
    pending = _pending_command_get(user_id)
    if pending is None:
        await query.answer("Session expired.", show_alert=True)
        return

    if data.startswith("wa:"):
        if pending.command != "watch_add" or pending.step != "awaiting_interval":
            await query.answer("Session expired.", show_alert=True)
            return
        domain = str(pending.data.get("domain") or "")
        choice = data[3:]
    elif data.startswith("wi:"):
        if pending.command != "watch_interval" or pending.step != "awaiting_interval":
            await query.answer("Session expired.", show_alert=True)
            return
        domain = str(pending.data.get("domain") or "")
        choice = data[3:]
    else:
        return

    if not domain:
        await query.answer("Session expired.", show_alert=True)
        return

    if choice == "default":
        minutes = _watch_interval_default()
    else:
        try:
            minutes = normalize_check_interval(int(choice))
        except ValueError:
            await query.answer("Invalid interval.", show_alert=True)
            return

    _pending_command_clear(user_id)
    await query.answer()
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass

    if data.startswith("wa:"):
        await _commit_watch_add(update, context, domain, minutes)
        return

    site = set_interval(config.WATCHLIST_FILE, domain, minutes)
    chat_id = _action_chat_id(update)
    if chat_id is None:
        return
    if site is None:
        await context.bot.send_message(chat_id, f"{domain} is not on the watchlist.")
    else:
        await context.bot.send_message(
            chat_id,
            f"{domain} will be checked every {site.check_interval_minutes} minutes.",
        )


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message or not update.message.text:
        return
    _purge_expired_pending()
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized to use this bot.")
        return

    text = update.message.text.strip()
    if is_speak_phrase(text):
        _schedule_speak(update, context)
        return
    if is_save_to_disk_phrase(text):
        await _handle_save_to_disk_request(update, context)
        return

    user_id = update.effective_user.id
    if await _handle_pending_command_message(update, context, text):
        return

    pending_elim = _pending_eliminate_phrase_get(user_id)
    if pending_elim is not None:
        if text.startswith("/"):
            await update.message.reply_text(
                "Still setting up a phrase filter. Reply with plain text, "
                "or send /nevermind to cancel."
            )
            return
        if pending_elim.step == "awaiting_website":
            domain = normalize_site_key(text)
            if not domain or not is_valid_registrable_domain(domain):
                await update.message.reply_text(
                    "That doesn't look like a website. Try foxnews.com "
                    "(or paste a URL from the site).\n\n"
                    "Send /nevermind to cancel."
                )
                return
            _pending_eliminate_phrase_put(
                user_id, domain=domain, step="awaiting_phrase"
            )
            await update.message.reply_text(
                f"What phrase should I strip from {domain} articles?\n\n"
                "Example: CLICK HERE TO DOWNLOAD THE FOX NEWS APP\n\n"
                "Send /nevermind to cancel."
            )
            return
        if not pending_elim.domain:
            _pending_eliminate_phrase_clear(user_id)
            await update.message.reply_text(
                "Session expired. Send /eliminate_phrase to start again."
            )
            return
        _pending_eliminate_phrase_clear(user_id)
        await _commit_eliminate_phrase(update, pending_elim.domain, text)
        return

    pending_speak = _pending_speak_phrase_get(user_id)
    if pending_speak is not None:
        if text.startswith("/") and not text.lower().startswith("/speak"):
            await update.message.reply_text(
                "Waiting for a test sentence. Reply with plain text or /speak <phrase>."
            )
            return
        phrase = text
        if text.lower().startswith("/speak"):
            parts = text.split(None, 1)
            phrase = parts[1].strip() if len(parts) > 1 else ""
        if not phrase:
            await update.message.reply_text(
                "Send a sentence to test, e.g.\n/speak The meeting starts at 5 a.m."
            )
            return
        _pending_speak_phrase_clear(user_id)
        await _run_speak_phrase(update, context, phrase)
        return

    pending_word = _pending_word_fix_get(user_id)
    if pending_word is not None:
        if pending_word.step == "awaiting_feedback":
            if not text or text.startswith("/"):
                await update.message.reply_text(
                    "Send plain-text feedback for Ollama (what sounded wrong, what to try)."
                )
                return
            if not pending_word.from_text:
                _pending_word_fix_clear(user_id)
                return
            article_context = _article_context_snippet(
                pending_word.article_title,
                pending_word.article_text or "",
                pending_word.from_text,
            )
            await _run_word_fix_for_text(
                update,
                context,
                from_text=pending_word.from_text,
                article_context=article_context,
                article_title=pending_word.article_title,
                article_text=pending_word.article_text,
                user_feedback=text,
                avoid_spellings=pending_word.tried_spellings,
            )
            return

        if pending_word.step == "awaiting_custom_spelling":
            spelling = text.strip()
            if not spelling or spelling.startswith("/"):
                await update.message.reply_text(
                    "Send your spelling as plain text (e.g. ay em for a.m.)."
                )
                return
            if not pending_word.from_text:
                _pending_word_fix_clear(user_id)
                return
            tried = list(pending_word.tried_spellings)
            if spelling not in tried:
                tried.append(spelling)
            await _send_pronunciation_samples(
                context,
                chat_id=update.effective_chat.id,
                user_id=user_id,
                from_text=pending_word.from_text,
                alternatives=[spelling],
            )
            await _send_word_fix_followup(
                context,
                chat_id=update.effective_chat.id,
                user_id=user_id,
                article_title=pending_word.article_title,
                article_text=pending_word.article_text,
                from_text=pending_word.from_text,
                tried_spellings=tried,
                message=f"Your spelling for {pending_word.from_text!r}. Tap Save if it sounds right.",
            )
            return

        if pending_word.step == "after_samples":
            await update.message.reply_text(
                "Tap Retry, Send feedback, or My spelling on the message above, "
                "or send /nevermind to cancel and wait for the next URL."
            )
            return

        if pending_word.step == "awaiting_word":
            word = text.strip()
            if not word or word.startswith("/"):
                await update.message.reply_text(
                    "Send the word or phrase to fix (plain text, not a command)."
                )
                return
            article_context = _article_context_snippet(
                pending_word.article_title,
                pending_word.article_text or "",
                word,
            )
            await _run_word_fix_for_text(
                update,
                context,
                from_text=word,
                article_context=article_context,
                article_title=pending_word.article_title,
                article_text=pending_word.article_text,
            )
            return

    url = _extract_first_url(text)
    if not url:
        research_chat = _pending_research_chat_get(user_id)
        if research_chat and not text.startswith("/"):
            await _answer_research_question(update, context, research_chat, text)
        return

    _pending_word_fix_clear(user_id)
    _pending_speak_phrase_clear(user_id)
    _pending_eliminate_phrase_clear(user_id)
    _pending_command_clear(user_id)
    _pending_research_chat_clear(user_id)
    if is_google_news_coverage_url(url):
        await _prompt_research_article_count(update, context, query=url)
        return
    host = (urlparse(url).hostname or "").lower()
    clickbait_domains = load_clickbait_domains(config.CLICKBAITDEFLATE_FILE)
    if host and host_allowed(host, clickbait_domains):
        await _deliver_clickbaitdeflate(
            update, context, url, offer_add_to_list=False
        )
        return
    await _deliver_user_url_fetch(update, context, url, offer_domain_prompt=True)


async def _commit_eliminate_phrase(
    update: Update, domain: str, phrase: str
) -> None:
    if not update.message:
        return
    try:
        added = add_eliminate_phrase(domain, phrase)
    except ValueError as e:
        await update.message.reply_text(str(e))
        return
    path = config.ELIMINATE_PHRASES_FILE.resolve()
    if added:
        await update.message.reply_text(
            f"Will strip this phrase from {domain} articles:\n{phrase}\n\nSaved to {path}"
        )
    else:
        await update.message.reply_text(
            f"That phrase is already listed for {domain}."
        )


async def cmd_eliminate_phrase(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    _pending_eliminate_phrase_put(
        update.effective_user.id, domain=None, step="awaiting_website"
    )
    await update.message.reply_text(
        "What website should this phrase be removed from?\n\n"
        "Example: foxnews.com\n\n"
        "Send /nevermind to cancel."
    )


async def cmd_list_eliminate_phrases(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    args = context.args or []
    sites = load_eliminate_phrases()
    filter_domain: str | None = None
    if args:
        filter_domain = normalize_site_key(args[0])
        if not filter_domain:
            await update.message.reply_text("Could not parse that website.")
            return
        sites = {filter_domain: sites.get(filter_domain, [])} if filter_domain in sites else {}
    if not sites:
        if filter_domain:
            await update.message.reply_text(f"No eliminated phrases for {filter_domain}.")
        else:
            await update.message.reply_text(
                "No eliminated phrases yet. Add one with /eliminate_phrase."
            )
        return

    lines: list[str] = ["Eliminated phrases:"]
    rows: list[InlineKeyboardButton] = []
    for domain, phrases in sorted(sites.items()):
        lines.append(f"\n{domain}")
        for i, phrase in enumerate(phrases, start=1):
            preview = phrase if len(phrase) <= 80 else phrase[:77] + "…"
            lines.append(f"  {i}. {preview}")
            token = _pending_eliminate_delete_put(
                update.effective_user.id, domain, phrase
            )
            label = f"Delete {domain} #{i}"
            if len(label) > 64:
                label = f"Delete #{i}"
            rows.append(InlineKeyboardButton(label, callback_data=f"ed:{token}"))
    await update.message.reply_text(
        "\n".join(lines),
        reply_markup=(
            InlineKeyboardMarkup(_two_column_rows(rows)) if rows else None
        ),
    )


async def cmd_remove_eliminate_phrase(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text(
            "Usage: /remove_eliminate_phrase <website> <phrase>\n"
            "Or /list_eliminate_phrases and tap Delete."
        )
        return
    domain = normalize_site_key(args[0])
    if not domain:
        await update.message.reply_text("Could not parse that website.")
        return
    phrase = " ".join(args[1:]).strip()
    try:
        removed = remove_eliminate_phrase(domain, phrase)
    except ValueError as e:
        await update.message.reply_text(str(e))
        return
    if removed:
        await update.message.reply_text(f"Removed phrase from {domain}:\n{phrase}")
    else:
        await update.message.reply_text(
            f"No matching phrase for {domain}. Use /list_eliminate_phrases."
        )


async def on_eliminate_delete_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.data or not update.effective_user:
        return
    if not _allowed_user(update.effective_user.id):
        await query.answer("Not authorized.", show_alert=True)
        return
    if not query.data.startswith("ed:"):
        return
    pending = _pending_eliminate_delete_get(query.data[3:])
    if pending is None:
        await query.answer("Expired. Run /list_eliminate_phrases again.", show_alert=True)
        return
    if pending.user_id != update.effective_user.id:
        await query.answer("Not your request.", show_alert=True)
        return
    await query.answer()
    PENDING_ELIMINATE_DELETE.pop(query.data[3:], None)
    try:
        removed = remove_eliminate_phrase(pending.domain, pending.phrase)
    except ValueError as e:
        await query.edit_message_text(str(e))
        return
    if removed:
        await query.edit_message_text(
            f"Removed phrase from {pending.domain}:\n{pending.phrase}"
        )
    else:
        await query.edit_message_text("That phrase was already gone.")


def _watch_interval_default() -> int:
    return normalize_check_interval(
        int(
            getattr(
                config,
                "WATCHLIST_DEFAULT_INTERVAL_MINUTES",
                DEFAULT_CHECK_INTERVAL_MINUTES,
            )
        )
    )


async def _commit_watch_add(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    domain: str,
    interval: int,
) -> None:
    existing = get_site(config.WATCHLIST_FILE, domain)
    site = WatchedSite(
        domain=domain,
        check_interval_minutes=interval,
        feed_url=existing.feed_url if existing else None,
        last_checked_at=existing.last_checked_at if existing else 0.0,
        posts=list(existing.posts) if existing else [],
    )
    upsert_site(config.WATCHLIST_FILE, site)

    approved = load_domains(config.DOMAINS_FILE)
    if domain not in approved:
        approved.add(domain)
        save_domains(config.DOMAINS_FILE, approved)

    await _reply_on_chat(
        update,
        context,
        f"Watching {domain} every {site.check_interval_minutes} minutes "
        f"(clock-aligned).\n"
        f"Also added to approved domains if needed.\n"
        f"Saved to {config.WATCHLIST_FILE.resolve()}\n\n"
        "First check seeds recent posts without notifications. "
        "Use /watch_check to poll now.",
    )


async def cmd_watch_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    if not config.WATCHLIST_ENABLED:
        await update.message.reply_text("Watchlist is disabled (WATCHLIST_ENABLED=0).")
        return
    args = context.args or []
    if not args:
        _pending_command_put(
            update.effective_user.id, "watch_add", step="awaiting_website"
        )
        await update.message.reply_text(
            "Which website should I watch for new posts?\n\n"
            "Example: hackaday.com\n\n"
            "Send /nevermind to cancel."
        )
        return

    domain = domain_hint_from_user_input(args[0])
    if not domain or not is_valid_registrable_domain(domain):
        await update.message.reply_text(
            "Could not parse a domain. Try: /watch_add example.com"
        )
        return
    domain = normalize_registrable_hint(domain)

    if len(args) == 1:
        _pending_command_put(
            update.effective_user.id,
            "watch_add",
            step="awaiting_interval",
            data={"domain": domain},
        )
        await update.message.reply_text(
            f"How often should I check {domain}?",
            reply_markup=_watch_interval_keyboard(prefix="wa"),
        )
        return

    interval = _watch_interval_default()
    if len(args) >= 2:
        try:
            interval = normalize_check_interval(int(args[1]))
        except ValueError:
            await update.message.reply_text(
                "Interval must be 15, 30, or a multiple of 60 minutes."
            )
            return

    await _commit_watch_add(update, context, domain, interval)


async def cmd_watch_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    sites = load_watchlist(config.WATCHLIST_FILE)
    if not sites:
        await update.message.reply_text(
            "No watched sites. Add one with /watch_add example.com"
        )
        return
    lines = ["Watched blogs:"]
    if config.WATCHLIST_DND_ENABLED:
        lines.append(
            "Do not disturb: "
            f"{format_quiet_hours(config.WATCHLIST_DND_START_HOUR, config.WATCHLIST_DND_END_HOUR)} "
            "(local time)"
        )
    for site in sites:
        feed = site.feed_url or "(auto-discover)"
        lines.append(
            f"• {site.domain} — every {site.check_interval_minutes} min, "
            f"{len(site.posts)} recent titles remembered\n  feed: {feed}"
        )
    await update.message.reply_text("\n".join(lines))


async def cmd_watch_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    args = context.args or []
    if not args:
        _pending_command_put(
            update.effective_user.id, "watch_remove", step="awaiting_website"
        )
        await update.message.reply_text(
            "Which website should I stop watching?\n\nSend /nevermind to cancel."
        )
        return
    domain = domain_hint_from_user_input(args[0])
    if not domain:
        await update.message.reply_text("Could not parse domain.")
        return
    domain = normalize_registrable_hint(domain)
    if remove_site(config.WATCHLIST_FILE, domain):
        await update.message.reply_text(f"Stopped watching {domain}.")
    else:
        await update.message.reply_text(f"{domain} is not on the watchlist.")


async def cmd_watch_interval(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    args = context.args or []
    if len(args) < 2:
        if not args:
            _pending_command_put(
                update.effective_user.id, "watch_interval", step="awaiting_website"
            )
            await update.message.reply_text(
                "Which watched website should I change?\n\nSend /nevermind to cancel."
            )
            return
        domain = domain_hint_from_user_input(args[0])
        if not domain:
            await update.message.reply_text("Could not parse domain.")
            return
        domain = normalize_registrable_hint(domain)
        _pending_command_put(
            update.effective_user.id,
            "watch_interval",
            step="awaiting_interval",
            data={"domain": domain},
        )
        await update.message.reply_text(
            f"How often should I check {domain}?",
            reply_markup=_watch_interval_keyboard(prefix="wi"),
        )
        return
    domain = domain_hint_from_user_input(args[0])
    if not domain:
        await update.message.reply_text("Could not parse domain.")
        return
    domain = normalize_registrable_hint(domain)
    try:
        minutes = normalize_check_interval(int(args[1]))
    except ValueError:
        await update.message.reply_text(
            "Minutes must be 15, 30, or a multiple of 60."
        )
        return
    site = set_interval(config.WATCHLIST_FILE, domain, minutes)
    if site is None:
        await update.message.reply_text(f"{domain} is not on the watchlist.")
        return
    await update.message.reply_text(
        f"{domain} will be checked every {site.check_interval_minutes} minutes."
    )


async def cmd_watch_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not _allowed_user(update.effective_user.id):
        await update.message.reply_text("You are not authorized.")
        return
    if not config.WATCHLIST_ENABLED:
        await update.message.reply_text("Watchlist is disabled.")
        return
    await update.message.reply_text("Checking watched sites now…")
    await _run_watchlist_checks(context.application, force=True)


async def _notify_watch_digest(
    app: Application,
    *,
    user_id: int,
    site_domain: str,
    posts: list[CandidatePost],
) -> None:
    if not posts:
        return
    token = _pending_watch_post_put(user_id, site_domain, posts)
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Read", callback_data=f"wr:{token}"),
                InlineKeyboardButton("Speak", callback_data=f"ws:{token}"),
            ]
        ]
    )
    text = format_site_digest(site_domain, posts)
    try:
        await app.bot.send_message(
            chat_id=user_id,
            text=text,
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except TelegramError as e:
        logger.warning("Watch notify failed for user %s: %s", user_id, e)


def _watch_post_picker_keyboard(token: str, posts: list[CandidatePost]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for i, _post in enumerate(posts):
        row.append(InlineKeyboardButton(str(i + 1), callback_data=f"wp:{token}:{i}"))
        if len(row) == 5:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("ALL", callback_data=f"wp:{token}:a")])
    return InlineKeyboardMarkup(rows)


async def _run_watchlist_checks(app: Application, *, force: bool = False) -> None:
    if not config.WATCHLIST_ENABLED:
        return
    if (
        not force
        and config.WATCHLIST_DND_ENABLED
        and is_quiet_hours(
            config.WATCHLIST_DND_START_HOUR,
            config.WATCHLIST_DND_END_HOUR,
        )
    ):
        return
    sites = load_watchlist(config.WATCHLIST_FILE)
    if not sites:
        return
    client: httpx.AsyncClient | None = app.bot_data.get("http_client")
    if client is None:
        return

    for site in sites:
        if not force and not site_is_due(site):
            continue
        result = await check_site(client, site)
        upsert_site(config.WATCHLIST_FILE, result.site)
        if result.error and force:
            for uid in sorted(config.ALLOWED_TELEGRAM_USER_IDS):
                try:
                    await app.bot.send_message(
                        chat_id=uid,
                        text=f"Watch check for {site.domain}: {result.error}",
                    )
                except TelegramError:
                    pass
        if result.new_posts:
            for uid in sorted(config.ALLOWED_TELEGRAM_USER_IDS):
                await _notify_watch_digest(
                    app,
                    user_id=uid,
                    site_domain=result.site.domain,
                    posts=result.new_posts,
                )


async def _watchlist_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    await _run_watchlist_checks(context.application, force=False)


async def _watchlist_loop(app: Application) -> None:
    await asyncio.sleep(min(45, config.WATCHLIST_TICK_SECONDS))
    while True:
        try:
            await _run_watchlist_checks(app, force=False)
        except Exception:
            logger.exception("watchlist loop failed")
        await asyncio.sleep(max(15, config.WATCHLIST_TICK_SECONDS))


async def _fetch_article_into_cache(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    url: str,
    *,
    user_id: int,
) -> str | None:
    """Fetch and cache an article; return error message or None on success."""
    client: httpx.AsyncClient = context.application.bot_data["http_client"]
    domains = load_domains(config.DOMAINS_FILE)
    domain = registrable_domain_from_url(url)
    async with _slow_fetch_notice(update, context, domain=domain):
        try:
            result = await fetch_url(
                client,
                url,
                config.FETCH_SOFT_MAX_BYTES,
                domains,
                allow_http=config.ALLOW_HTTP,
                max_redirects=config.MAX_REDIRECTS,
                user_agent=config.USER_AGENT,
            )
        except FetchError as e:
            return _fetch_error_reply(e)
        except (httpx.HTTPError, OSError) as e:
            return f"Network error: {e}"

        if not isinstance(result, FetchOk):
            return "Article is large — paste the URL to fetch with oversize confirmation."

        try:
            article = extract_article(result.content, result.final_url)
            article = await recover_extracted_article(
                result.content, result.final_url, article
            )
        except Exception as e:
            return f"Could not extract article text: {e}"
        if not article.text.strip():
            return "No article body found."
        save_last_article(
            config.ARTICLE_CACHE_DIR,
            user_id,
            result.final_url,
            article.title,
            article.text,
        )
        return None


async def _speak_watch_posts(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    posts: list[CandidatePost],
) -> None:
    chat_id = _action_chat_id(update)
    if chat_id is None:
        return
    total = len(posts)
    for i, post in enumerate(posts, start=1):
        await context.bot.send_message(
            chat_id,
            f"Fetching for audio ({i}/{total}): {post.title}",
        )
        err = await _fetch_article_into_cache(
            update, context, post.url, user_id=user_id
        )
        if err:
            await context.bot.send_message(chat_id, f"{post.title}: {err}")
            continue
        await _run_speak(update, context)


async def _read_watch_posts(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    posts: list[CandidatePost],
) -> None:
    chat_id = _action_chat_id(update)
    if chat_id is None:
        return
    total = len(posts)
    for i, post in enumerate(posts, start=1):
        await context.bot.send_message(chat_id, f"Reading ({i}/{total}): {post.title}")
        await _deliver_user_url_fetch(
            update, context, post.url, offer_domain_prompt=True
        )


def _schedule_watch_speak(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    posts: list[CandidatePost],
) -> None:
    task = asyncio.create_task(
        _speak_watch_posts(update, context, user_id=user_id, posts=posts),
        name="speak-watch-posts",
    )
    tasks: set[asyncio.Task] = context.application.bot_data.setdefault("speak_tasks", set())
    tasks.add(task)

    def _done(t: asyncio.Task) -> None:
        tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            logger.error("Watch speak task failed: %s", exc, exc_info=exc)

    task.add_done_callback(_done)


async def on_watch_post_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.data or not update.effective_user:
        return
    if not _allowed_user(update.effective_user.id):
        await query.answer("Not authorized.", show_alert=True)
        return
    data = query.data
    if data.startswith("wr:") or data.startswith("ws:"):
        pending = _pending_watch_post_get(data[3:])
        if pending is None:
            await query.answer(
                "This digest expired. Wait for the next watch notify.",
                show_alert=True,
            )
            return
        if pending.user_id != update.effective_user.id:
            await query.answer("Not your request.", show_alert=True)
            return
        pending.action = "read" if data.startswith("wr:") else "speak"
        pending.expires_monotonic = time.monotonic() + _WATCH_PENDING_TTL
        await query.answer()
        chat_id = _action_chat_id(update)
        if chat_id is None:
            return
        # Single post: skip the picker and run immediately.
        if len(pending.posts) == 1:
            selected = list(pending.posts)
            if pending.action == "read":
                await _read_watch_posts(update, context, selected)
            else:
                _schedule_watch_speak(
                    update, context, user_id=pending.user_id, posts=selected
                )
            return
        verb = "Read" if pending.action == "read" else "Speak"
        lines = [f"{verb} which post from {pending.domain}?"]
        for i, post in enumerate(pending.posts, start=1):
            lines.append(f"{i}. {post.title}")
        lines.append("ALL — every post in this digest")
        await context.bot.send_message(
            chat_id,
            "\n".join(lines),
            reply_markup=_watch_post_picker_keyboard(data[3:], pending.posts),
        )
        return

    if not data.startswith("wp:"):
        return
    parts = data.split(":")
    if len(parts) != 3:
        await query.answer()
        return
    _, token, choice = parts
    pending = _pending_watch_post_get(token)
    if pending is None or not pending.action:
        await query.answer(
            "Session expired. Tap Read or Speak on the digest again.",
            show_alert=True,
        )
        return
    if pending.user_id != update.effective_user.id:
        await query.answer("Not your request.", show_alert=True)
        return

    if choice == "a":
        selected = list(pending.posts)
    else:
        try:
            idx = int(choice)
        except ValueError:
            await query.answer("Invalid post.", show_alert=True)
            return
        if idx < 0 or idx >= len(pending.posts):
            await query.answer("Invalid post.", show_alert=True)
            return
        selected = [pending.posts[idx]]

    await query.answer()
    chat_id = _action_chat_id(update)
    if chat_id is None:
        return

    if pending.action == "read":
        await _read_watch_posts(update, context, selected)
        return
    _schedule_watch_speak(
        update, context, user_id=pending.user_id, posts=selected
    )


async def on_domain_add_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data or not update.effective_user:
        return
    _purge_expired_pending()
    data = query.data
    if len(data) < 3 or data[1] != ":":
        await query.answer()
        return
    action, token = data[0], data[2:]
    if action not in ("y", "n"):
        return

    if action == "n":
        pending = _pending_domain_get(token)
        if pending is None:
            await query.answer()
            await query.edit_message_text("This confirmation expired or is invalid.")
            return
        if pending.user_id != update.effective_user.id:
            await query.answer("Not your request.", show_alert=True)
            return
        await query.answer()
        _pending_domain_remove(token)
        await query.edit_message_text(
            "Okay, domain not added. You can still use /add_domain later."
        )
        return

    # action == "y"
    pending = _pending_domain_get(token)
    if pending is None:
        await query.answer()
        await query.edit_message_text("This confirmation expired or is invalid.")
        return
    if pending.user_id != update.effective_user.id:
        await query.answer("Not your request.", show_alert=True)
        return

    await query.answer()
    _pending_domain_remove(token)

    domain = normalize_registrable_hint(pending.domain)
    if not is_valid_registrable_domain(domain):
        await query.edit_message_text("That domain label is invalid; use /add_domain manually.")
        return

    current = load_domains(config.DOMAINS_FILE)
    current.add(domain)
    save_domains(config.DOMAINS_FILE, current)
    await query.edit_message_text(f"Added {domain}. Fetching…")
    await _deliver_user_url_fetch(
        update,
        context,
        pending.url,
        offer_domain_prompt=False,
        domain_trial=domain,
    )


async def _deliver_browser_only_fetch(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    url: str,
) -> None:
    """Force persistent-Chrome fetch (Telegram Retry via Chrome)."""
    chat = update.effective_chat
    if not chat:
        return
    domains = set(load_domains(config.DOMAINS_FILE))
    host = (urlparse(url).hostname or "").lower()
    trial = registrable_domain_from_url(url)
    if host and not host_allowed(host, domains):
        if trial and is_valid_registrable_domain(trial):
            domains.add(trial)
        else:
            await _reply_on_chat(
                update,
                context,
                "That URL’s domain is not on the approved list. Use /add_domain first.",
            )
            return

    async with _slow_fetch_notice(update, context, domain=trial):
        await context.bot.send_chat_action(chat_id=chat.id, action="typing")
        try:
            result = await try_browser_only_fetch(
                url,
                config.FETCH_SOFT_MAX_BYTES,
                domains,
                allow_http=config.ALLOW_HTTP,
                user_agent=config.USER_AGENT,
                http_status=401,
            )
        except FetchError as e:
            if update.effective_user:
                _remember_last_blocked(
                    context,
                    url=getattr(e, "blocked_url", None) or url,
                    domain=e.blocked_domain,
                    user_id=update.effective_user.id,
                )
            err_text = _fetch_error_reply(e)
            await _reply_on_chat(
                update, context, err_text, reply_markup=_error_markup(update, url)
            )
            return
        except Exception as e:
            logger.exception("browser-only fetch failed")
            await _reply_on_chat(
                update,
                context,
                f"Browser fetch failed: {e}",
                reply_markup=_error_markup(update, url),
            )
            return

        if isinstance(result, FetchOversizeKnown):
            soft = result.soft_limit
            msg = (
                f"Response size is about {_format_size(result.content_length)} "
                f"(soft limit {_format_size(soft)}). Proceed up to "
                f"{_format_size(config.FETCH_HARD_MAX_BYTES)}?"
            )
            if not update.effective_user:
                return
            _, kb = _pending_put(update.effective_user.id, result.final_url)
            await _reply_on_chat(update, context, msg, reply_markup=kb)
            return

        if isinstance(result, FetchOk):
            await _process_fetched_html(
                update,
                context,
                result.content,
                result.final_url,
                result.content_type,
                domain_trial=trial,
            )


async def on_retry_chrome_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Inline Retry via Chrome: browser-only refetch of last blocked URL."""
    query = update.callback_query
    if not query or not update.effective_user:
        return
    if not _allowed_user(update.effective_user.id):
        await query.answer("Not authorized.", show_alert=True)
        return

    pending = _recall_last_blocked(context, update.effective_user.id)
    url = pending.get("url")
    if not url or not isinstance(url, str):
        await query.answer(
            "No recent blocked URL. Send the article link again first.",
            show_alert=True,
        )
        return

    await query.answer()
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass

    domain = pending.get("domain") or registrable_domain_from_url(url) or "site"
    await _reply_on_chat(
        update,
        context,
        f"Retrying {domain} via Chrome (persistent profile)…",
    )
    await _deliver_browser_only_fetch(update, context, url)


async def on_domain_bad_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.data or not update.effective_user:
        return
    _purge_expired_pending()
    data = query.data
    if len(data) < 3 or data[1] != ":":
        await query.answer()
        return
    action, token = data[0], data[2:]
    if action not in ("b", "k"):
        return

    pending = _pending_domain_bad_get(token)
    if pending is None:
        await query.answer("This confirmation expired.", show_alert=True)
        return
    if pending.user_id != update.effective_user.id:
        await query.answer("Not your request.", show_alert=True)
        return

    await query.answer()
    _pending_domain_bad_remove(token)

    if action == "k":
        await query.edit_message_text(
            f"Kept {pending.domain} on the approved list. "
            "You can retry the URL or use /fix_403 if blocked."
        )
        return

    domain = normalize_registrable_hint(pending.domain)
    if not is_valid_registrable_domain(domain):
        await query.edit_message_text("Invalid domain; not changed.")
        return

    add_bad_domain(config.DOMAINS_BAD_FILE, config.DOMAINS_FILE, domain)
    await query.edit_message_text(
        f"Blocked {domain} and removed it from the approved list.\n"
        f"Saved to {config.DOMAINS_BAD_FILE.resolve()}"
    )


async def on_oversize_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data or not update.effective_user:
        return
    _purge_expired_pending()
    data = query.data
    if len(data) < 3 or data[1] != ":":
        await query.answer()
        return
    action, token = data[0], data[2:]
    pending = _pending_get(token)
    if pending is None:
        await query.answer()
        await query.edit_message_text("This confirmation expired or is invalid.")
        return
    if pending.user_id != update.effective_user.id:
        await query.answer("Not your request.", show_alert=True)
        return

    await query.answer()
    _pending_remove(token)

    if action == "x":
        await query.edit_message_text("Cancelled (oversized download).")
        return

    if action != "p":
        return

    client: httpx.AsyncClient = context.application.bot_data["http_client"]
    domains = load_domains(config.DOMAINS_FILE)
    domain = registrable_domain_from_url(pending.url)
    async with _slow_fetch_notice(update, context, domain=domain):
        await query.edit_message_text("Downloading with raised limit…")
        try:
            result = await fetch_url(
                client,
                pending.url,
                config.FETCH_HARD_MAX_BYTES,
                domains,
                allow_http=config.ALLOW_HTTP,
                max_redirects=config.MAX_REDIRECTS,
                user_agent=config.USER_AGENT,
            )
        except FetchError as e:
            await context.bot.send_message(query.message.chat_id, _fetch_error_reply(e))
            return
        except (httpx.HTTPError, OSError) as e:
            logger.exception("fetch failed")
            await context.bot.send_message(query.message.chat_id, f"Network error: {e}")
            return

        if isinstance(result, FetchOversizeKnown):
            await context.bot.send_message(
                query.message.chat_id,
                f"Still too large: about {_format_size(result.content_length)} "
                f"(hard max {_format_size(config.FETCH_HARD_MAX_BYTES)}).",
            )
            return
        if isinstance(result, FetchOversizeUnknown):
            await context.bot.send_message(
                query.message.chat_id,
                "Response still exceeds the hard size limit.",
            )
            return
        if isinstance(result, FetchOk):
            fake_update = update
            await _process_fetched_html(
                fake_update,
                context,
                result.content,
                result.final_url,
                result.content_type,
            )


async def _post_init(app: Application) -> None:
    config.ARTICLE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    config.WATCHLIST_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.CLICKBAITDEFLATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.ensure_test_articles_dir()
    config.FIXAWORD_DIR.mkdir(parents=True, exist_ok=True)
    purge_article_cache(config.ARTICLE_CACHE_DIR, config.LAST_ARTICLE_TTL_SECONDS)
    app.bot_data["http_client"] = httpx.AsyncClient(
        timeout=httpx.Timeout(config.FETCH_TIMEOUT_SECONDS),
        follow_redirects=False,
    )
    try:
        await app.bot.set_my_commands(
            [
                BotCommand("start", "Help and how to use the bot"),
                BotCommand("speak", "Test a phrase, then fix pronunciation"),
                BotCommand("research", "Deep research: topic, sources, and length"),
                BotCommand(
                    "clickbaitdeflate",
                    "Meat-only brief of a clickbait article (local AI)",
                ),
                BotCommand(
                    "list_clickbaitdeflate", "List ClickBaitDeflate auto-deflate sites"
                ),
                BotCommand(
                    "remove_clickbaitdeflate",
                    "Remove a site from ClickBaitDeflate",
                ),
                BotCommand("fixaword", "Fix a mispronounced word in the last audio"),
                BotCommand(
                    "fixaword_list", "Saved Fix a Word articles: get article + audio"
                ),
                BotCommand("list_workarounds", "Sites flagged as needing a workaround"),
                BotCommand("pronounce", "Preview pronunciation samples for a word"),
                BotCommand("find_pronunciation", "Find saved rules; pronounce or delete"),
                BotCommand("delete_pronunciation", "Delete a pronunciation rule"),
                BotCommand("add_pronunciation", "Add a pronunciation rule (no audio)"),
                BotCommand("nerdstats", "TTS throughput averages (words/sec)"),
                BotCommand("settings", "Toggle nerd flash, TTS ETA, speak-only"),
                BotCommand("nevermind", "Cancel in-progress prompts; wait for URL"),
                BotCommand("watch_add", "Watch a blog for new posts"),
                BotCommand("watch_list", "List watched blogs"),
                BotCommand("watch_remove", "Stop watching a blog"),
                BotCommand("watch_interval", "Set how often to check a blog"),
                BotCommand("watch_check", "Check watched blogs now"),
                BotCommand("eliminate_phrase", "Strip a phrase from a site's articles"),
                BotCommand(
                    "list_eliminate_phrases", "List phrases stripped from articles"
                ),
                BotCommand(
                    "remove_eliminate_phrase", "Stop stripping a phrase from a site"
                ),
                BotCommand("strip_rule", "Ad filters for a watched blog"),
                BotCommand("list_strip_rules", "List article strip rules"),
                BotCommand("remove_strip_rule", "Remove strip rules for a site"),
                BotCommand("list_domains", "List approved news domains"),
                BotCommand("add_domain", "Add an approved domain"),
                BotCommand("remove_domain", "Remove an approved domain"),
                BotCommand("list_bad_domains", "List domains marked as bad"),
                BotCommand("remove_bad_domain", "Remove a domain from the bad list"),
                BotCommand(
                    "override_bad_domain",
                    "Temporarily allow a bad domain (troubleshooting)",
                ),
                BotCommand("fix_403", "Tips for sites that block the bot"),
            ]
        )
    except TelegramError as e:
        logger.warning("set_my_commands failed: %s", e)

    if config.WATCHLIST_ENABLED:
        if app.job_queue is not None:
            app.job_queue.run_repeating(
                _watchlist_job,
                interval=max(15, config.WATCHLIST_TICK_SECONDS),
                first=45,
                name="watchlist",
            )
        else:
            logger.warning(
                "JobQueue unavailable; install python-telegram-bot[job-queue]. "
                "Starting asyncio watchlist loop instead."
            )
            app.bot_data["watchlist_task"] = asyncio.create_task(
                _watchlist_loop(app), name="watchlist-loop"
            )

    text = "News Catcher bot is online and ready."
    for uid in sorted(config.ALLOWED_TELEGRAM_USER_IDS):
        try:
            await app.bot.send_message(chat_id=uid, text=text)
        except TelegramError as e:
            logger.warning("Startup notify failed for user %s: %s", uid, e)


async def _post_shutdown(app: Application) -> None:
    speak_tasks: set[asyncio.Task] = app.bot_data.get("speak_tasks", set())
    for task in list(speak_tasks):
        task.cancel()
    if speak_tasks:
        await asyncio.gather(*speak_tasks, return_exceptions=True)

    research_tasks: set[asyncio.Task] = app.bot_data.get("research_tasks", set())
    for task in list(research_tasks):
        task.cancel()
    if research_tasks:
        await asyncio.gather(*research_tasks, return_exceptions=True)

    watch_task: asyncio.Task | None = app.bot_data.get("watchlist_task")
    if watch_task is not None:
        watch_task.cancel()
        await asyncio.gather(watch_task, return_exceptions=True)

    client: httpx.AsyncClient = app.bot_data.get("http_client")
    if client:
        await client.aclose()
    from newscatcher.fetch_playwright import close_playwright

    await close_playwright()


def main() -> None:
    if not config.TELEGRAM_BOT_TOKEN:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN in the environment or .env file.")
    if not config.ALLOWED_TELEGRAM_USER_IDS:
        raise SystemExit("Set ALLOWED_TELEGRAM_USER_IDS (comma-separated Telegram user IDs).")

    app = (
        Application.builder()
        .token(config.TELEGRAM_BOT_TOKEN)
        .request(
            HTTPXRequest(
                connect_timeout=float(config.TELEGRAM_CONNECT_TIMEOUT),
                read_timeout=float(config.TELEGRAM_READ_TIMEOUT),
                write_timeout=float(config.TELEGRAM_WRITE_TIMEOUT),
                pool_timeout=float(config.TELEGRAM_POOL_TIMEOUT),
            )
        )
        .concurrent_updates(True)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("list_domains", cmd_list_domains))
    app.add_handler(CommandHandler("add_domain", cmd_add_domain))
    app.add_handler(CommandHandler("remove_domain", cmd_remove_domain))
    app.add_handler(CommandHandler("list_bad_domains", cmd_list_bad_domains))
    app.add_handler(CommandHandler("remove_bad_domain", cmd_remove_bad_domain))
    app.add_handler(CommandHandler("override_bad_domain", cmd_override_bad_domain))
    app.add_handler(CommandHandler("fix_403", cmd_fix_403))
    app.add_handler(CommandHandler("pronounce", cmd_pronounce))
    app.add_handler(CommandHandler("add_pronunciation", cmd_add_pronunciation))
    app.add_handler(CommandHandler("find_pronunciation", cmd_find_pronunciation))
    app.add_handler(CommandHandler("delete_pronunciation", cmd_delete_pronunciation))
    app.add_handler(CommandHandler("fixaword", cmd_fixaword))
    app.add_handler(CommandHandler("fixaword_list", cmd_fixaword_list))
    app.add_handler(CommandHandler("list_workarounds", cmd_list_workarounds))
    app.add_handler(CommandHandler("speak", cmd_speak))
    app.add_handler(CommandHandler("research", cmd_research))
    app.add_handler(CommandHandler("clickbaitdeflate", cmd_clickbaitdeflate))
    app.add_handler(CommandHandler("list_clickbaitdeflate", cmd_list_clickbaitdeflate))
    app.add_handler(
        CommandHandler("remove_clickbaitdeflate", cmd_remove_clickbaitdeflate)
    )
    app.add_handler(CommandHandler("nevermind", cmd_nevermind))
    app.add_handler(CommandHandler("nerdstats", cmd_nerdstats))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("watch_add", cmd_watch_add))
    app.add_handler(CommandHandler("watch_list", cmd_watch_list))
    app.add_handler(CommandHandler("watch_remove", cmd_watch_remove))
    app.add_handler(CommandHandler("watch_interval", cmd_watch_interval))
    app.add_handler(CommandHandler("watch_check", cmd_watch_check))
    app.add_handler(CommandHandler("eliminate_phrase", cmd_eliminate_phrase))
    app.add_handler(CommandHandler("list_eliminate_phrases", cmd_list_eliminate_phrases))
    app.add_handler(CommandHandler("remove_eliminate_phrase", cmd_remove_eliminate_phrase))
    app.add_handler(CommandHandler("strip_rule", cmd_strip_rule))
    app.add_handler(CommandHandler("list_strip_rules", cmd_list_strip_rules))
    app.add_handler(CommandHandler("remove_strip_rule", cmd_remove_strip_rule))
    app.add_handler(CallbackQueryHandler(on_eliminate_delete_callback, pattern=r"^ed:"))
    app.add_handler(CallbackQueryHandler(on_something_wrong_callback, pattern=r"^sw[bfx]?:"))
    app.add_handler(
        CallbackQueryHandler(on_fixaword_callback, pattern=r"^fw(?:[agfrd]:|[mb]$)")
    )
    app.add_handler(CallbackQueryHandler(on_pronunciation_callback, pattern=r"^ri?:"))
    app.add_handler(CallbackQueryHandler(on_rule_action_callback, pattern=r"^r[pdna]:"))
    app.add_handler(CallbackQueryHandler(on_settings_callback, pattern=r"^ns:"))
    app.add_handler(CallbackQueryHandler(on_speak_phrase_callback, pattern=r"^s:"))
    app.add_handler(CallbackQueryHandler(on_word_fix_callback, pattern=r"^wf:"))
    app.add_handler(CallbackQueryHandler(on_research_config_callback, pattern=r"^r[cl]:"))
    app.add_handler(CallbackQueryHandler(on_watch_interval_callback, pattern=r"^w[ai]:"))
    app.add_handler(CallbackQueryHandler(on_watch_post_callback, pattern=r"^w[rsp]:"))
    app.add_handler(CallbackQueryHandler(on_clickbait_add_callback, pattern=r"^cbd:"))
    app.add_handler(CallbackQueryHandler(on_domain_add_callback, pattern=r"^[yn]:"))
    app.add_handler(CallbackQueryHandler(on_domain_bad_callback, pattern=r"^[bk]:"))
    app.add_handler(CallbackQueryHandler(on_retry_chrome_callback, pattern=r"^abr:"))
    app.add_handler(CallbackQueryHandler(on_oversize_callback, pattern=r"^[px]:"))
    app.add_handler(CallbackQueryHandler(on_article_action_callback, pattern=r"^a:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    app.add_handler(MessageHandler(UNLISTED_SLASH_COMMAND, ignore_unlisted_slash_command))

    logger.info("Starting bot…")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
