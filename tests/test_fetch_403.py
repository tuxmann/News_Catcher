"""Tests for HTTP 403 fallback orchestration."""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from newscatcher import config
from newscatcher.fetch_403 import (
    _browser_eligible,
    _curl_cffi_eligible,
    _is_reuters_domain,
    registrable_domain,
    try_403_fallbacks,
    try_antibot_fallbacks,
    try_browser_only_fetch,
)
from newscatcher.fetch import FetchError, FetchOk


class TestRegistrableDomain(unittest.TestCase):
    def test_strips_www(self) -> None:
        self.assertEqual(registrable_domain("www.politico.com"), "politico.com")


class TestIsReutersDomain(unittest.TestCase):
    def test_matches_reuters(self) -> None:
        self.assertTrue(_is_reuters_domain("reuters.com"))
        self.assertTrue(_is_reuters_domain("www.reuters.com"))
        self.assertFalse(_is_reuters_domain("nytimes.com"))
        self.assertFalse(_is_reuters_domain(None))


class TestFallbackEligibility(unittest.TestCase):
    def test_auto_enables_curl_for_any_host(self) -> None:
        with patch.object(config, "AUTO_403_FALLBACKS", True):
            with patch.object(config, "CURL_CFFI_ON_403", True):
                self.assertTrue(_curl_cffi_eligible("www.politico.com"))

    def test_explicit_only_when_auto_off(self) -> None:
        with patch.object(config, "AUTO_403_FALLBACKS", False):
            with patch.object(config, "CURL_CFFI_ON_403", True):
                with patch.object(config, "PLAYWRIGHT_FALLBACK_DOMAINS", frozenset()):
                    with patch(
                        "newscatcher.fetch_403._recorded_domains",
                        return_value=set(),
                    ):
                        self.assertFalse(_curl_cffi_eligible("www.politico.com"))
                with patch.object(
                    config,
                    "PLAYWRIGHT_FALLBACK_DOMAINS",
                    frozenset({"politico.com"}),
                ):
                    self.assertTrue(_browser_eligible("www.politico.com"))


