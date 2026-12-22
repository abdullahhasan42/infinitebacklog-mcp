"""Custom list operations, and the approval before anything public is saved."""
from __future__ import annotations

import unittest

from fakes import FakeTransport, signed_in_client, use_temp_config

from infinitebacklog_mcp import registry
from infinitebacklog_mcp.ops import lists
from infinitebacklog_mcp.registry import OpError

HADES = {"id": 3, "name": "Hades", "slug": "hades--1"}
CELESTE = {"id": 4, "name": "Celeste", "slug": "celeste"}
DRAFT = {
    "id": 5,
    "title": "Picks",
    "description": "<p>Good &amp; short</p>",
    "published": False,
    "ranked": False,
    "games": [{**HADES, "rank": 1, "site_extra": 1}],
    "user": {"id": 7, "username": "tester"},
    "post_feed": True,
    "site_extra": 1,
}
PUBLIC = {**DRAFT, "published": True}

HADES_CALL = ("GET", "/games/slug/hades--1", {}, None)
CELESTE_CALL = ("GET", "/games/slug/celeste", {}, None)
READ = ("GET", "/lists/5", {}, None)


class Approver:
    def __init__(self, agree=True, during=None):
        self.requests = []
        self.agree = agree
        self.during = during

    async def __call__(self, request):
        self.requests.append(request)
        if self.during:
            self.during()
        if not self.agree:
            raise OpError("not_approved", "You said no.", failure="input")


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_temp_config(self)
        self.fresh()

    def fresh(self, stored=DRAFT, **approver):
        self.net = FakeTransport()
        self.approver = Approver(**approver)
        self.client = signed_in_client(self.net, approver=self.approver)
        self.net.on("GET", "/games/slug/hades--1", [HADES])
        self.net.on("GET", "/games/slug/celeste", [CELESTE])
        if stored is not None:
            self.net.on("GET", "/lists/5", stored)
        self.net.on("POST", "/lists", lambda call: {**call.body, "id": 6})
        self.net.on("PUT", "/lists/5", lambda call: call.body)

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


class GetTests(Case):
    async def test_your_lists(self):
        row = {"id": 5, "title": "Picks", "published": False, "total_games": 1, "updated_at": 9, "banner": "x"}
        self.net.on("GET", "/lists", [row], total=2)
        out = await self.run_op("get_lists", limit=1)
        self.assertEqual(self.sent(), [("GET", "/lists", {"user_id": ["7"], "limit": ["1"], "offset": ["0"]}, None)])
        self.assertEqual(
            out,
            {"count": 1, "total": 2, "next_offset": 1,
             "lists": [{"id": 5, "title": "Picks", "published": False, "total_games": 1, "updated_at": 9}]},
        )

    async def test_one_list_with_its_games_in_order(self):
        out = await self.run_op("get_lists", list_id=5)
        self.assertEqual(self.sent(), [READ])
        self.assertEqual((out["list"]["title"], out["list"]["games"], out["list"]["user"]),
                         ("Picks", [HADES], "tester"))

    async def test_fix7_a_long_list_is_not_cut(self):
        games = [{"id": i, "name": "n" * 100, "slug": f"g{i}"} for i in range(1000)]
        self.fresh(stored={**DRAFT, "games": games})
        self.assertEqual(len((await self.run_op("get_lists", list_id=5))["list"]["games"]), 1000)

    async def test_failures(self):
        for reply, status, code in (({"e": 1}, 500, "api_error"), ([], 200, "list_not_found"),
                                    ("page", 200, "unexpected_reply")):
            with self.subTest(code=code):
                self.fresh(stored=None)
                self.net.on("GET", "/lists/5", reply, status=status)
                self.assertEqual((await self.refused("get_lists", list_id=5)).code, code)
        self.fresh()
        self.net.on("GET", "/lists", {"e": 1}, status=500)
        self.assertEqual((await self.refused("get_lists")).code, "api_error")


