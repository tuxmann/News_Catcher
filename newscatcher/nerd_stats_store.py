"""Persisted TTS throughput stats (running averages for full-article speaks)."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

_lock = threading.Lock()


@dataclass
class TtsSample:
    gen_seconds: float
    word_count: int
    char_count: int
    words_per_second: float
    chars_per_second: float
    recorded_at: float


@dataclass
class NerdStats:
    sample_count: int = 0
    total_words: int = 0
    total_chars: int = 0
    total_gen_seconds: float = 0.0
    last: TtsSample | None = None

    @property
    def avg_words_per_second(self) -> float:
        if self.total_gen_seconds <= 0 or self.sample_count <= 0:
            return 0.0
        return self.total_words / self.total_gen_seconds

    @property
    def avg_chars_per_second(self) -> float:
        if self.total_gen_seconds <= 0 or self.sample_count <= 0:
            return 0.0
        return self.total_chars / self.total_gen_seconds


def _empty_stats() -> NerdStats:
    return NerdStats()


def _sample_from_dict(raw: object) -> TtsSample | None:
    if not isinstance(raw, dict):
        return None
    try:
        gen_seconds = float(raw.get("gen_seconds", 0) or 0)
        word_count = int(raw.get("word_count", 0) or 0)
        char_count = int(raw.get("char_count", 0) or 0)
        wps = float(raw.get("words_per_second", 0) or 0)
        cps = float(raw.get("chars_per_second", 0) or 0)
        recorded_at = float(raw.get("recorded_at", 0) or 0)
    except (TypeError, ValueError):
        return None
    return TtsSample(
        gen_seconds=gen_seconds,
        word_count=word_count,
        char_count=char_count,
        words_per_second=wps,
        chars_per_second=cps,
        recorded_at=recorded_at,
    )


def load_nerd_stats(path: Path) -> NerdStats:
    if not path.exists():
        return _empty_stats()
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return _empty_stats()
    if not isinstance(data, dict):
        return _empty_stats()
    try:
        return NerdStats(
            sample_count=max(0, int(data.get("sample_count", 0) or 0)),
            total_words=max(0, int(data.get("total_words", 0) or 0)),
            total_chars=max(0, int(data.get("total_chars", 0) or 0)),
            total_gen_seconds=max(0.0, float(data.get("total_gen_seconds", 0) or 0)),
            last=_sample_from_dict(data.get("last")),
        )
    except (TypeError, ValueError):
        return _empty_stats()


def save_nerd_stats(path: Path, stats: NerdStats) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "sample_count": stats.sample_count,
        "total_words": stats.total_words,
        "total_chars": stats.total_chars,
        "total_gen_seconds": stats.total_gen_seconds,
        "last": asdict(stats.last) if stats.last else None,
    }
    with _lock:
        path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )


def rates_for_sample(
    *, gen_seconds: float, word_count: int, char_count: int
) -> tuple[float, float]:
    if gen_seconds <= 0:
        return 0.0, 0.0
    return word_count / gen_seconds, char_count / gen_seconds


def record_full_article_sample(
    path: Path,
    *,
    gen_seconds: float,
    word_count: int,
    char_count: int,
) -> NerdStats:
    """Append one full-article TTS sample to the running totals."""
    if gen_seconds <= 0 or (word_count <= 0 and char_count <= 0):
        return load_nerd_stats(path)
    wps, cps = rates_for_sample(
        gen_seconds=gen_seconds, word_count=word_count, char_count=char_count
    )
    sample = TtsSample(
        gen_seconds=gen_seconds,
        word_count=word_count,
        char_count=char_count,
        words_per_second=wps,
        chars_per_second=cps,
        recorded_at=time.time(),
    )
    with _lock:
        stats = load_nerd_stats(path)
        stats.sample_count += 1
        stats.total_words += word_count
        stats.total_chars += char_count
        stats.total_gen_seconds += gen_seconds
        stats.last = sample
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "sample_count": stats.sample_count,
            "total_words": stats.total_words,
            "total_chars": stats.total_chars,
            "total_gen_seconds": stats.total_gen_seconds,
            "last": asdict(sample),
        }
        path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return stats


def estimate_gen_seconds(path: Path, char_count: int) -> float | None:
    """ETA from running avg chars/sec, or None if not enough data."""
    if char_count <= 0:
        return None
    stats = load_nerd_stats(path)
    cps = stats.avg_chars_per_second
    if stats.sample_count <= 0 or cps <= 0:
        return None
    return char_count / cps


def format_duration(seconds: float) -> str:
    """Human-readable duration like 12s, 4m 12s, 1h 2m."""
    if seconds < 0:
        seconds = 0.0
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        if minutes:
            return f"{hours}h {minutes}m"
        return f"{hours}h"
    if minutes:
        if secs:
            return f"{minutes}m {secs}s"
        return f"{minutes}m"
    return f"{secs}s"


def format_nerd_flash(
    *,
    gen_seconds: float,
    word_count: int,
    char_count: int,
    stats: NerdStats,
) -> str:
    wps, cps = rates_for_sample(
        gen_seconds=gen_seconds, word_count=word_count, char_count=char_count
    )
    lines = [
        "Nerd stats",
        f"Generated in {format_duration(gen_seconds)} "
        f"({word_count} words, {char_count} chars)",
        f"This story: {wps:.1f} w/s · {cps:.1f} c/s",
    ]
    if stats.sample_count > 0:
        lines.append(
            f"Running avg ({stats.sample_count} stories): "
            f"{stats.avg_words_per_second:.1f} w/s · "
            f"{stats.avg_chars_per_second:.1f} c/s"
        )
    return "\n".join(lines)


def format_nerdstats_report(stats: NerdStats) -> str:
    if stats.sample_count <= 0:
        return (
            "No TTS nerd stats yet. Speak a full article once and averages will appear here."
        )
    lines = [
        "TTS nerd stats (full articles only)",
        f"Stories: {stats.sample_count}",
        f"Total generation time: {format_duration(stats.total_gen_seconds)}",
        f"Total words: {stats.total_words:,}",
        f"Total chars: {stats.total_chars:,}",
        f"Running avg: {stats.avg_words_per_second:.1f} w/s · "
        f"{stats.avg_chars_per_second:.1f} c/s",
    ]
    if stats.last:
        last = stats.last
        lines.extend(
            [
                "",
                "Last story:",
                f"  {format_duration(last.gen_seconds)} · "
                f"{last.word_count} words · {last.char_count} chars",
                f"  {last.words_per_second:.1f} w/s · {last.chars_per_second:.1f} c/s",
            ]
        )
    return "\n".join(lines)


def format_eta_suffix(eta_seconds: float | None) -> str:
    if eta_seconds is None:
        return ""
    return f" ETA ~{format_duration(eta_seconds)}."
