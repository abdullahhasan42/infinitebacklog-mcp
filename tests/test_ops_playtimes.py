"""Playtime figure operations: public, so always asked, and never sent as 0 by accident."""
from __future__ import annotations

import unittest

from fakes import FakeTransport, signed_in_client, use_temp_config

from infinitebacklog_mcp import registry
from infinitebacklog_mcp.ops import playtimes
from infinitebacklog_mcp.registry import OpError

STORED = {"id": 80, "campaign_completed": 600, "completed": 900, "site_extra": 1}
GAME = {"id": 3, "name": "Hades", "slug": "hades--1", "user_playtime": None}
SUBMITTED = {**GAME, "user_playtime": STORED}
BEATEN = {"id": 11, "game_id": 3, "completion": "campaignCompleted"}

SLUG = ("GET", "/games/slug/hades--1", {"expand": ["full"]}, None)
COPIES = ("GET", "/user_collections", {"user_id": ["7"], "game_id": ["3"]}, None)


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

    def fresh(self, game=SUBMITTED, copies=(BEATEN,), **approver):
        self.net = FakeTransport()
        self.approver = Approver(**approver)
        self.client = signed_in_client(self.net, approver=self.approver)
        self.net.on("GET", "/games/slug/hades--1", [game])
        self.net.on("GET", "/user_collections", list(copies))
        self.net.on("PUT", "/user_playtimes/80", lambda call: call.body)
        self.net.on("POST", "/user_playtimes", lambda call: call.body)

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
    PARAMS = {"user_id": ["7"], "limit": ["25"], "offset": ["0"], "sort_field": ["updated_at"],
              "sort_order": ["desc"]}

    async def test_short_rows(self):
        row = {**STORED, "updated_at": 5, "game": GAME, "user": {"id": 7}}
        self.net.on("GET", "/user_playtimes", [row], total=1)
        out = await self.run_op("list_playtime_contributions")
        self.assertEqual(self.sent(), [("GET", "/user_playtimes", self.PARAMS, None)])
        line = out["contributions"][0]
        self.assertEqual(sorted(line), ["beaten_minutes", "completed_minutes", "game", "id", "updated_at"])
        self.assertEqual((line["beaten_minutes"], line["completed_minutes"], out["total"]), (600, 900, 1))

    async def test_fix7_a_full_page_is_not_cut(self):
        self.net.on("GET", "/user_playtimes", [{**STORED, "game": {**GAME, "name": "n" * 500}}] * 100)
        out = await self.run_op("list_playtime_contributions", limit=100)
        self.assertEqual(out["count"], 100)

    async def test_a_500_raises(self):
        self.net.on("GET", "/user_playtimes", {"e": 1}, status=500)
        self.assertEqual((await self.refused("list_playtime_contributions")).code, "api_error")