class CreateTests(Case):
    async def test_a_new_draft_asks_nobody(self):
        out = await self.run_op("save_list", title=" Picks ", games=["hades--1", "celeste", "hades--1"])
        body = {
            "banner": None, "description": "", "display": "grid",
            "games": [{**HADES, "rank": 1}, {**CELESTE, "rank": 2}], "list_template_id": None,
            "mature_content": False, "post_feed": False, "published": False, "ranked": False, "sorting": "list",
            "sorting_order": "asc", "spoilers": False, "tags": [], "title": "Picks", "type": "personal",
        }
        self.assertEqual(self.sent(), [HADES_CALL, CELESTE_CALL, HADES_CALL, ("POST", "/lists", {}, body)])
        self.assertEqual(self.approver.requests, [])
        self.assertEqual((out["status"], out["url"]), ("created", "https://infinitebacklog.net/lists/6"))
        self.assertEqual(out["list"]["games"], [HADES, CELESTE])

    async def test_a_new_public_list_is_asked_with_a_preview(self):
        await self.run_op("save_list", title="Picks", description="Best", games=["hades--1"], publish=True)
        request = self.approver.requests[0]
        self.assertEqual(request.risk, "publish")
        self.assertEqual(
            request.preview,
            {"title": "Picks", "change": "new public list", "games": 1, "game_names": ["Hades"],
             "description": "Best"},
        )
        self.assertEqual(len(self.writes()), 1)

    async def test_refusing_writes_nothing(self):
        self.fresh(agree=False)
        error = await self.refused("save_list", title="Picks", publish=True)
        self.assertEqual((error.code, self.writes()), ("not_approved", []))

    async def test_without_a_way_to_ask_nothing_is_published(self):
        self.client = signed_in_client(self.net)
        error = await self.refused("save_list", title="Picks", publish=True)
        self.assertEqual((error.code, self.writes()), ("approval_unavailable", []))

    async def test_a_failed_game_lookup_writes_nothing(self):
        self.net = FakeTransport()
        self.client = signed_in_client(self.net, approver=self.approver)
        self.net.on("GET", "/games/slug/hades--1", [HADES])
        self.net.on("GET", "/games/slug/celeste", {"e": 1}, status=500)
        await self.refused("save_list", title="Picks", games=["hades--1", "celeste"], publish=True)
        self.assertEqual((self.writes(), self.approver.requests), ([], []))


