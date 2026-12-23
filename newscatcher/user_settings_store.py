"""Per-user Telegram settings toggles (nerd flash, TTS ETA, …)."""

from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass
from pathlib import Path

_lock = threading.Lock()


@dataclass
class UserSettings:
    show_nerd_flash: bool = True
    show_tts_eta: bool = True
    speak_only: bool = False


def default_user_settings() -> UserSettings:
    return UserSettings()


def _coerce_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    return default


def _settings_from_dict(raw: object) -> UserSettings:
    defaults = default_user_settings()
    if not isinstance(raw, dict):
        return defaults
    return UserSettings(
        show_nerd_flash=_coerce_bool(
            raw.get("show_nerd_flash"), defaults.show_nerd_flash
        ),
        show_tts_eta=_coerce_bool(raw.get("show_tts_eta"), defaults.show_tts_eta),
        speak_only=_coerce_bool(raw.get("speak_only"), defaults.speak_only),
    )


def _load_all(path: Path) -> dict[str, UserSettings]:
    if not path.exists():
        return {}
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    users = data.get("users", data)
    if not isinstance(users, dict):
        return {}
    out: dict[str, UserSettings] = {}
    for key, value in users.items():
        out[str(key)] = _settings_from_dict(value)
    return out


def _save_all(path: Path, users: dict[str, UserSettings]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "users": {uid: asdict(settings) for uid, settings in sorted(users.items())}
    }
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def load_user_settings(path: Path, user_id: int) -> UserSettings:
    users = _load_all(path)
    return users.get(str(user_id), default_user_settings())


def save_user_settings(path: Path, user_id: int, settings: UserSettings) -> None:
    with _lock:
        users = _load_all(path)
        users[str(user_id)] = settings
        _save_all(path, users)


def toggle_user_setting(path: Path, user_id: int, key: str) -> UserSettings:
    """Flip a known boolean setting. Raises ValueError for unknown keys."""
    allowed = {"show_nerd_flash", "show_tts_eta", "speak_only"}
    if key not in allowed:
        raise ValueError(f"Unknown setting: {key}")
    with _lock:
        users = _load_all(path)
        settings = users.get(str(user_id), default_user_settings())
        setattr(settings, key, not getattr(settings, key))
        users[str(user_id)] = settings
        _save_all(path, users)
        return settings


def format_settings_text(settings: UserSettings) -> str:
    flash = "ON" if settings.show_nerd_flash else "OFF"
    eta = "ON" if settings.show_tts_eta else "OFF"
    speak = "ON" if settings.speak_only else "OFF"
    return (
        "Settings\n"
        f"Nerd flash after speak: {flash}\n"
        f"TTS ETA on generating message: {eta}\n"
        f"Speak only (skip article text): {speak}\n\n"
        "Tap a button to toggle."
    )
