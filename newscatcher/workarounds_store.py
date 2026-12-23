"""Sites/articles flagged as needing a workaround (a to-do list for fetch/extract fixes)."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

_lock = threading.Lock()


def load_workarounds(path: Path) -> list[dict]:
    """Entries like {"domain": ..., "urls": [...], "added_at": ...}, oldest first."""
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    items = data.get("sites", []) if isinstance(data, dict) else []
    return [i for i in items if isinstance(i, dict) and i.get("domain")]


def add_workaround(path: Path, domain: str, url: str) -> bool:
    """Record domain (and the URL that failed). Returns True if the domain is new."""
    d = domain.strip().lower().rstrip(".")
    with _lock:
        sites = load_workarounds(path)
        entry = next((s for s in sites if s["domain"] == d), None)
        is_new = entry is None
        if entry is None:
            entry = {"domain": d, "urls": [], "added_at": time.time()}
            sites.append(entry)
        urls = entry.setdefault("urls", [])
        if url and url not in urls:
            urls.append(url)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"sites": sites}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return is_new