class EditTests(Case):
    async def test_a_draft_edit_sends_the_stored_list_and_asks_nobody(self):
        out = await self.run_op("save_list", list_id=5, add_games=["celeste"], spoilers=True)
        body = {
            **DRAFT, "spoilers": True, "post_feed": False,
            "games": [DRAFT["games"][0], {**CELESTE, "rank": 2}],
        }
        self.assertEqual(self.sent(), [CELESTE_CALL, READ, READ, ("PUT", "/lists/5", {}, body)])
        self.assertEqual((out["status"], self.approver.requests), ("updated", []))

    async def test_games_replaces_the_order_and_keeps_what_an_entry_carries(self):
        await self.run_op("save_list", list_id=5, games=["celeste", "hades--1"])
        self.assertEqual(
            self.writes()[0].body["games"],
            [{**CELESTE, "rank": 1}, {**HADES, "rank": 2, "site_extra": 1}],
        )

    async def test_removing_by_slug_or_id_and_emptying_the_text(self):
        for wanted in ("HADES--1", "3"):
            with self.subTest(wanted=wanted):
                self.fresh()
                await self.run_op("save_list", list_id=5, remove_games=[wanted], description="")
                body = self.writes()[0].body
                self.assertEqual((body["games"], body["description"], body["published"]), ([], "", False))

    async def test_a_name_that_is_not_on_the_list_writes_nothing(self):
        error = await self.refused("save_list", list_id=5, remove_games=["hades--1", "celeste"])
        self.assertEqual((error.code, error.details["games"]), ("game_not_on_list", ["celeste"]))
        self.assertEqual(self.writes(), [])

    async def test_a_draft_going_public_is_asked(self):
        out = await self.run_op("save_list", list_id=5, publish=True, add_games=["celeste"])
        request = self.approver.requests[0]
        self.assertEqual(request.risk, "publish")
        self.assertEqual(
            request.preview,
            {"title": "Picks", "change": "draft going public", "games": 2, "game_names": ["Hades", "Celeste"],
             "added": ["Celeste"], "added_count": 1, "description": "Good & short"},
        )
        self.assertTrue(out["list"]["published"])

    async def test_a_public_list_stays_public_and_is_asked_about_removals(self):
        self.fresh(stored=PUBLIC)
        await self.run_op("save_list", list_id=5, remove_games=["3"])
        preview = self.approver.requests[0].preview
        self.assertEqual((preview["change"], preview["games"], preview["removed"]),
                         ("edit of a public list", 0, ["Hades"]))
        self.assertTrue(self.writes()[0].body["published"])

    async def test_making_it_a_draft_asks_nobody(self):
        self.fresh(stored=PUBLIC)
        await self.run_op("save_list", list_id=5, publish=False)
        self.assertEqual((self.approver.requests, self.writes()[0].body["published"]), ([], False))

    async def test_refusing_an_edit_writes_nothing(self):
        self.fresh(stored=PUBLIC, agree=False)
        await self.refused("save_list", list_id=5, title="Other")
        self.assertEqual(self.writes(), [])

    async def test_the_lock_is_free_while_you_are_asked(self):
        from infinitebacklog_mcp.store import FileLock, config_dir

        def take_the_lock():
            with FileLock(config_dir() / "write.lock", 0):
                pass

        self.fresh(stored=PUBLIC, during=take_the_lock)
        await self.run_op("save_list", list_id=5, title="Other")
        self.assertEqual(len(self.writes()), 1)

    async def test_a_list_published_or_changed_while_saving_is_not_written(self):
        for first, second, arguments in (
            (DRAFT, PUBLIC, {"title": "Other"}),
            (PUBLIC, {**PUBLIC, "games": []}, {"title": "Other"}),
        ):
            with self.subTest(second=second["games"]):
                self.fresh(stored=first)
                self.net.on("GET", "/lists/5", second)
                error = await self.refused("save_list", list_id=5, **arguments)
                self.assertEqual((error.code, self.writes()), ("list_changed", []))

    async def test_someone_elses_list_is_refused(self):
        self.fresh(stored={**PUBLIC, "user": {"id": 8}})
        error = await self.refused("save_list", list_id=5, title="Mine")
        self.assertEqual((error.code, self.writes(), self.approver.requests), ("not_your_list", [], []))

    async def test_a_record_without_games_is_not_sent_back(self):
        self.fresh(stored={k: v for k, v in DRAFT.items() if k != "games"})
        error = await self.refused("save_list", list_id=5, title="Other")
        self.assertEqual((error.code, self.writes()), ("unexpected_reply", []))

    async def test_a_500_on_each_read_writes_nothing(self):
        self.fresh(stored=None)
        self.net.on("GET", "/lists/5", {"e": 1}, status=500)
        await self.refused("save_list", list_id=5, title="Other")
        self.assertEqual(self.writes(), [])
        self.fresh()
        self.net.on("GET", "/lists/5", {"e": 1}, status=500)
        await self.refused("save_list", list_id=5, title="Other")
        self.assertEqual(self.writes(), [])


class CheckTests(Case):
    async def test_bad_arguments_send_nothing(self):
        cases = (
            ({}, "invalid_title"),
            ({"title": " "}, "invalid_title"),
            ({"title": "x" * 101}, "invalid_title"),
            ({"list_id": 5, "title": ""}, "invalid_title"),
            ({"title": "T", "add_games": ["celeste"]}, "conflicting_fields"),
            ({"title": "T", "remove_games": ["celeste"]}, "conflicting_fields"),
            ({"list_id": 5, "games": ["celeste"], "add_games": ["celeste"]}, "conflicting_fields"),
            ({"list_id": 5}, "nothing_to_change"),
            ({"list_id": 5, "add_games": []}, "nothing_to_change"),
            ({"title": "T", "games": ["hades--1", "a b"]}, "invalid_slug"),
            ({"list_id": "abc"}, "invalid_input"),
        )
        for arguments, code in cases:
            with self.subTest(arguments=arguments):
                error = await self.refused("save_list", **arguments)
                self.assertEqual((error.code, error.failure, self.net.calls), (code, "input", []))


class HelperTests(unittest.TestCase):
    def test_body_and_lookup_helpers(self):
        body = lists.list_body("T", "", [dict(HADES)])
        self.assertIs(body["published"], False)
        self.assertEqual(body["games"], [{**HADES, "rank": 1}])
        self.assertTrue(callable(lists._owned_list))


if __name__ == "__main__":
    unittest.main()
