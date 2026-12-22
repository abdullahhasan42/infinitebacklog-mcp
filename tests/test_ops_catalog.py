"""Operations of ops/catalog.py: the calls they send, their replies and their failures."""
from __future__ import annotations

import unittest

from fakes import ACCESS, FakeTransport, MemoryKeyring, signed_in_client, use_temp_config

from infinitebacklog_mcp import registry
from infinitebacklog_mcp.client import IBClient
from infinitebacklog_mcp.ops import catalog  # noqa: F401  (registers the operations)
from infinitebacklog_mcp.registry import OpError
from infinitebacklog_mcp.store import SessionStore

GAME = {
    "id": 3, "name": "Hades", "slug": "hades--1", "category": 0, "first_release_date": 1600000000,
    "platforms": [6, 130], "summary": "Escape.", "storyline": "A long story.", "genres": [{"name": "Roguelike"}],
    "developers": [{"name": "Supergiant"}], "publishers": [], "rating_ib": 9.1, "rating_count_ib": 4,
    "aggregated_rating": 93, "playtime": {"completed": 100}, "user_collection": [], "user_rating": {"score": 9},
    "parent_game": {"id": 1},
}
LINE = {"id": 3, "name": "Hades", "slug": "hades--1", "year": 2020, "category": "main_game"}
CONCISE = {
    **LINE, "summary": "Escape.", "platforms": ["Windows PC", "Nintendo Switch"], "developers": ["Supergiant"],
    "ib_rating": 9.1, "ib_rating_count": 4, "critic_rating": 93, "playtime_minutes": {"completed": 100},
    "mine": {"user_rating": {"score": 9}},
}
PLATFORMS = {"platforms": [{"id": 6, "name": "Windows PC"}, {"id": 130, "name": "Nintendo Switch"}]}
DLC = {"id": 4, "name": "Extra", "slug": "extra", "category": 1, "first_release_date": 1600000000}
PACK = {"id": 5, "name": "Skin", "slug": "skin", "category": 13}
BUNDLE = {"id": 6, "name": "Box", "slug": "box", "category": 3}
REMAKE = {"id": 8, "name": "Redo", "slug": "redo", "category": 8}
SET = {
    "id": 70, "service": 1, "name": "Hades", "platforms": [6], "total_accomplishments": 49,
    "earned_accomplishments": 0, "external_id": "1145360",
}
SET_VIEW = {
    "id": 70, "service": "steam", "name": "Hades", "platform_ids": [6], "total": 49, "earned": 0,
}
STEAM = "/user_steam_games/1145360/achievements"


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_temp_config(self)

    def wire(self, fail=None, routes=None):
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        table = {
            "/games": [GAME],
            "/games/slug/hades--1": [GAME],
            "/startup": PLATFORMS,
            "/user_collections/statistics": {"playing": 2},
            "/games/3/ratings": [{"score": 9, "count": 1}],
            "/games/3/categories": [GAME, DLC, PACK, BUNDLE, REMAKE],
            "/accomplishment_games": [SET],
            STEAM: {"achievements": [{"name": "A", "unlocked": False}, {"name": "B"}, {"name": "C"}]},
            "/user_accomplishment_games": [{"id": 1, "name": "Hades", "note": ""}],
            "/user_accomplishment_games/status": {"state": "done"},
            **(routes or {}),
        }
        for path, reply in table.items():
            if path == fail:
                self.net.on("GET", path, {"down": True}, status=500)
            else:
                self.net.on("GET", path, reply)

    def calls(self):
        return [(c.method, c.path, c.params, c.body) for c in self.net.calls]

    async def run_op(self, name, **arguments):
        return await registry.get(name).run(self.client, arguments)

    async def fails(self, name, code, **arguments):
        with self.assertRaises(OpError) as caught:
            await self.run_op(name, **arguments)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def anonymous(self):
        async def prompt():
            raise AssertionError("a public read asked for a sign-in")

        self.client = IBClient(self.net, SessionStore(MemoryKeyring()), sign_in_prompt=prompt)