class TestTry403Fallbacks(unittest.IsolatedAsyncioTestCase):
    async def test_curl_cffi_success(self) -> None:
        html = b"<html><head><title>Story</title></head><body><p>Text</p></body></html>"
        with patch.object(config, "AUTO_403_FALLBACKS", True):
            with patch.object(config, "CURL_CFFI_ON_403", True):
                with patch.object(config, "BROWSER_ON_403", False):
                    with patch.object(config, "WORDPRESS_API_DOMAINS", frozenset()):
                        with patch(
                            "newscatcher.fetch_curl_cffi.curl_cffi_fetch_html",
                            new_callable=AsyncMock,
                            return_value=(html, "https://www.politico.com/a", "text/html"),
                        ):
                            client = AsyncMock()
                            result = await try_403_fallbacks(
                                client,
                                "https://www.politico.com/news/a",
                                1_000_000,
                                {"politico.com"},
                                allow_http=False,
                                user_agent="test",
                            )
        self.assertEqual(result.content, html)

    async def test_lemonde_402_status_passed_through(self) -> None:
        html = b"<html><head><title>Story</title></head><body><p>Text</p></body></html>"
        with patch.object(config, "AUTO_403_FALLBACKS", True):
            with patch.object(config, "CURL_CFFI_ON_403", True):
                with patch.object(config, "BROWSER_ON_403", False):
                    with patch.object(config, "WORDPRESS_API_DOMAINS", frozenset()):
                        with patch(
                            "newscatcher.fetch_curl_cffi.curl_cffi_fetch_html",
                            new_callable=AsyncMock,
                            return_value=(html, "https://www.lemonde.fr/a", "text/html"),
                        ):
                            client = AsyncMock()
                            result = await try_403_fallbacks(
                                client,
                                "https://www.lemonde.fr/en/article/a",
                                1_000_000,
                                {"lemonde.fr"},
                                allow_http=False,
                                user_agent="test",
                            )
        self.assertEqual(result.content, html)

    async def test_401_triggers_curl_cffi_attempt(self) -> None:
        with patch.object(config, "ANTIBOT_FALLBACK_STATUSES", frozenset({401})):
            with patch.object(config, "AUTO_403_FALLBACKS", True):
                with patch.object(config, "CURL_CFFI_ON_403", True):
                    with patch.object(config, "BROWSER_ON_403", False):
                        with patch.object(config, "WORDPRESS_API_TRY_ALL", False):
                            with patch.object(config, "WORDPRESS_API_DOMAINS", frozenset()):
                                with patch(
                                    "newscatcher.fetch_curl_cffi.curl_cffi_fetch_html",
                                    new_callable=AsyncMock,
                                    return_value=None,
                                ) as mock_curl:
                                    client = AsyncMock()
                                    with self.assertRaises(FetchError) as ctx:
                                        await try_antibot_fallbacks(
                                            client,
                                            "https://www.reuters.com/world/a",
                                            1_000_000,
                                            {"reuters.com"},
                                            allow_http=False,
                                            user_agent="test",
                                            http_status=401,
                                        )
                                    mock_curl.assert_called_once()
                                    self.assertEqual(
                                        ctx.exception.blocked_domain, "reuters.com"
                                    )
                                    self.assertEqual(str(ctx.exception), "HTTP 401")

    async def test_browser_failure_preserves_http_status(self) -> None:
        with patch.object(config, "AUTO_403_FALLBACKS", True):
            with patch.object(config, "CURL_CFFI_ON_403", False):
                with patch.object(config, "BROWSER_ON_403", True):
                    with patch.object(config, "WORDPRESS_API_TRY_ALL", False):
                        with patch.object(config, "WORDPRESS_API_DOMAINS", frozenset()):
                            with patch(
                                "newscatcher.fetch_playwright.playwright_fetch_html",
                                new_callable=AsyncMock,
                                side_effect=TimeoutError("Page.wait_for_function: Timeout"),
                            ):
                                with patch(
                                    "newscatcher.fetch_playwright.close_playwright",
                                    new_callable=AsyncMock,
                                ):
                                    client = AsyncMock()
                                    with self.assertRaises(FetchError) as ctx:
                                        await try_antibot_fallbacks(
                                            client,
                                            "https://www.reuters.com/world/a",
                                            1_000_000,
                                            {"reuters.com"},
                                            allow_http=False,
                                            user_agent="test",
                                            http_status=401,
                                        )
                                    self.assertEqual(str(ctx.exception), "HTTP 401")
                                    self.assertTrue(
                                        any(
                                            "browser failed" in t
                                            for t in ctx.exception.tried_strategies
                                        )
                                    )

    async def test_raises_when_all_fail(self) -> None:
        with patch.object(config, "AUTO_403_FALLBACKS", True):
            with patch.object(config, "CURL_CFFI_ON_403", True):
                with patch.object(config, "BROWSER_ON_403", False):
                    with patch.object(config, "WORDPRESS_API_DOMAINS", frozenset()):
                        with patch(
                            "newscatcher.fetch_curl_cffi.curl_cffi_fetch_html",
                            new_callable=AsyncMock,
                            return_value=None,
                        ):
                            client = AsyncMock()
                            with self.assertRaises(FetchError) as ctx:
                                await try_403_fallbacks(
                                    client,
                                    "https://www.politico.com/news/a",
                                    1_000_000,
                                    {"politico.com"},
                                    allow_http=False,
                                    user_agent="test",
                                )
        self.assertEqual(ctx.exception.blocked_domain, "politico.com")

    async def test_reuters_relaunches_persistent_browser_once(self) -> None:
        html = b"<html><body><p>Reuters body</p></body></html>"
        fetch_mock = AsyncMock(
            side_effect=[
                RuntimeError("Browser still on an anti-bot / paywall block page"),
                (html, "https://www.reuters.com/world/a", "text/html"),
            ]
        )
        with patch.object(config, "AUTO_403_FALLBACKS", True):
            with patch.object(config, "CURL_CFFI_ON_403", False):
                with patch.object(config, "BROWSER_ON_403", True):
                    with patch.object(config, "WORDPRESS_API_TRY_ALL", False):
                        with patch.object(config, "WORDPRESS_API_DOMAINS", frozenset()):
                            with patch(
                                "newscatcher.fetch_403._playwright_fetch_once",
                                new=fetch_mock,
                            ):
                                with patch(
                                    "newscatcher.fetch_playwright.close_playwright",
                                    new_callable=AsyncMock,
                                ) as close_mock:
                                    client = AsyncMock()
                                    result = await try_antibot_fallbacks(
                                        client,
                                        "https://www.reuters.com/world/a",
                                        1_000_000,
                                        {"reuters.com"},
                                        allow_http=False,
                                        user_agent="test",
                                        http_status=401,
                                    )
        self.assertIsInstance(result, FetchOk)
        self.assertEqual(result.content, html)
        self.assertEqual(fetch_mock.await_count, 2)
        close_mock.assert_awaited()

    async def test_browser_only_fetch_uses_chrome(self) -> None:
        html = b"<html><body><p>Forced browser</p></body></html>"
        with patch(
            "newscatcher.fetch_403._playwright_fetch_with_relaunch",
            new_callable=AsyncMock,
            return_value=(html, "https://www.reuters.com/world/a", "text/html"),
        ):
            result = await try_browser_only_fetch(
                "https://www.reuters.com/world/a",
                1_000_000,
                {"reuters.com"},
                allow_http=False,
                user_agent="test",
                http_status=401,
            )
        self.assertIsInstance(result, FetchOk)
        self.assertEqual(result.content, html)
