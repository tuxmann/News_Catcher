"""Unit tests for antibot fetch error messaging (Telegram + GUI)."""

from __future__ import annotations

import unittest

from newscatcher.fetch import FetchError
from newscatcher.gui_service import fetch_error_message


class TestGuiFetchErrorMessage(unittest.TestCase):
    def test_401_with_tried_strategies_shows_tried(self) -> None:
        exc = FetchError(
            "HTTP 401",
            blocked_domain="reuters.com",
            blocked_url="https://www.reuters.com/world/a",
            tried_strategies=[
                "TLS impersonation (curl_cffi)",
                "browser (patchright)",
                "browser failed (blocked)",
            ],
        )
        msg = fetch_error_message(exc)
        self.assertIn("HTTP 401 — reuters.com", msg)
        self.assertIn("Tried:", msg)
        self.assertIn("curl_cffi", msg)
        self.assertIn("DataDome", msg)
        self.assertNotIn("remove a short bot-only UA", msg)

    def test_401_without_bypass_hints_env(self) -> None:
        exc = FetchError("HTTP 401")
        msg = fetch_error_message(exc)
        self.assertIn("HTTP 401", msg)
        self.assertIn("ANTIBOT_FALLBACK_STATUSES", msg)


class TestBotFetchErrorReply(unittest.TestCase):
    def test_401_with_tried_strategies_not_short_ua_blurb(self) -> None:
        # Import late so other unit tests don't pay News_bot import cost unless needed.
        from News_bot import _fetch_error_reply

        exc = FetchError(
            "HTTP 401",
            blocked_domain="reuters.com",
            blocked_url="https://www.reuters.com/world/a",
            tried_strategies=["browser (patchright)", "browser failed (x)"],
        )
        msg = _fetch_error_reply(exc)
        self.assertIn("Tried:", msg)
        self.assertIn("Retry via Chrome", msg)
        self.assertIn("reuters.com", msg)
        self.assertNotIn("remove a short bot-only UA", msg)


if __name__ == "__main__":
    unittest.main()
