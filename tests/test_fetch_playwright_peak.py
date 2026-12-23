"""Tests for soft-paywall peak HTML capture helpers."""

from __future__ import annotations

import unittest

from newscatcher.fetch_playwright import _should_keep_peak


class TestShouldKeepPeak(unittest.TestCase):
    def test_keeps_peak_after_paywall_shrink(self) -> None:
        self.assertTrue(_should_keep_peak(7000, 1600))

    def test_ignores_noise_before_useful_peak(self) -> None:
        self.assertFalse(_should_keep_peak(200, 50))

    def test_stable_near_peak_not_collapse(self) -> None:
        self.assertFalse(_should_keep_peak(7000, 6800))


if __name__ == "__main__":
    unittest.main()
