"""Play record operations: the calls they send, their checks, and what a failed lookup does."""
from __future__ import annotations

import unittest

from fakes import FakeTransport, signed_in_client, use_temp_config

from infinitebacklog_mcp import registry
from infinitebacklog_mcp.ops import play_records
from infinitebacklog_mcp.registry import OpError

GAME = {"id": 3, "name": "Hades", "slug": "hades--1"}
COPY = {"id": 11, "game_id": 3, "platform_id": 6, "gameplay_stats_id": 50, "site_extra": 1}
OTHER = {"id": 12, "game_id": 3, "platform_id": 48, "gameplay_stats_id": None}
BOSSES = {
    "id": 8,
    "name": "Bosses",
    "type": "checkbox",
    "columns": 1,
    "data": [{"order": 1, "name": "Megaera", "unlocked": False, "earned_date": "2026-01-02", "site_extra": 1}],
    "children": [{"id": 9, "name": "Secret", "type": "keyValue", "columns": 1, "data": []}],
    "site_extra": 1,
}
NOTE = {"id": 10, "name": "Note", "type": "text", "columns": 1, "data": [{"order": 1, "content": "<p>Old</p>"}]}
STATS = {"id": 50, "collection_games": [11], "categories": [BOSSES, NOTE], "site_extra": 1}

SLUG = ("GET", "/games/slug/hades--1", {}, None)
COPIES = ("GET", "/user_collections", {"user_id": ["7"], "game_id": ["3"]}, None)
READ = ("GET", "/user_collection_gameplay_stats/50", {}, None)


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_temp_config(self)
        self.fresh()

    def fresh(self, copies=None, stats=STATS):
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        self.net.on("GET", "/games/slug/hades--1", [GAME])
        self.net.on("GET", "/user_collections", [COPY] if copies is None else copies)
        self.net.on("GET", "/user_collection_gameplay_stats/50", stats)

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
    async def test_categories_come_back_with_numbered_rows(self):
        out = await self.run_op("list_play_records", slug="hades--1")
        self.assertEqual(self.sent(), [SLUG, COPIES, READ])
        self.assertEqual((out["collection_id"], out["play_records_id"], out["shared_with_copies"]), (11, 50, [11]))
        self.assertEqual((out["game"]["name"], out["game"]["slug"]), ("Hades", "hades--1"))
        self.assertEqual([c["name"] for c in out["categories"]], ["Bosses", "Note"])
        self.assertEqual(out["categories"][0]["rows"][0]["row"], 1)
        self.assertEqual(out["categories"][0]["children"][0]["name"], "Secret")

    async def test_one_category_by_name_or_id_and_an_unknown_one_lists_the_names(self):
        for wanted in ("secret", "9"):
            out = await self.run_op("list_play_records", slug="hades--1", category=wanted)
            self.assertEqual([c["name"] for c in out["categories"]], ["Secret"])
        error = await self.refused("list_play_records", slug="hades--1", category="Keys")
        self.assertEqual((error.code, error.failure), ("category_not_found", "not_found"))
        self.assertEqual(error.details["have"], ["Bosses", "Secret", "Note"])

    async def test_a_copy_without_play_records_has_no_categories_and_is_not_read(self):
        self.fresh(copies=[{**COPY, "gameplay_stats_id": None}])
        out = await self.run_op("list_play_records", slug="hades--1")
        self.assertEqual((out["categories"], self.sent()), ([], [SLUG, COPIES]))

    async def test_fix7_a_long_category_is_not_cut(self):
        rows = [{"order": i, "name": f"Item {i}", "value": "x" * 200} for i in range(1, 301)]
        self.fresh(stats={**STATS, "categories": [{"id": 8, "name": "Big", "type": "keyValue", "data": rows}]})
        out = await self.run_op("list_play_records", slug="hades--1", category="Big")
        self.assertEqual(len(out["categories"][0]["rows"]), 300)

    async def test_a_failed_or_odd_lookup_raises(self):
        for path in ("/games/slug/hades--1", "/user_collections", "/user_collection_gameplay_stats/50"):
            with self.subTest(path=path):
                self.net = FakeTransport()
                self.client = signed_in_client(self.net)
                for good, reply in (("/games/slug/hades--1", [GAME]), ("/user_collections", [COPY])):
                    if good != path:
                        self.net.on("GET", good, reply)
                self.net.on("GET", path, {"error": "down"}, status=500)
                self.assertEqual((await self.refused("list_play_records", slug="hades--1")).code, "api_error")
        self.fresh(stats=[])
        self.assertEqual((await self.refused("list_play_records", slug="hades--1")).code, "unexpected_reply")


