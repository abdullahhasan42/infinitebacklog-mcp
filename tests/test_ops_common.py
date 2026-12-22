"""The helpers every operation shares."""
from __future__ import annotations

import unittest

from fakes import FakeTransport, signed_in_client, use_temp_config

from infinitebacklog_mcp.ops.common import compact, paged, part, update_copy
from infinitebacklog_mcp.registry import OpError
from infinitebacklog_mcp.store import FileLock, config_dir

GAME = {"id": 3, "name": "Hades", "slug": "hades--1"}
COPY = {"id": 11, "game_id": 3, "platform_id": 6, "status": "unplayed", "notes": "", "site_extra": 1}


class ShapeTests(unittest.TestCase):
    def test_compact_drops_empty_values_and_keeps_zero_and_false(self):
        self.assertEqual(
            compact({"a": None, "b": "", "c": [], "d": {"e": None}, "f": 0, "g": False, "h": [{"i": None, "j": 1}]}),
            {"f": 0, "g": False, "h": [{"j": 1}]},
        )

    def test_next_offset_appears_only_when_more_may_follow(self):
        rows = [1, 2]
        self.assertEqual(paged("x", rows, total=5, limit=2, offset=0),
                         {"count": 2, "x": rows, "total": 5, "next_offset": 2})
        self.assertNotIn("next_offset", paged("x", rows, total=4, limit=2, offset=2))
        self.assertEqual(paged("x", rows, total=None, limit=2, offset=4)["next_offset"], 6)
        self.assertNotIn("next_offset", paged("x", rows, total=None, limit=3, offset=0))
        self.assertNotIn("next_offset", paged("x", [], total=9, limit=2, offset=20))


class ClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_temp_config(self)
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        self.net.on("GET", "/startup", {"platforms": [{"id": 6, "name": "Windows PC"}]})
        self.net.on("GET", "/games/slug/hades--1", [GAME])

    async def test_a_failed_part_shows_its_error_and_a_lost_sign_in_stops_everything(self):
        async def fail(failure):
            raise OpError("api_error", "No.", failure=failure)

        self.assertEqual((await part(fail("api")))["error"], "api_error")
        for failure in ("sign_in", "network"):
            with self.subTest(failure=failure), self.assertRaises(OpError):
                await part(fail(failure))

    async def test_update_copy_sends_the_whole_row_with_only_the_change(self):
        self.net.on("GET", "/user_collections", [COPY])
        self.net.on("POST", "/user_collections/bulk", lambda call: call.body)
        out = await update_copy(self.client, "hades--1", None, lambda found: {"notes": "Good"})
        self.assertEqual(self.net.seen("POST", "/user_collections/bulk")[0].body, [{**COPY, "notes": "Good"}])
        self.assertEqual((out["changed"], out["copy"]["platform"], out["game"]["slug"]),
                         (["notes"], "Windows PC", "hades--1"))

    async def test_update_copy_holds_the_write_lock_from_the_read_to_the_save(self):
        busy = []

        def answer(reply):
            def check(call):
                try:
                    with FileLock(config_dir() / "write.lock", 0):
                        busy.append(False)
                except OpError:
                    busy.append(True)
                return reply

            return check

        self.net.on("GET", "/user_collections", answer([COPY]))
        self.net.on("POST", "/user_collections/bulk", answer([COPY]))
        await update_copy(self.client, "hades--1", None, lambda found: {"notes": "x"})
        self.assertEqual(busy, [True, True])

    async def test_update_copy_shows_every_stored_field_that_was_saved(self):
        self.net.on("GET", "/user_collections", [COPY])
        self.net.on("POST", "/user_collections/bulk", lambda call: call.body)
        out = await update_copy(self.client, "hades--1", None, lambda found: {"region": "pal", "notes": ""})
        self.assertEqual((out["copy"]["region"], "notes" in out["copy"]), ("pal", False))

    async def test_a_failed_platform_lookup_stops_before_anything_is_saved(self):
        self.net = FakeTransport()
        self.net.on("GET", "/startup", {"error": "down"}, status=500)
        self.client = signed_in_client(self.net)
        with self.assertRaises(OpError):
            await update_copy(self.client, "hades--1", None, lambda found: {"notes": "x"})
        self.assertEqual(self.net.seen("POST", "/user_collections/bulk"), [])

    async def test_update_copy_sends_nothing_when_nothing_differs(self):
        self.net.on("GET", "/user_collections", [COPY])
        out = await update_copy(self.client, "hades--1", None, lambda found: {})
        self.assertEqual((out["changed"], self.net.seen("POST", "/user_collections/bulk")), ([], []))

    async def test_a_failed_lookup_writes_nothing(self):
        self.net.on("GET", "/user_collections", {"error": "down"}, status=500)
        with self.assertRaises(OpError):
            await update_copy(self.client, "hades--1", None, lambda found: {"notes": "x"})
        self.assertEqual(self.net.seen("POST", "/user_collections/bulk"), [])


if __name__ == "__main__":
    unittest.main()
