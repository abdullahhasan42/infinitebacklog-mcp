"""Plain text for replies."""
from __future__ import annotations

import unittest

from infinitebacklog_mcp.render import render


class RenderTests(unittest.TestCase):
    def test_values_and_nesting(self):
        data = {
            "game_name": "Hades",
            "owned": True,
            "hidden": False,
            "rating": None,
            "platforms": ["PC", "Switch"],
            "tags": [],
            "game": {"release_year": 2020, "extra": {"a": 0}},
            "review": "First line\n  indented line\n\nlast",
        }
        self.assertEqual(
            render(data),
            "Game name: Hades\nOwned: yes\nHidden: no\nPlatforms: PC, Switch\nTags: none\n"
            "Game:\n  Release year: 2020\n  Extra:\n    A: 0\n"
            "Review:\n  First line\n    indented line\n\n  last",
        )

    def test_flat_rows_make_columns(self):
        rows = [{"id": 1, "name": "ゼルダ", "tags": ["a", "b"]}, {"id": 22, "name": "Hades", "note": None}]
        self.assertEqual(
            render({"copies": rows}),
            "Copies:\n  Id  Name    Tags\n  1   ゼルダ  a, b\n  22  Hades",
        )

    def test_wide_or_nested_rows_make_blocks(self):
        wide = [{k: 1 for k in "abcdefg"}] * 2
        self.assertEqual(render({"rows": wide}).count("\n  A: 1"), 2)
        nested = [{"id": 1, "game": {"name": "Hades"}}, {"id": 2, "text": "one\ntwo"}]
        self.assertEqual(
            render({"rows": nested}),
            "Rows:\n  Id: 1\n  Game:\n    Name: Hades\n\n  Id: 2\n  Text:\n    one\n    two",
        )

    def test_the_users_own_keys_and_control_characters(self):
        self.assertEqual(render({"Boss kills": "3\x1b[31m"}), "Boss kills: 3[31m")


if __name__ == "__main__":
    unittest.main()
