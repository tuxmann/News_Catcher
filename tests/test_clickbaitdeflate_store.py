"""Tests for ClickBaitDeflate domain list persistence."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from newscatcher.clickbaitdeflate_store import (
    add_clickbait_domain,
    load_clickbait_domains,
    remove_clickbait_domain,
    save_clickbait_domains,
)
from newscatcher.domains_store import host_allowed


class TestClickbaitDeflateStore(unittest.TestCase):
    def test_add_list_remove(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "clickbait.json"
            self.assertEqual(load_clickbait_domains(path), set())
            self.assertTrue(add_clickbait_domain(path, "Example.COM"))
            self.assertFalse(add_clickbait_domain(path, "example.com"))
            self.assertEqual(load_clickbait_domains(path), {"example.com"})
            self.assertTrue(remove_clickbait_domain(path, "example.com"))
            self.assertFalse(remove_clickbait_domain(path, "example.com"))
            self.assertEqual(load_clickbait_domains(path), set())

    def test_save_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "clickbait.json"
            save_clickbait_domains(path, ["b.com", "a.com", "b.com"])
            self.assertEqual(load_clickbait_domains(path), {"a.com", "b.com"})

    def test_host_allowed_matches_listed_domains(self) -> None:
        listed = {"medium.com", "theverge.com"}
        self.assertTrue(host_allowed("www.medium.com", listed))
        self.assertTrue(host_allowed("theverge.com", listed))
        self.assertFalse(host_allowed("nytimes.com", listed))
        self.assertFalse(host_allowed("notmedium.com", listed))


if __name__ == "__main__":
    unittest.main()
