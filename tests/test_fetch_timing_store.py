"""Tests for per-domain fetch timing and slow-load notices."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from newscatcher.fetch_timing_store import (
    estimate_fetch_seconds,
    format_fetch_status,
    format_slow_fetch_notice,
    record_fetch_seconds,
)


class TestFetchTimingStore(unittest.TestCase):
    def test_records_domain_average(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "timings.json"
            record_fetch_seconds(path, "washingtonpost.com", 16.0)
            record_fetch_seconds(path, "washingtonpost.com", 20.0)
            eta = estimate_fetch_seconds(path, "washingtonpost.com")
            self.assertIsNotNone(eta)
            assert eta is not None
            self.assertAlmostEqual(eta, 18.0)

    def test_unknown_domain_falls_back_to_overall_average(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "timings.json"
            record_fetch_seconds(path, "reuters.com", 4.0)
            record_fetch_seconds(path, "nypost.com", 6.0)
            eta = estimate_fetch_seconds(path, "washingtonpost.com")
            self.assertIsNotNone(eta)
            assert eta is not None
            self.assertAlmostEqual(eta, 5.0)

    def test_notice_includes_estimate_when_known(self) -> None:
        text = format_slow_fetch_notice("washingtonpost.com", 18.2)
        self.assertIn("washingtonpost.com", text)
        self.assertIn("18s", text)
        self.assertIn("Getting", text)

    def test_notice_without_history_says_it_is_taking_longer(self) -> None:
        text = format_slow_fetch_notice("washingtonpost.com", None)
        self.assertIn("taking a little longer", text)

    def test_status_line_includes_eta(self) -> None:
        text = format_fetch_status("washingtonpost.com", 12.0)
        self.assertIn("washingtonpost.com", text)
        self.assertIn("12s", text)


if __name__ == "__main__":
    unittest.main()