class SearchTests(Case):
    async def test_the_call_and_the_reply_without_a_session(self):
        self.wire(routes={"/games": [GAME]})
        self.anonymous()
        out = await self.run_op("search_games", query="  hades ")
        params = {"query": ["hades"], "limit": ["10"], "offset": ["0"]}
        self.assertEqual(self.calls(), [("GET", "/games", params, None)])
        self.assertNotIn("Authorization", self.net.calls[0].headers)
        self.assertEqual(out, {"count": 1, "games": [LINE]})

    async def test_next_offset_stays_within_what_the_operation_accepts(self):
        self.wire()
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        self.net.on("GET", "/games", [GAME], total=9000)
        self.assertEqual((await self.run_op("search_games", query="a", limit=1, offset=4))["next_offset"], 5)
        self.assertNotIn("next_offset", await self.run_op("search_games", query="a", limit=1, offset=5000))

    async def test_bad_arguments_send_nothing(self):
        self.wire()
        await self.fails("search_games", "query_required", query="   ")
        for arguments in ({"limit": 51}, {"limit": 0}, {"offset": -1}, {"offset": 5001}):
            await self.fails("search_games", "invalid_input", query="a", **arguments)
        self.assertEqual(self.calls(), [])

    async def test_a_failed_or_strange_search_is_not_an_empty_one(self):
        self.wire(fail="/games")
        await self.fails("search_games", "api_error", query="a")
        self.wire(routes={"/games": {"games": []}})
        await self.fails("search_games", "unexpected_reply", query="a")


class GetGameTests(Case):
    async def test_concise_calls_and_reply(self):
        self.wire()
        out = await self.run_op("get_game", slug="hades--1")
        self.assertEqual(self.calls(), [
            ("GET", "/games/slug/hades--1", {"expand": ["full"]}, None),
            ("GET", "/startup", {}, None),
        ])
        self.assertEqual(out, CONCISE)

    async def test_full_adds_the_story_and_the_parents(self):
        self.wire()
        out = await self.run_op("get_game", slug="hades--1", detail="full")
        self.assertEqual(out, {**CONCISE, "storyline": "A long story.", "genres": [{"name": "Roguelike"}],
                               "parent_game": {"id": 1}})

    async def test_stats_and_related_sections(self):
        self.wire()
        out = await self.run_op("get_game", slug="hades--1", include=["stats", "related"])
        self.assertEqual(self.calls()[2:], [
            ("GET", "/user_collections/statistics", {"game_id": ["3"]}, None),
            ("GET", "/games/3/ratings", {}, None),
            ("GET", "/games/3/categories", {"category[]": [str(n) for n in range(15)]}, None),
        ])
        self.assertEqual(out["stats"], {"collection": {"playing": 2}, "ratings": [{"score": 9, "count": 1}]})
        self.assertEqual({k: [g["name"] for g in v] for k, v in out["related"].items()},
                         {"dlc": ["Extra"], "addons": ["Skin"], "editions": ["Box"], "other": ["Redo"]})

    async def test_a_failed_stats_section_shows_its_error_in_place(self):
        self.wire(fail="/games/3/ratings")
        out = await self.run_op("get_game", slug="hades--1", include=["stats"])
        self.assertEqual((out["stats"]["ratings"]["error"], out["stats"]["collection"]), ("api_error", {"playing": 2}))

    async def test_fix1_a_failed_related_lookup_is_not_an_empty_list(self):
        self.wire(fail="/games/3/categories")
        await self.fails("get_game", "api_error", slug="hades--1", include=["related"])

    async def test_failed_lookups_raise(self):
        for path in ("/games/slug/hades--1", "/startup"):
            with self.subTest(path=path):
                self.wire(fail=path)
                await self.fails("get_game", "api_error", slug="hades--1")

    async def test_bad_arguments_send_nothing(self):
        self.wire()
        await self.fails("get_game", "invalid_slug", slug="no such/..")
        await self.fails("get_game", "invalid_input", slug="hades--1", include=["extra"])
        await self.fails("get_game", "invalid_input", slug="hades--1", detail="short")
        self.assertEqual(self.calls(), [])

    async def test_an_unknown_game(self):
        self.wire(routes={"/games/slug/hades--1": []})
        await self.fails("get_game", "game_not_found", slug="hades--1")