class SubmitTests(Case):
    async def test_fix8_sending_only_the_time_to_beat_keeps_the_time_to_complete(self):
        out = await self.run_op("submit_playtime", slug="hades--1", beaten_hours=11)
        body = {"campaign_completed": 660, "completed": 900}
        self.assertEqual(
            self.sent(), [SLUG, COPIES, SLUG, COPIES, ("PUT", "/user_playtimes/80", {}, body)]
        )
        self.assertEqual((out["status"], out["beaten_minutes"], out["completed_minutes"]), ("updated", 660, 900))

    async def test_fix8_sending_only_the_time_to_complete_keeps_the_time_to_beat(self):
        await self.run_op("submit_playtime", slug="hades--1", completed_minutes=1000)
        self.assertEqual(self.writes()[0].body, {"campaign_completed": 600, "completed": 1000})

    async def test_fix8_a_record_without_both_names_is_not_overwritten_with_zero(self):
        self.fresh(game={**GAME, "user_playtime": {"id": 80, "beaten": 600}})
        error = await self.refused("submit_playtime", slug="hades--1", beaten_hours=1)
        self.assertEqual((error.code, self.writes(), self.approver.requests), ("unexpected_reply", [], []))

    async def test_a_first_submission_goes_to_the_parent_of_a_version(self):
        self.fresh(game={**GAME, "category": 0, "version_parent": {"id": 2}})
        out = await self.run_op("submit_playtime", slug="hades--1", beaten_hours=10)
        self.assertEqual(
            self.writes()[0].body, {"game_id": 2, "campaign_completed": 600, "completed": 0}
        )
        self.assertEqual(out["status"], "created")
        self.assertEqual(self.approver.requests[0].preview["stored_now"], "nothing yet")

    async def test_the_approval_shows_both_final_figures_and_the_stored_ones(self):
        await self.run_op("submit_playtime", slug="hades--1", beaten_hours=11, beaten_minutes=5)
        request = self.approver.requests[0]
        self.assertEqual(request.risk, "playtime")
        self.assertEqual(
            request.preview,
            {
                "game": "Hades",
                "time_to_beat": "11 h 5 min",
                "time_to_complete": "15 h 0 min",
                "stored_now": {"time_to_beat": "10 h 0 min", "time_to_complete": "15 h 0 min"},
                "note": "These figures are public. They cannot be deleted, only changed.",
            },
        )

    async def test_refusing_writes_nothing(self):
        self.fresh(agree=False)
        error = await self.refused("submit_playtime", slug="hades--1", beaten_hours=1)
        self.assertEqual((error.code, self.writes()), ("not_approved", []))

    async def test_figures_that_change_while_you_are_asked_are_not_sent_over(self):
        def change():
            self.net._routes[("GET", "/games/slug/hades--1")] = [
                ([{**GAME, "user_playtime": {**STORED, "completed": 1200}}], 200, None)
            ]

        self.fresh(during=change)
        error = await self.refused("submit_playtime", slug="hades--1", beaten_hours=1)
        self.assertEqual((error.code, self.writes()), ("playtime_changed", []))

    async def test_only_a_beaten_or_completed_copy_counts(self):
        self.fresh(copies=({"id": 11, "completion": "unfinished"},))
        error = await self.refused("submit_playtime", slug="hades--1", beaten_hours=1)
        self.assertEqual((error.code, self.writes(), self.approver.requests), ("needs_beaten_or_completed", [], []))

    async def test_bad_arguments_send_nothing(self):
        cases = (
            ({}, "nothing_to_submit"),
            ({"beaten_hours": 0, "completed_minutes": 0}, "nothing_to_submit"),
            ({"beaten_hours": -1}, "invalid_input"),
            ({"completed_hours": "long"}, "invalid_input"),
        )
        for arguments, code in cases:
            with self.subTest(arguments=arguments):
                error = await self.refused("submit_playtime", slug="hades--1", **arguments)
                self.assertEqual((error.code, error.failure, self.net.calls), (code, "input", []))

    async def test_a_500_on_each_lookup_writes_nothing(self):
        for path, when in (("/games/slug/hades--1", 0), ("/user_collections", 0),
                           ("/games/slug/hades--1", 1), ("/user_collections", 1)):
            with self.subTest(path=path, read=when):
                self.fresh()
                if not when:
                    del self.net._routes[("GET", path)]
                self.net.on("GET", path, {"e": 1}, status=500)
                self.assertEqual((await self.refused("submit_playtime", slug="hades--1", beaten_hours=1)).code,
                                 "api_error")
                self.assertEqual(self.writes(), [])


class HelperTests(unittest.TestCase):
    def test_versions_report_against_their_parent(self):
        self.assertEqual(playtimes._target_game_id({"id": 9, "category": 0, "version_parent": {"id": 4}}), 4)
        self.assertEqual(playtimes._target_game_id({"id": 9, "category": 1, "version_parent": 4}), 9)


if __name__ == "__main__":
    unittest.main()
