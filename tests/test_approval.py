"""The settings file, the preview, the fingerprint and the one-time codes."""
from __future__ import annotations

import unittest

from fakes import use_temp_config
from infinitebacklog_mcp.approval import (
    CODE_ALPHABET,
    Codes,
    Settings,
    fingerprint,
    load_settings,
    preview_text,
    save_settings,
    settings_saved,
)
from infinitebacklog_mcp.registry import ApprovalRequest


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.folder = use_temp_config(self)
        self.path = self.folder / "settings.json"

    def test_defaults_then_saved(self):
        self.assertFalse(settings_saved())
        self.assertEqual(load_settings(), Settings("ask", "ask", "ask", True))
        chosen = Settings("auto", "ask", "auto", False)
        save_settings(chosen)
        self.assertTrue(settings_saved())
        self.assertEqual(load_settings(), chosen)
        self.assertEqual([p.name for p in self.folder.iterdir()], ["settings.json"])

    def test_a_broken_file_or_value_asks(self):
        for content in (b"", b"{not json", b"[]", b'"auto"', b"\xff\xfe\x00"):
            with self.subTest(content=content):
                self.path.write_bytes(content)
                self.assertEqual(load_settings(), Settings())
        self.path.write_text('{"delete": "AUTO", "publish": true, "playtime": "auto", "backups": "off"}')
        self.assertEqual(load_settings(), Settings(playtime="auto"))

    def test_a_file_that_cannot_be_read_asks(self):
        self.path.mkdir()
        self.assertEqual(load_settings(), Settings())


class CodeTests(unittest.TestCase):
    def setUp(self):
        self.clock = [0.0]
        self.codes = Codes(now=lambda: self.clock[0])

    def test_shape_and_single_use(self):
        code = self.codes.issue("a")
        self.assertEqual(len(code), 6)
        self.assertFalse(set(code) - set(CODE_ALPHABET))
        self.assertFalse(set("0O1IL") & set(CODE_ALPHABET))
        self.assertTrue(self.codes.redeem(code, "a"))
        self.assertFalse(self.codes.redeem(code, "a"))

    def test_a_wrong_use_spends_the_code_and_time_ends_it(self):
        code = self.codes.issue("a")
        self.assertFalse(self.codes.redeem(code, "b"))
        self.assertFalse(self.codes.redeem(code, "a"))
        code = self.codes.issue("a")
        self.clock[0] = 599
        self.assertTrue(self.codes.redeem(code, "a"))
        code = self.codes.issue("a")
        self.clock[0] += 600
        self.assertFalse(self.codes.redeem(code, "a"))
        self.assertFalse(self.codes.redeem("é", "a"))


class TextTests(unittest.TestCase):
    def test_preview_lines(self):
        request = ApprovalRequest("publish", "Publish a review", {"game_name": "Hades", "public": True, "tags": ["a"]})
        self.assertEqual(preview_text(request), "Publish a review\nGame name: Hades\nPublic: yes\nTags: a")

    def test_the_fingerprint_covers_everything(self):
        def mark(name="a", arguments=None, risk="delete", title="t", preview=None):
            request = ApprovalRequest(risk, title, preview or {"x": 1, "y": 2})
            return fingerprint(name, arguments or {"slug": "s", "n": 1}, request)

        same = mark(arguments={"n": 1, "slug": "s"}, preview={"y": 2, "x": 1})
        self.assertEqual(mark(), same)
        others = [mark(name="b"), mark(arguments={"slug": "s", "n": 2}), mark(risk="publish"), mark(title="u"),
                  mark(preview={"x": 1})]
        self.assertEqual(len({mark(), *others}), 6)


if __name__ == "__main__":
    unittest.main()
