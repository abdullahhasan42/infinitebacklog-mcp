"""Security allowlists for the Infinite Backlog MCP."""
from __future__ import annotations

import unittest

from infinitebacklog_mcp.security import (
    SecurityError,
    is_ib_origin,
    sanitize_collection_id,
    sanitize_slug,
    sanitize_username,
)


class OriginTests(unittest.TestCase):
    def test_allows_ib_https(self):
        self.assertTrue(is_ib_origin("https://infinitebacklog.net/games/hades"))
        self.assertTrue(is_ib_origin("https://www.infinitebacklog.net/"))

    def test_rejects_off_origin_and_schemes(self):
        denied = [
            "https://evil.example/",
            "https://infinitebacklog.net.evil.com/",
            "https://user:pass@infinitebacklog.net/",
            "http://infinitebacklog.net/",
            "http://127.0.0.1:17493/",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "//evil.example/phish",
            "HTTPS://evil.example/",
        ]
        for url in denied:
            with self.subTest(url=url):
                self.assertFalse(is_ib_origin(url))


class IdentifierTests(unittest.TestCase):
    def test_slug_allows_igdb_style(self):
        self.assertEqual(sanitize_slug("hades--1"), "hades--1")
        self.assertEqual(sanitize_slug("games/hades--1"), "hades--1")
        self.assertEqual(sanitize_slug("tomb-raider"), "tomb-raider")

    def test_slug_rejects_traversal(self):
        for slug in ("../settings", "..", "hades/../settings", "hades/foo", "%2e%2e"):
            with self.subTest(slug=slug):
                with self.assertRaises(SecurityError) as ctx:
                    sanitize_slug(slug)
                self.assertEqual(ctx.exception.code, "invalid_slug")

    def test_username_and_collection_id(self):
        self.assertEqual(sanitize_username("Example_User"), "Example_User")
        self.assertEqual(sanitize_username("", allow_empty=True), "")
        with self.assertRaises(SecurityError):
            sanitize_username("bob/../admin")
        self.assertEqual(sanitize_collection_id("9866217"), "9866217")
        self.assertEqual(sanitize_collection_id("", allow_empty=True), "")
        with self.assertRaises(SecurityError) as ctx:
            sanitize_collection_id("1'; fetch('https://evil.com')")
        self.assertEqual(ctx.exception.code, "invalid_collection_id")


if __name__ == "__main__":
    unittest.main()