class CategoryTests(Case):
    async def test_editing_sends_the_stored_category_with_only_the_change(self):
        self.net.on("PUT", "/user_collection_gameplay_stats/50/categories/8", lambda call: call.body)
        out = await self.run_op(
            "set_play_record_category", slug="hades--1", name="bosses", columns=2, rename="Foes", date_available=True
        )
        body = {k: v for k, v in BOSSES.items() if k != "children"}
        body.update(columns=2, name="Foes", date_available=True)
        self.assertEqual(
            self.sent(), [SLUG, COPIES, READ, ("PUT", "/user_collection_gameplay_stats/50/categories/8", {}, body)]
        )
        self.assertEqual((out["status"], out["category"]["name"], out["category"]["columns"]), ("updated", "Foes", 2))

    async def test_renaming_a_category_that_is_not_there_creates_nothing(self):
        with self.assertRaises(OpError) as raised:
            await self.run_op("set_play_record_category", slug="hades--1", name="Nope", rename="Foes")
        self.assertEqual((raised.exception.code, self.sent()), ("category_not_found", [SLUG, COPIES, READ]))

    async def test_a_new_category_creates_the_play_records_object_first(self):
        self.fresh(copies=[{**COPY, "gameplay_stats_id": None}], stats={**STATS, "categories": []})
        self.net.on("POST", "/user_collections/11/gameplay_stats", {"id": 50})
        self.net.on("POST", "/user_collection_gameplay_stats/50/categories", lambda call: {**call.body, "id": 20})
        out = await self.run_op(
            "set_play_record_category", slug="hades--1", name=" Builds ", type="table", table_columns=3
        )
        body = {
            "name": "Builds", "bordered": False, "columns": 1, "type": "table", "description_available": False,
            "date_available": False, "data": [{"values": ["", "", ""], "order": 1}], "order": 1, "icon": None,
            "parent_id": None, "icon_size": "small", "dlc_game_id": None, "bundled_game_id": None,
        }
        self.assertEqual(
            self.sent(),
            [SLUG, COPIES, ("POST", "/user_collections/11/gameplay_stats", {}, None), READ,
             ("POST", "/user_collection_gameplay_stats/50/categories", {}, body)],
        )
        self.assertEqual((out["status"], out["category"]["id"], out["play_records_id"]), ("created", 20, 50))

    async def test_text_category_under_a_parent_and_the_old_type_names(self):
        self.net.on("POST", "/user_collection_gameplay_stats/50/categories", lambda call: call.body)
        await self.run_op("set_play_record_category", slug="hades--1", name="Ideas", type="notes", parent="Bosses")
        body = self.writes()[0].body
        self.assertEqual(
            (body["type"], body["parent_id"], body["order"], body["data"]),
            ("text", 8, 2, [{"content": "", "order": 1}]),
        )

    async def test_bad_arguments_send_nothing(self):
        cases = (
            ({"name": " "}, "name_required"),
            ({"name": "Bosses", "rename": ""}, "name_required"),
            ({"name": "Bosses", "type": "chart"}, "unknown_type"),
            ({"name": "Bosses", "columns": 3}, "invalid_input"),
            ({"name": "Bosses", "table_columns": 13}, "invalid_input"),
        )
        for arguments, code in cases:
            with self.subTest(arguments=arguments):
                error = await self.refused("set_play_record_category", slug="hades--1", **arguments)
                self.assertEqual((error.code, error.failure, self.net.calls), (code, "input", []))

    async def test_type_change_and_unknown_parent_write_nothing(self):
        error = await self.refused("set_play_record_category", slug="hades--1", name="Bosses", type="table")
        self.assertEqual(error.code, "type_change_not_supported")
        error = await self.refused("set_play_record_category", slug="hades--1", name="New", parent="Nope")
        self.assertEqual((error.code, self.writes()), ("parent_not_found", []))

    async def test_a_500_on_each_lookup_writes_nothing(self):
        for path in ("/games/slug/hades--1", "/user_collections", "/user_collection_gameplay_stats/50"):
            with self.subTest(path=path):
                self.net = FakeTransport()
                self.client = signed_in_client(self.net)
                for good, reply in (("/games/slug/hades--1", [GAME]), ("/user_collections", [COPY])):
                    if good != path:
                        self.net.on("GET", good, reply)
                self.net.on("GET", path, {"error": "down"}, status=500)
                await self.refused("set_play_record_category", slug="hades--1", name="Bosses")
                self.assertEqual(self.writes(), [])


