"""Tag operations."""
from __future__ import annotations

import unittest

from fakes import FakeTransport, signed_in_client, use_temp_config

from infinitebacklog_mcp import registry
from infinitebacklog_mcp.ops import tags
from infinitebacklog_mcp.registry import OpError

GAME = {"id": 3, "name": "Hades", "slug": "hades--1"}
COZY = {"id": 1, "name": "Cozy", "color": "#111111", "description": "d"}
HARD = {"id": 2, "name": "Hard", "color": "#222222", "description": ""}
COPY = {"id": 11, "game_id": 3, "platform_id": 6, "tags": [COZY], "site_extra": 1}
TAGS = "/user_collection_tags"
SAVE = "/user_collections/bulk"

SLUG = ("GET", "/games/slug/hades--1", {}, None)
COPIES = ("GET", "/user_collections", {"user_id": ["7"], "game_id": ["3"]}, None)
STARTUP = ("GET", "/startup", {}, None)


def page(offset):
    params = {"user_id": ["7"], "limit": ["100"], "offset": [str(offset)],
              "sort_field": ["name"], "sort_order": ["asc"]}
    return ("GET", TAGS, params, None)


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_temp_config(self)
        self.fresh()

    def fresh(self, library=(COZY, HARD), failing=None):
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        routes = (
            ("/games/slug/hades--1", [GAME]),
            ("/user_collections", [COPY]),
            (TAGS, list(library)),
            ("/startup", {"platforms": [{"id": 6, "name": "Windows PC"}]}),
        )
        for path, reply in routes:
            if path != failing:
                self.net.on("GET", path, reply)
        if failing:
            self.net.on("GET", failing, {"error": "down"}, status=500)
        self.net.on("POST", SAVE, lambda call: call.body)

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
    async def test_every_page_is_read(self):
        first = [{"id": i, "name": f"t{i}"} for i in range(100)]
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        self.net.on("GET", TAGS, first)
        self.net.on("GET", TAGS, [HARD])
        out = await self.run_op("list_tags")
        self.assertEqual(self.sent(), [page(0), page(100)])
        self.assertEqual((out["count"], out["tags"][-1]), (101, {"id": 2, "name": "Hard", "color": "#222222"}))

    async def test_no_tags_says_how_to_get_some(self):
        self.fresh(library=())
        out = await self.run_op("list_tags")
        self.assertEqual((out["count"], out["tags"]), (0, []))
        self.assertIn("supporter", out["note"])

    async def test_fix1_a_failed_page_raises_instead_of_a_short_library(self):
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        self.net.on("GET", TAGS, [{"id": i, "name": f"t{i}"} for i in range(100)])
        self.net.on("GET", TAGS, {"error": "down"}, status=500)
        self.assertEqual((await self.refused("list_tags")).code, "api_error")


class SetTests(Case):
    async def test_add_and_remove_send_the_whole_copy(self):
        out = await self.run_op("set_tags", slug="hades--1", add=[" hard ", "HARD"], remove=["cozy"])
        row = {**COPY, "tags": [HARD]}
        self.assertEqual(self.sent(), [STARTUP, SLUG, COPIES, page(0), ("POST", SAVE, {}, [row])])
        self.assertEqual((out["changed"], out["copy"]["tags"]), (["tags"], [{"id": 2, "name": "Hard"}]))
        self.assertNotIn("created", out)

    async def test_a_missing_tag_is_created_when_asked(self):
        new = {"id": 9, "name": "New", "color": "#abcdef", "description": ""}
        self.net.on("POST", TAGS, new)
        out = await self.run_op("set_tags", slug="hades--1", add=["New"], create_missing=True, color="#abcdef")
        self.assertEqual(
            self.sent()[4:],
            [("POST", TAGS, {}, {"name": "New", "description": "", "color": "#abcdef"}),
             ("POST", SAVE, {}, [{**COPY, "tags": [COZY, new]}])],
        )
        self.assertEqual(out["created"], ["New"])

    async def test_a_missing_tag_stops_everything_before_any_write(self):
        error = await self.refused("set_tags", slug="hades--1", add=["Hard", "Nope"], remove=["Cozy"])
        self.assertEqual((error.code, error.failure, error.details["tags"]), ("tag_missing", "not_found", ["Nope"]))
        self.assertEqual(self.writes(), [])

    async def test_nothing_differs_nothing_is_sent(self):
        out = await self.run_op("set_tags", slug="hades--1", add=["cozy"], remove=["Hard"])
        self.assertEqual((out["changed"], self.writes()), ([], []))

    async def test_bad_arguments_send_nothing(self):
        cases = (
            ({}, "nothing_to_change"),
            ({"add": [" "]}, "nothing_to_change"),
            ({"add": ["a"], "remove": ["A"]}, "conflicting_fields"),
            ({"add": ["a"], "color": "red"}, "invalid_color"),
            ({"add": "a,b"}, "invalid_input"),
        )
        for arguments, code in cases:
            with self.subTest(arguments=arguments):
                error = await self.refused("set_tags", slug="hades--1", **arguments)
                self.assertEqual((error.code, error.failure, self.net.calls), (code, "input", []))

    async def test_fix1_a_failed_tag_lookup_never_creates_a_second_tag(self):
        for path in ("/games/slug/hades--1", "/user_collections", TAGS):
            with self.subTest(path=path):
                self.fresh(failing=path)
                error = await self.refused("set_tags", slug="hades--1", add=["Hard"], create_missing=True)
                self.assertEqual((error.code, self.writes()), ("api_error", []))

    async def test_a_supporter_refusal_leaves_the_copy_alone(self):
        self.net.on("POST", TAGS, {"errors": [{"code": "FORBIDDEN"}]}, status=403)
        error = await self.refused("set_tags", slug="hades--1", add=["New"], create_missing=True)
        self.assertEqual(error.code, "feature_locked")
        self.assertEqual([c.path for c in self.writes()], [TAGS])


class HelperTests(unittest.TestCase):
    def test_all_tags_stays_importable(self):
        self.assertTrue(callable(tags.all_tags))


if __name__ == "__main__":
    unittest.main()
