"""The whole set of tools: which there are, how large their definitions are, and how they read."""
from __future__ import annotations

import re
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path

from infinitebacklog_mcp import mcp_server, ops, registry

ROOT = Path(__file__).resolve().parent.parent
TOOLS = {
    "auth_status",
    "search_games", "get_game", "list_achievements",
    "list_collection", "get_copies", "add_copy", "set_game_progress", "set_game_details", "set_game_acquisition",
    "add_copy_content",
    "set_rating", "save_review",
    "list_play_records", "set_play_record_category", "set_play_record", "link_play_records",
    "list_playthroughs", "save_playthrough", "log_session", "get_play_journal",
    "list_tags", "set_tags",
    "list_wishlist", "save_wishlist_item",
    "get_lists", "save_list",
    "list_playtime_contributions", "submit_playtime",
    "get_user_stats",
    "delete_item",
}
# An assistant reads every definition before it does anything, so their size has a limit.
MAX_CHARACTERS = 28_000
# Dashes, middle dots, curly quotes, ellipses, arrows and box lines.
TELLS = re.compile("[\u00B7\u2013\u2014\u2018\u2019\u201C\u201D\u2026\u2190-\u21FF\u2248\u2500-\u257F]")


class ToolsTests(unittest.TestCase):
    def setUp(self):
        ops.load()
        self.definitions = [mcp_server.tool_definition(o) for o in registry.operations()]

    def test_the_tools(self):
        self.assertEqual({d.name for d in self.definitions}, TOOLS)

    def test_the_definitions_stay_small(self):
        size = sum(len(d.model_dump_json(by_alias=True, exclude_none=True)) for d in self.definitions)
        self.assertLessEqual(size, MAX_CHARACTERS)

    def test_no_text_in_the_package_has_typographic_characters(self):
        for path in (ROOT / "src").rglob("*.py"):
            with self.subTest(path=path.name):
                self.assertIsNone(TELLS.search(path.read_text(encoding="utf-8")))


class EntryPointTests(unittest.TestCase):
    def test_both_commands_point_at_a_function(self):
        scripts = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]
        self.assertEqual(set(scripts), {"infinitebacklog-mcp", "ibl"})
        for target in scripts.values():
            module, name = target.split(":")
            self.assertTrue(callable(getattr(__import__(module, fromlist=[name]), name)))

    def test_older_settings_still_start_the_server(self):
        code = "import infinitebacklog_mcp.server as s, infinitebacklog_mcp.mcp_server as m; assert s.main is m.main"
        subprocess.run([sys.executable, "-c", code], cwd=ROOT / "src", check=True)


if __name__ == "__main__":
    unittest.main()
