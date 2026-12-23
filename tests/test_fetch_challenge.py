"""Tests for anti-bot challenge page detection."""

from __future__ import annotations

import unittest

from newscatcher.fetch_challenge import looks_like_challenge_page


class TestLooksLikeChallengePage(unittest.TestCase):
    def test_reuters_datadome_stub(self) -> None:
        html = (
            '<html><head><title>reuters.com</title></head><body>'
            '<p id="cmsg">Please enable JavaScript</p></body></html>'
        )
        self.assertTrue(looks_like_challenge_page(html))

    def test_datadome_captcha_delivery(self) -> None:
        html = (
            "<html><head><title>reuters.com</title></head><body>"
            '<script src="https://ct.captcha-delivery.com/c.js"></script>'
            "</body></html>"
        )
        self.assertTrue(looks_like_challenge_page(html))

    def test_telegraph_tollbit_block(self) -> None:
        html = (
            "<html><body><h1>Access Issue Help</h1>"
            "<p>valid TollBit Token</p>"
            '<a href="https://tollbit.dev">tollbit</a></body></html>'
        )
        self.assertTrue(looks_like_challenge_page(html))

    def test_real_article_not_challenge(self) -> None:
        html = (
            "<html><head><title>Markets rally on jobs data</title></head>"
            "<body><article>" + ("word " * 200) + "</article></body></html>"
        )
        self.assertFalse(looks_like_challenge_page(html))

    def test_bloomberg_robot_interstitial(self) -> None:
        html = (
            "<html><head><title>Bloomberg - Are you a robot?</title></head>"
            "<body><p>To continue, please click the box below to let us know "
            "you're not a robot.</p></body></html>"
        )
        self.assertTrue(looks_like_challenge_page(html))

    def test_aws_waf_robot_check(self) -> None:
        html = (
            "<html><head><title></title></head><body>"
            "<script>window.gokuProps = {}; window.awsWafCookieDomainList = [];</script>"
            "<p>In order to continue, we need to verify that you're not a robot.</p>"
            "</body></html>"
        )
        self.assertTrue(looks_like_challenge_page(html))

    def test_datadome_tag_on_real_article_is_not_challenge(self) -> None:
        html = (
            "<html><head><title>Markets rally on jobs data - WSJ</title>"
            '<script src="https://js.datadome.co/tags.js"></script></head>'
            "<body><article><h1>Markets rally on jobs data</h1>"
            + ("<p>The full article continues with reported details. </p>" * 400)
            + "</article></body></html>"
        )
        self.assertGreater(len(html), 2000)
        self.assertFalse(looks_like_challenge_page(html))

    def test_times_toadmash_verifying_device_is_challenge(self) -> None:
        html = (
            "<html><head><title>Verifying Device</title>"
            '<link rel="stylesheet" href="https://p.toadmash.net/toadmash-1.0.11.css">'
            "</head><body>"
            "<div>Verifying your device, please wait</div>"
            "<div>Verification failed. Please try again.</div>"
            "</body></html>"
        )
        self.assertTrue(looks_like_challenge_page(html))

    def test_small_datadome_shell_is_challenge(self) -> None:
        html = (
            "<html><head><title>reuters.com</title></head><body>"
            '<script src="https://js.datadome.co/tags.js"></script>'
            "<p>Please enable JS</p></body></html>"
        )
        self.assertTrue(looks_like_challenge_page(html))
