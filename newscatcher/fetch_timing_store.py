"""Per-domain article fetch timings for slow-load notices and ETAs."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from .nerd_stats_store import format_duration

_lock = threading.Lock()
_MAX_SAMPLES = 20


def _normalize_domain(domain: str | None) -> str:
    return (domain or "").strip().lower().lstrip(".")


def _load_raw(path: Path) -> dict:
    if not path.exists():
        return {"domains": {}, "all": []}
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"domains": {}, "all": []}
    if not isinstance(data, dict):
        return {"domains": {}, "all": []}
    domains = data.get("domains")
    overall = data.get("all")
    if not isinstance(domains, dict):
        domains = {}
    if not isinstance(overall, list):
        overall = []
    return {"domains": domains, "all": overall}


def _clean_samples(raw: object) -> list[float]:
    if not isinstance(raw, list):
        return []
    out: list[float] = []
    for item in raw:
        try:
            value = float(item)
        except (TypeError, ValueError):
            continue
        if value > 0:
            out.append(value)
    return out[-_MAX_SAMPLES:]


def _avg(samples: list[float]) -> float | None:
    if not samples:
        return None
    return sum(samples) / len(samples)


def record_fetch_seconds(path: Path, domain: str | None, seconds: float) -> None:
    """Remember how long a fetch took, from request start to finish."""
    if seconds <= 0:
        return
    key = _normalize_domain(domain) or "_unknown"
    with _lock:
        data = _load_raw(path)
        domains: dict = data["domains"]
        site_samples = _clean_samples(domains.get(key))
        site_samples.append(float(seconds))
        domains[key] = site_samples[-_MAX_SAMPLES:]
        overall = _clean_samples(data["all"])
        overall.append(float(seconds))
        data["all"] = overall[-_MAX_SAMPLES:]
        data["domains"] = domains
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(path)


def estimate_fetch_seconds(path: Path, domain: str | None) -> float | None:
    """Average seconds for this domain, or the overall average if the site is new."""
    data = _load_raw(path)
    key = _normalize_domain(domain)
    if key:
        site_avg = _avg(_clean_samples(data["domains"].get(key)))
        if site_avg is not None:
            return site_avg
    return _avg(_clean_samples(data["all"]))


def format_slow_fetch_notice(
    domain: str | None,
    eta_seconds: float | None,
) -> str:
    site = _normalize_domain(domain)
    target = f"the {site} article" if site else "the article"
    if eta_seconds is not None and eta_seconds > 0:
        return (
            f"Getting {target} now. This usually takes about "
            f"{format_duration(eta_seconds)}."
        )
    return f"Getting {target} now. This is taking a little longer than usual."


def format_fetch_status(domain: str | None, eta_seconds: float | None) -> str:
    """Short GUI/status line while a fetch is in progress."""
    site = _normalize_domain(domain)
    label = f"Fetching {site}…" if site else "Fetching article…"
    if eta_seconds is not None and eta_seconds > 0:
        return f"{label} usually about {format_duration(eta_seconds)}."
    return label