class RowTests(Case):
    PUT = "/user_collection_gameplay_stats/50/categories/8"

    async def test_adding_keeps_the_stored_category_and_rows(self):
        self.net.on("PUT", self.PUT, lambda call: call.body)
        out = await self.run_op("set_play_record", slug="hades--1", category="Bosses", name="Hydra", value="yes")
        body = {k: v for k, v in BOSSES.items() if k != "children"}
        body["data"] = [
            BOSSES["data"][0],
            {"order": 2, "icon": "", "unlocked": True, "earned_date": None, "name": "Hydra"},
        ]
        self.assertEqual(self.sent(), [SLUG, COPIES, READ, ("PUT", self.PUT, {}, body)])
        self.assertEqual((out["row"], len(out["category"]["rows"])), (2, 2))

    async def test_update_by_name_changes_one_field_and_an_empty_date_removes_it(self):
        self.net.on("PUT", self.PUT, lambda call: call.body)
        await self.run_op(
            "set_play_record", slug="hades--1", category="8", action="update", name="megaera", earned_date=""
        )
        row = self.writes()[0].body["data"][0]
        self.assertEqual(
            row,
            {"order": 1, "name": "megaera", "unlocked": False, "earned_date": None, "site_extra": 1, "icon": ""},
        )

    async def test_update_by_number_changes_that_row_and_no_other(self):
        rows = [{"order": n, "name": name, "unlocked": False, "earned_date": None, "icon": ""}
                for n, name in enumerate(("One", "Two", "Three"), 1)]
        self.fresh(stats={**STATS, "categories": [{**BOSSES, "data": rows}]})
        self.net.on("PUT", self.PUT, lambda call: call.body)
        await self.run_op("set_play_record", slug="hades--1", category="8", action="update", row=2, unlocked=True)
        self.assertEqual(self.writes()[0].body["data"], [rows[0], {**rows[1], "unlocked": True}, rows[2]])

    async def test_each_row_type(self):
        cases = (
            ("keyValue", {"value": ""}, {"value": ""}),
            ("progress", {"value": "3/10"}, {"progress_earned": 3.0, "progress_total": 10.0}),
            ("progress", {"progress_earned": "4"}, {"progress_earned": 4.0, "progress_total": 0}),
            ("table", {"value": "a | b"}, {"values": ["a", "b"]}),
            ("table", {"values": ["c"]}, {"values": ["c"]}),
            ("text", {"content": "Hi"}, {"content": "<p>Hi</p>"}),
            ("text", {"value": "From value"}, {"content": "<p>From value</p>"}),
        )
        for kind, arguments, expected in cases:
            with self.subTest(kind=kind, arguments=arguments):
                self.fresh(stats={**STATS, "categories": [{"id": 8, "name": "C", "type": kind, "data": []}]})
                self.net.on("PUT", self.PUT, lambda call: call.body)
                await self.run_op("set_play_record", slug="hades--1", category="C", **arguments)
                row = self.writes()[0].body["data"][0]
                self.assertEqual({k: row[k] for k in expected}, expected)

    async def test_input_checks_send_nothing(self):
        cases = (
            ({"action": "update", "row": 1}, "nothing_to_change"),
            ({"action": "update", "name": "Megaera"}, "nothing_to_change"),
            ({"row": 0}, "invalid_input"),
            ({"action": "remove"}, "invalid_input"),
        )
        for arguments, code in cases:
            with self.subTest(arguments=arguments):
                error = await self.refused("set_play_record", slug="hades--1", category="Bosses", **arguments)
                self.assertEqual((error.code, self.net.calls), (code, []))

    async def test_what_is_found_wrong_after_reading_writes_nothing(self):
        cases = (
            ({"category": "Nope", "name": "x"}, "category_not_found"),
            ({"category": "Note", "content": "x"}, "text_has_one_row"),
            ({"category": "Bosses", "action": "update", "row": 5, "unlocked": True}, "row_not_found"),
            ({"category": "Bosses", "action": "update", "name": "Nobody", "unlocked": True}, "row_not_found"),
        )
        for arguments, code in cases:
            with self.subTest(code=code):
                error = await self.refused("set_play_record", slug="hades--1", **arguments)
                self.assertEqual((error.code, self.writes()), (code, []))
        self.fresh(copies=[{**COPY, "gameplay_stats_id": None}])
        error = await self.refused("set_play_record", slug="hades--1", category="Bosses", name="x")
        self.assertEqual((error.code, self.writes()), ("no_play_records", []))

    async def test_a_500_on_each_lookup_writes_nothing(self):
        for path in ("/games/slug/hades--1", "/user_collections", "/user_collection_gameplay_stats/50"):
            with self.subTest(path=path):
                self.net = FakeTransport()
                self.client = signed_in_client(self.net)
                for good, reply in (("/games/slug/hades--1", [GAME]), ("/user_collections", [COPY])):
                    if good != path:
                        self.net.on("GET", good, reply)
                self.net.on("GET", path, {"error": "down"}, status=500)
                await self.refused("set_play_record", slug="hades--1", category="Bosses", name="x")
                self.assertEqual(self.writes(), [])


