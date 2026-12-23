"""Tests for desktop Chrome cookie import helpers."""

from __future__ import annotations

import unittest

from newscatcher.chrome_cookies import _host_matches_allowlist


class TestChromeCookieHostMatch(unittest.TestCase):
    def test_matches_registrable_and_subdomain(self) -> None:
        allowed = {"washingtonpost.com", "wsj.com"}
        self.assertTrue(_host_matches_allowlist(".washingtonpost.com", allowed))
        self.assertTrue(_host_matches_allowlist("www.wsj.com", allowed))
        self.assertFalse(_host_matches_allowlist(".example.com", allowed))
        self.assertFalse(_host_matches_allowlist("notwashingtonpost.com", allowed))


if __name__ == "__main__":
    unittest.main()
