"""Persisted ClickBaitDeflate domain list (JSON)."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Iterable

from .domains_store import normalize_registrable_hint

_lock = threading.Lock()


def load_clickbait_domains(path: Path) -> set[str]:
    if not path.exists():
        return set()
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return set()
    domains = data.get("domains", []) if isinstance(data, dict) else []
    if not isinstance(domains, list):
        return set()
    return {str(d).strip().lower() for d in domains if str(d).strip()}


def save_clickbait_domains(path: Path, domains: Iterable[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    unique = sorted({d.strip().lower() for d in domains if d.strip()})
    payload = {"domains": unique}
    with _lock:
        with path.open("w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.write("\n")


def add_clickbait_domain(path: Path, domain: str) -> bool:
    """Add a registrable domain. Returns True if it was newly added."""
    d = normalize_registrable_hint(domain)
    with _lock:
        current = load_clickbait_domains(path)
        if d in current:
            return False
        current.add(d)
        path.parent.mkdir(parents=True, exist_ok=True)
        unique = sorted(current)
        path.write_text(
            json.dumps({"domains": unique}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return True


def remove_clickbait_domain(path: Path, domain: str) -> bool:
    """Remove a domain. Returns True if it was present."""
    d = normalize_registrable_hint(domain)
    with _lock:
        current = load_clickbait_domains(path)
        if d not in current:
            return False
        current.discard(d)
        path.parent.mkdir(parents=True, exist_ok=True)
        unique = sorted(current)
        path.write_text(
            json.dumps({"domains": unique}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return True
