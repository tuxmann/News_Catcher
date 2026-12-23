"""Tests for TTS nerd stats persistence and formatting."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from newscatcher.nerd_stats_store import (
    estimate_gen_seconds,
    format_duration,
    format_eta_suffix,
    format_nerd_flash,
    format_nerdstats_report,
    load_nerd_stats,
    rates_for_sample,
    record_full_article_sample,
)


class TestNerdStatsStore(unittest.TestCase):
    def test_rates_for_sample(self) -> None:
        wps, cps = rates_for_sample(gen_seconds=10.0, word_count=100, char_count=500)
        self.assertAlmostEqual(wps, 10.0)
        self.assertAlmostEqual(cps, 50.0)
        self.assertEqual(rates_for_sample(gen_seconds=0, word_count=10, char_count=10), (0.0, 0.0))

    def test_running_average_across_samples(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nerd.json"
            record_full_article_sample(
                path, gen_seconds=10.0, word_count=100, char_count=500
            )
            stats = record_full_article_sample(
                path, gen_seconds=20.0, word_count=200, char_count=1000
            )
            self.assertEqual(stats.sample_count, 2)
            self.assertEqual(stats.total_words, 300)
            self.assertEqual(stats.total_chars, 1500)
            self.assertAlmostEqual(stats.total_gen_seconds, 30.0)
            # 300 words / 30s = 10 w/s; 1500 chars / 30s = 50 c/s
            self.assertAlmostEqual(stats.avg_words_per_second, 10.0)
            self.assertAlmostEqual(stats.avg_chars_per_second, 50.0)
            self.assertIsNotNone(stats.last)
            assert stats.last is not None
            self.assertEqual(stats.last.word_count, 200)

            reloaded = load_nerd_stats(path)
            self.assertEqual(reloaded.sample_count, 2)
            self.assertAlmostEqual(reloaded.avg_words_per_second, 10.0)

    def test_skips_invalid_sample(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nerd.json"
            stats = record_full_article_sample(
                path, gen_seconds=0.0, word_count=10, char_count=10
            )
            self.assertEqual(stats.sample_count, 0)

    def test_estimate_gen_seconds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nerd.json"
            self.assertIsNone(estimate_gen_seconds(path, 1000))
            record_full_article_sample(
                path, gen_seconds=10.0, word_count=100, char_count=500
            )
            # 500 chars in 10s → 50 c/s; 1000 chars → 20s
            eta = estimate_gen_seconds(path, 1000)
            self.assertIsNotNone(eta)
            assert eta is not None
            self.assertAlmostEqual(eta, 20.0)

    def test_format_duration_and_eta(self) -> None:
        self.assertEqual(format_duration(12), "12s")
        self.assertEqual(format_duration(72), "1m 12s")
        self.assertEqual(format_duration(3600), "1h")
        self.assertEqual(format_eta_suffix(None), "")
        self.assertEqual(format_eta_suffix(72), " ETA ~1m 12s.")

    def test_format_flash_and_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nerd.json"
            stats = record_full_article_sample(
                path, gen_seconds=10.0, word_count=100, char_count=500
            )
            flash = format_nerd_flash(
                gen_seconds=10.0,
                word_count=100,
                char_count=500,
                stats=stats,
            )
            self.assertIn("Generated in 10s", flash)
            self.assertIn("10.0 w/s", flash)
            self.assertIn("Running avg", flash)

            report = format_nerdstats_report(stats)
            self.assertIn("Stories: 1", report)
            self.assertIn("Running avg:", report)

            empty = format_nerdstats_report(load_nerd_stats(Path(tmp) / "missing.json"))
            self.assertIn("No TTS nerd stats yet", empty)


if __name__ == "__main__":
    unittest.main()