class LinkTests(Case):
    COPY_PATH = "/user_collection_gameplay_stats/50/copy"
    PATCH = "/user_collection_gameplay_stats/50"

    def setUp(self):
        super().setUp()
        self.fresh(copies=[COPY, OTHER])

    async def link(self, action, source=11, target=12):
        return await self.run_op(
            "link_play_records",
            slug="hades--1",
            from_collection_id=source,
            to_collection_id=target,
            action=action,
        )

    async def test_copy(self):
        self.net.on("POST", self.COPY_PATH, {"id": 60})
        out = await self.link("copy")
        self.assertEqual(self.sent(), [SLUG, COPIES, ("POST", self.COPY_PATH, {}, {"user_collection_id": 12})])
        self.assertEqual(out, {"status": "copied", "play_records_id": 60})

    async def test_share_sends_the_whole_record(self):
        self.net.on("PATCH", self.PATCH, lambda call: call.body)
        out = await self.link("share")
        body = {**STATS, "collection_games": [11, 12]}
        self.assertEqual(self.sent(), [SLUG, COPIES, READ, ("PATCH", self.PATCH, {}, body)])
        self.assertEqual(out, {"status": "shared", "play_records_id": 50, "shared_with": [11, 12]})

    async def test_unshare_leaves_the_other_copy_out(self):
        self.fresh(
            copies=[COPY, {**OTHER, "gameplay_stats_id": 50}],
            stats={**STATS, "collection_games": [{"id": 11}, {"id": 12}]},
        )
        self.net.on("PATCH", self.PATCH, lambda call: call.body)
        out = await self.link("unshare")
        self.assertEqual(self.writes()[0].body["collection_games"], [{"id": 11}])
        self.assertEqual(out["shared_with"], [11])

    async def test_every_check_of_the_two_old_tools(self):
        cases = (
            ("copy", [COPY, OTHER], {"target": 99}, "collection_id_not_found"),
            ("share", [{**COPY, "gameplay_stats_id": None}, OTHER], {}, "no_play_records"),
            ("copy", [COPY, {**OTHER, "gameplay_stats_id": 50}], {}, "target_has_play_records"),
            ("share", [COPY, {**OTHER, "gameplay_stats_id": 51}], {}, "target_has_play_records"),
            ("unshare", [COPY, OTHER], {"target": 11}, "cannot_unshare_source"),
        )
        for action, copies, extra, code in cases:
            with self.subTest(code=code, action=action):
                self.fresh(copies=copies)
                self.net.on("GET", "/startup", {"platforms": []})
                with self.assertRaises(OpError) as caught:
                    await self.link(action, **extra)
                self.assertEqual((caught.exception.code, self.writes()), (code, []))

    async def test_a_record_without_its_member_list_is_not_sent_back(self):
        self.fresh(copies=[COPY, OTHER], stats={"id": 50, "categories": []})
        with self.assertRaises(OpError) as caught:
            await self.link("share")
        self.assertEqual((caught.exception.code, self.writes()), ("unexpected_reply", []))

    async def test_a_500_on_each_lookup_writes_nothing(self):
        for path in ("/games/slug/hades--1", "/user_collections", "/user_collection_gameplay_stats/50"):
            with self.subTest(path=path):
                self.net = FakeTransport()
                self.client = signed_in_client(self.net)
                for good, reply in (("/games/slug/hades--1", [GAME]), ("/user_collections", [COPY, OTHER])):
                    if good != path:
                        self.net.on("GET", good, reply)
                self.net.on("GET", path, {"error": "down"}, status=500)
                with self.assertRaises(OpError):
                    await self.link("share")
                self.assertEqual(self.writes(), [])


class HelperTests(unittest.TestCase):
    def test_lookup_helpers_stay_importable(self):
        self.assertEqual(play_records._find_category(STATS, "secret")["id"], 9)
        self.assertEqual([c["id"] for c in play_records._walk(STATS["categories"])], [8, 9, 10])
        self.assertEqual(play_records._summarize(NOTE)["rows"], [{"row": 1, "content": "<p>Old</p>"}])


if __name__ == "__main__":
    unittest.main()
