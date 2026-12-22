"""Wishlist operations."""
from __future__ import annotations

import unittest

from fakes import FakeTransport, signed_in_client, use_temp_config

from infinitebacklog_mcp import registry
from infinitebacklog_mcp.ops import wishlist  # noqa: F401  (registers the operations)
from infinitebacklog_mcp.registry import OpError

GAME = {"id": 3, "name": "Hades", "slug": "hades--1"}
ROW = {"id": 40, "game_id": 3, "notes": "old", "preorder": True, "favourite": False, "site_extra": 1}
WISH = "/user_wishlists"

SLUG = ("GET", "/games/slug/hades--1", {}, None)
FIND = ("GET", WISH, {"user_id": ["7"], "game_id": ["3"]}, None)


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_temp_config(self)
        self.fresh()

    def fresh(self, *replies):
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        self.net.on("GET", "/games/slug/hades--1", [GAME])
        for reply in replies:
            self.net.on("GET", WISH, reply)

    async def run_op(self, operation, /, **arguments):
        return await registry.get(operation).run(self.client, arguments)

    async def refused(self, operation, /, **arguments):
        with self.assertRaises(OpError) as caught:
            await self.run_op(operation, **arguments)
        return caught.exception

    def sent(self):
        return [(c.method, c.path, c.params, c.body) for c in self.net.calls]

    def writes(self):
        return [c for c in self.net.calls if c.method != "GET"]


class ListTests(Case):
    async def test_one_page_with_total(self):
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        self.net.on("GET", WISH, [{**ROW, "game": GAME}], total=3)
        out = await self.run_op("list_wishlist", limit=1)
        self.assertEqual(self.sent(), [("GET", WISH, {"user_id": ["7"], "limit": ["1"], "offset": ["0"]}, None)])
        self.assertEqual((out["count"], out["total"], out["next_offset"]), (1, 3, 1))
        game = out["games"][0]
        self.assertEqual((game["slug"], game["wishlist_id"], game["notes"], game["favourite"]),
                         ("hades--1", 40, "old", False))

    async def test_fix7_long_notes_are_not_cut(self):
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        self.net.on("GET", WISH, [{"id": i, "notes": "x" * 2000, "game": GAME} for i in range(100)])
        out = await self.run_op("list_wishlist", limit=100)
        self.assertEqual((out["count"], len(out["games"][99]["notes"])), (100, 2000))

    async def test_a_500_raises(self):
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        self.net.on("GET", WISH, {"error": "down"}, status=500)
        self.assertEqual((await self.refused("list_wishlist")).code, "api_error")


class SaveTests(Case):
    async def test_a_new_entry_without_details(self):
        self.fresh([], [{"id": 40, "game_id": 3}])
        self.net.on("POST", WISH, {"id": 40})
        out = await self.run_op("save_wishlist_item", slug="hades--1")
        self.assertEqual(self.sent(), [SLUG, FIND, ("POST", WISH, {}, {"game_id": 3}), FIND])
        self.assertEqual((out["status"], out["wishlist"], out["game"]["slug"]), ("added", {"id": 40}, "hades--1"))

    async def test_a_change_sends_the_whole_entry(self):
        self.fresh([ROW])
        self.net.on("PUT", f"{WISH}/40", lambda call: call.body)
        out = await self.run_op("save_wishlist_item", slug="hades--1", notes="", preorder=False)
        body = {**ROW, "notes": "", "preorder": False}
        self.assertEqual(self.sent(), [SLUG, FIND, FIND, ("PUT", f"{WISH}/40", {}, body)])
        self.assertEqual(out["status"], "already_on_wishlist")
        self.assertEqual(out["wishlist"], {"id": 40, "preorder": False, "favourite": False})

    async def test_what_is_left_out_stays(self):
        self.fresh([ROW])
        self.net.on("PUT", f"{WISH}/40", lambda call: call.body)
        await self.run_op("save_wishlist_item", slug="hades--1", notes="new")
        self.assertEqual(self.writes()[0].body, {**ROW, "notes": "new"})

    async def test_an_entry_that_is_there_is_left_alone(self):
        self.fresh([ROW])
        out = await self.run_op("save_wishlist_item", slug="hades--1")
        self.assertEqual((out["status"], self.writes()), ("already_on_wishlist", []))

    async def test_bad_arguments_send_nothing(self):
        for arguments, code in (({"preorder": "maybe"}, "invalid_input"), ({"slug": "a b"}, "invalid_slug")):
            with self.subTest(arguments=arguments):
                error = await self.refused("save_wishlist_item", **{"slug": "hades--1", **arguments})
                self.assertEqual((error.code, error.failure, self.net.calls), (code, "input", []))

    async def test_fix1_a_failed_lookup_adds_nothing(self):
        for path in ("/games/slug/hades--1", WISH):
            with self.subTest(path=path):
                self.net = FakeTransport()
                self.client = signed_in_client(self.net)
                if path == WISH:
                    self.net.on("GET", "/games/slug/hades--1", [GAME])
                self.net.on("GET", path, {"error": "down"}, status=500)
                await self.refused("save_wishlist_item", slug="hades--1", notes="x")
                self.assertEqual(self.writes(), [])

    async def test_a_failed_second_read_does_not_overwrite(self):
        self.fresh([ROW])
        self.net.on("GET", WISH, {"error": "down"}, status=500)
        await self.refused("save_wishlist_item", slug="hades--1", notes="x")
        self.assertEqual(self.writes(), [])


if __name__ == "__main__":
    unittest.main()
