"""Articles (and their audio) saved for later pronunciation fixes.

Layout under ``config.FIXAWORD_DIR``::

    FixAWord/
      20261203-193012-a1b2_Some_Article_Title/
        meta.json        id, user_id, url, title, saved_at, audio file names
        article.txt      article body
        audio_01.mp3     one file per Telegram audio part (when audio exists)
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .article_export import title_to_filename_stem

_lock = threading.Lock()

_ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4}$")
META_NAME = "meta.json"
ARTICLE_NAME = "article.txt"


@dataclass
class FixAWordEntry:
    id: str
    user_id: int
    url: str
    title: str | None
    saved_at: float
    folder: Path
    audio_names: list[str] = field(default_factory=list)

    @property
    def article_path(self) -> Path:
        return self.folder / ARTICLE_NAME

    @property
    def audio_paths(self) -> list[Path]:
        return [self.folder / n for n in self.audio_names if (self.folder / n).is_file()]

    def read_text(self) -> str:
        return self.article_path.read_text(encoding="utf-8")


def is_valid_entry_id(entry_id: str) -> bool:
    return bool(_ID_RE.match(entry_id))


def _new_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


def _entry_from_folder(folder: Path) -> FixAWordEntry | None:
    meta_path = folder / META_NAME
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        entry_id = str(data["id"])
        if not is_valid_entry_id(entry_id):
            return None
        return FixAWordEntry(
            id=entry_id,
            user_id=int(data["user_id"]),
            url=str(data.get("url") or ""),
            title=data.get("title"),
            saved_at=float(data["saved_at"]),
            folder=folder,
            audio_names=[str(n) for n in data.get("audio", [])],
        )
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None


def _write_meta(entry: FixAWordEntry) -> None:
    payload = {
        "id": entry.id,
        "user_id": entry.user_id,
        "url": entry.url,
        "title": entry.title,
        "saved_at": entry.saved_at,
        "audio": entry.audio_names,
    }
    (entry.folder / META_NAME).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def list_entries(base_dir: Path, user_id: int) -> list[FixAWordEntry]:
    """Saved entries for this user, newest first."""
    if not base_dir.is_dir():
        return []
    entries = []
    for folder in base_dir.iterdir():
        if not folder.is_dir():
            continue
        entry = _entry_from_folder(folder)
        if entry is not None and entry.user_id == user_id:
            entries.append(entry)
    entries.sort(key=lambda e: e.saved_at, reverse=True)
    return entries


def get_entry(base_dir: Path, user_id: int, entry_id: str) -> FixAWordEntry | None:
    if not is_valid_entry_id(entry_id):
        return None
    for entry in list_entries(base_dir, user_id):
        if entry.id == entry_id:
            return entry
    return None


def _copy_audio(folder: Path, audio_paths: list[Path]) -> list[str]:
    names: list[str] = []
    for i, src in enumerate(audio_paths, start=1):
        src = Path(src)
        if not src.is_file():
            continue
        name = f"audio_{i:02d}{src.suffix or '.mp3'}"
        shutil.copy2(src, folder / name)
        names.append(name)
    return names


def add_entry(
    base_dir: Path,
    user_id: int,
    url: str,
    title: str | None,
    text: str,
    audio_paths: list[Path],
) -> tuple[FixAWordEntry, bool]:
    """
    Save an article and its audio. Returns (entry, created).

    Saving the same URL again for the same user replaces the stored article
    and audio (e.g. after regenerating audio) instead of adding a duplicate.
    """
    with _lock:
        base_dir.mkdir(parents=True, exist_ok=True)
        existing = next(
            (e for e in list_entries(base_dir, user_id) if url and e.url == url), None
        )
        if existing is not None:
            for old in existing.folder.glob("audio_*"):
                old.unlink(missing_ok=True)
            entry = existing
            created = False
        else:
            entry_id = _new_id()
            folder = base_dir / f"{entry_id}_{title_to_filename_stem(title)}"
            folder.mkdir(parents=True, exist_ok=True)
            entry = FixAWordEntry(
                id=entry_id,
                user_id=user_id,
                url=url,
                title=title,
                saved_at=time.time(),
                folder=folder,
            )
            created = True
        entry.article_path.write_text(text, encoding="utf-8")
        entry.audio_names = _copy_audio(entry.folder, audio_paths)
        entry.saved_at = time.time()
        _write_meta(entry)
        return entry, created


def remove_entry(base_dir: Path, user_id: int, entry_id: str) -> bool:
    with _lock:
        entry = get_entry(base_dir, user_id, entry_id)
        if entry is None:
            return False
        shutil.rmtree(entry.folder, ignore_errors=True)
        return True