class AchievementTests(Case):
    async def test_sets_of_a_game_when_signed_in(self):
        self.wire()
        out = await self.run_op("list_achievements", slug="hades--1")
        self.assertEqual(self.calls(), [
            ("GET", "/games/slug/hades--1", {}, None),
            ("GET", "/accomplishment_games", {"game_id": ["3"], "user_id": ["7"]}, None),
        ])
        self.assertEqual(self.net.calls[1].headers["Authorization"], f"Bearer {ACCESS}")
        self.assertEqual(out, {"game": LINE, "signed_in": True, "sets": [SET_VIEW]})

    async def test_without_a_session_no_user_is_sent_and_nobody_is_asked(self):
        self.wire(routes={"/accomplishment_games": [{**SET, "earned_accomplishments": None}]})
        self.anonymous()
        out = await self.run_op("list_achievements", slug="hades--1", include_list=True, limit=1)
        self.assertEqual(self.calls()[1:], [
            ("GET", "/accomplishment_games", {"game_id": ["3"]}, None),
            ("GET", STEAM, {}, None),
        ])
        self.assertFalse(out["signed_in"])
        self.assertIn("No synced progress", out["hint"])

    async def test_limit_and_offset_page_each_set(self):
        self.wire()
        out = await self.run_op("list_achievements", slug="hades--1", include_list=True, limit=1)
        self.assertEqual(self.calls()[2], ("GET", STEAM, {"user_id": ["7"]}, None))
        self.assertEqual(out["sets"], [{**SET_VIEW, "achievements": [{"name": "A", "unlocked": False}],
                                        "next_offset": 1}])
        out = await self.run_op("list_achievements", slug="hades--1", include_list=True, limit=5, offset=2)
        self.assertEqual(out["sets"], [{**SET_VIEW, "achievements": [{"name": "C"}]}])

    async def test_trophy_groups_are_flattened(self):
        self.wire(routes={"/accomplishment_games": [{**SET, "service": 12, "external_id": "NP_1"}],
                          "/user_psn_games/NP_1/trophies": {"trophy_groups": [{"trophies": [{"name": "T"}]}]}})
        out = await self.run_op("list_achievements", slug="hades--1", include_list=True)
        self.assertEqual(out["sets"][0]["achievements"], [{"name": "T"}])

    async def test_a_failed_or_strange_list_shows_in_its_set(self):
        for label, routes, fail, code in (
            ("failed", None, STEAM, "api_error"),
            ("strange", {STEAM: ["x"]}, None, "unexpected_reply"),
        ):
            with self.subTest(label):
                self.wire(fail=fail, routes=routes)
                out = await self.run_op("list_achievements", slug="hades--1", include_list=True)
                self.assertEqual(out["sets"][0]["achievements"]["error"], code)

    async def test_failed_lookups_raise(self):
        for path in ("/games/slug/hades--1", "/accomplishment_games"):
            with self.subTest(path=path):
                self.wire(fail=path)
                await self.fails("list_achievements", "api_error", slug="hades--1")

    async def test_your_synced_games(self):
        self.wire()
        out = await self.run_op("list_achievements", limit=2, offset=4)
        self.assertEqual(self.calls(), [
            ("GET", "/user_accomplishment_games", {"user_id": ["7"], "limit": ["2"], "offset": ["4"]}, None),
            ("GET", "/user_accomplishment_games/status", {"user_id": ["7"]}, None),
        ])
        self.assertEqual(out, {"count": 1, "games": [{"id": 1, "name": "Hades"}], "sync_status": {"state": "done"}})

    async def test_synced_games_failures(self):
        self.wire(fail="/user_accomplishment_games")
        await self.fails("list_achievements", "api_error")
        self.wire(fail="/user_accomplishment_games/status")
        self.assertEqual((await self.run_op("list_achievements"))["sync_status"]["error"], "api_error")

    async def test_synced_games_need_a_session(self):
        self.wire()
        self.client = IBClient(self.net, SessionStore(MemoryKeyring()))
        await self.fails("list_achievements", "not_logged_in")
        self.assertEqual(self.calls(), [])

    async def test_bad_arguments_send_nothing(self):
        self.wire()
        for arguments in ({"limit": 101}, {"offset": -1}):
            await self.fails("list_achievements", "invalid_input", slug="hades--1", **arguments)
        await self.fails("list_achievements", "invalid_slug", slug="a b")
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
