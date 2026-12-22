"""Playthrough, session and journal operations."""
from __future__ import annotations

import unittest

from fakes import FakeTransport, signed_in_client, use_temp_config

from infinitebacklog_mcp import registry
from infinitebacklog_mcp.ops import playthroughs  # noqa: F401  (registers the operations)
from infinitebacklog_mcp.registry import OpError

GAME = {"id": 3, "name": "Hades", "slug": "hades--1"}
COPY = {"id": 11, "game_id": 3, "platform_id": 6}
SESSION = {
    "id": 70,
    "date": "2026-02-01",
    "duration": 90,
    "status": "completed",
    "content": "Old note",
    "platform_id": 6,
    "dlc": {"id": 4},
    "season": "2",
    "stream": "s",
    "update": "1.1",
    "friends": [5],
    "user_collection_playthrough_id": 21,
    "site_extra": 1,
}
FIRST = {"id": 20, "name": "Playthrough", "type": "firstPlaythrough", "sessions": []}
SECOND = {
    "id": 21,
    "name": "Hard run",
    "type": "replay",
    "notes": "keep",
    "playtime_type": "session",
    "duration": 0,
    "sessions": [SESSION],
    "site_extra": 1,
}
DEFAULT = {"name": "Playthrough", "type": "firstPlaythrough", "sessions": []}
PTS = "/user_collections/11/playthroughs"
INIT = "/user_collections/11/playthroughs/init"

SLUG = ("GET", "/games/slug/hades--1", {}, None)
COPIES = ("GET", "/user_collections", {"user_id": ["7"], "game_id": ["3"]}, None)
LIST = ("GET", PTS, {}, None)
LOOKUPS = (("/games/slug/hades--1", [GAME]), ("/user_collections", [COPY]), (PTS, [FIRST]))


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_temp_config(self)
        self.fresh()

    def fresh(self, pts=(SECOND,), failing=None):
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        for path, reply in (LOOKUPS[0], LOOKUPS[1], (PTS, list(pts))):
            if path != failing:
                self.net.on("GET", path, reply)
        if failing:
            self.net.on("GET", failing, {"error": "down"}, status=500)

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
    async def test_playthroughs_of_one_copy_with_sessions(self):
        out = await self.run_op("list_playthroughs", slug="hades--1")
        self.assertEqual(self.sent(), [SLUG, COPIES, LIST])
        self.assertEqual(out["collection_id"], 11)
        self.assertEqual(out["playthroughs"][0]["name"], "Hard run")
        self.assertEqual(out["playthroughs"][0]["sessions"][0]["id"], 70)

    async def test_a_500_on_each_lookup_raises(self):
        for path, _ in LOOKUPS:
            with self.subTest(path=path):
                self.fresh(failing=path)
                self.assertEqual((await self.refused("list_playthroughs", slug="hades--1")).code, "api_error")


class SaveTests(Case):
    async def test_edit_sends_the_stored_playthrough_without_sessions(self):
        self.net.on("PUT", "/user_collection_playthroughs/21", lambda call: call.body)
        out = await self.run_op("save_playthrough", slug="hades--1", difficulty=" Hard ", hours=2, minutes=30)
        body = {k: v for k, v in SECOND.items() if k != "sessions"}
        body.update(difficulty="Hard", duration=150, playtime_type="playthrough")
        self.assertEqual(
            self.sent(),
            [SLUG, COPIES, LIST,
             ("PUT", "/user_collection_playthroughs/21", {"user_collection_id": ["11"]}, body)],
        )
        self.assertEqual(out["status"], "updated")
        self.assertEqual(out["changed"], ["difficulty", "duration", "playtime_type"])
        self.assertEqual(out["playthrough"]["notes"], "keep")

    async def test_extra_time_and_an_empty_note(self):
        self.net.on("PUT", "/user_collection_playthroughs/21", lambda call: call.body)
        out = await self.run_op("save_playthrough", slug="hades--1", playthrough="hard run", notes="", extra_hours=1)
        body = self.writes()[0].body
        self.assertEqual((body["notes"], body["playtime_offset"]), ("", 60))
        self.assertEqual(out["playthrough"]["extra_minutes"], 60)

    async def test_create_adds_a_new_one_without_reading_the_others(self):
        self.net.on("POST", PTS, lambda call: {**call.body, "id": 22})
        out = await self.run_op("save_playthrough", slug="hades--1", create=True, name="Speed", type="speedrun")
        body = {
            "bundle": None, "collection_games": [11], "difficulty": None, "duration": 0, "name": "Speed",
            "notes": "", "playtime_type": "session", "sessions": [], "type": "speedrun",
        }
        self.assertEqual(self.sent(), [SLUG, COPIES, ("POST", PTS, {}, body)])
        self.assertEqual((out["status"], out["playthrough"]["id"]), ("created", 22))

    async def test_a_default_playthrough_is_saved_before_the_edit(self):
        self.fresh(pts=(DEFAULT,))
        self.net.on("GET", PTS, [FIRST])
        self.net.on("POST", INIT, {})
        self.net.on("PUT", "/user_collection_playthroughs/20", lambda call: call.body)
        await self.run_op("save_playthrough", slug="hades--1", name="Main")
        self.assertEqual(
            [(c.method, c.path) for c in self.net.calls][2:],
            [("GET", PTS), ("POST", INIT), ("GET", PTS), ("PUT", "/user_collection_playthroughs/20")],
        )

    async def test_nothing_to_change_does_not_even_save_the_default(self):
        error = await self.refused("save_playthrough", slug="hades--1", playthrough="20")
        self.assertEqual((error.code, self.net.calls), ("nothing_to_change", []))

    async def test_bad_arguments_send_nothing(self):
        cases = (
            ({"type": "casual"}, "unknown_type"),
            ({"playtime_type": "manual"}, "invalid_input"),
            ({"hours": -1}, "invalid_input"),
            ({"extra_minutes": float("inf")}, "invalid_input"),
        )
        for arguments, code in cases:
            with self.subTest(arguments=arguments):
                error = await self.refused("save_playthrough", slug="hades--1", **arguments)
                self.assertEqual((error.code, error.failure, self.net.calls), (code, "input", []))

    async def test_an_unclear_playthrough_writes_nothing(self):
        self.fresh(pts=(FIRST, SECOND))
        error = await self.refused("save_playthrough", slug="hades--1", name="x")
        self.assertEqual((error.code, self.writes()), ("playthrough_required", []))
        self.assertEqual([p["id"] for p in error.details["playthroughs"]], [20, 21])

    async def test_fix1_a_failed_playthrough_lookup_never_creates_a_second_playthrough(self):
        for path, _ in LOOKUPS:
            with self.subTest(path=path):
                self.fresh(failing=path)
                self.assertEqual((await self.refused("save_playthrough", slug="hades--1", name="x")).code, "api_error")
                self.assertEqual(self.writes(), [])

    async def test_fix1_an_odd_reply_is_not_read_as_no_playthroughs(self):
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        for path, reply in (LOOKUPS[0], LOOKUPS[1], (PTS, {"data": []})):
            self.net.on("GET", path, reply)
        error = await self.refused("save_playthrough", slug="hades--1", name="x")
        self.assertEqual((error.code, self.writes()), ("unexpected_reply", []))


class LogTests(Case):
    ADD = "/user_collection_playthroughs/21/sessions"
    EDIT = "/user_collection_playthroughs/21/sessions/70"

    async def test_new_session(self):
        self.net.on("POST", self.ADD, lambda call: {**call.body, "id": 71})
        out = await self.run_op("log_session", slug="hades--1", date="2026-03-04", hours=1.5, notes="Fun")
        body = {
            "content": "Fun", "date": "2026-03-04", "dlc": None, "duration": 90, "friends": [], "platform_id": 6,
            "season": None, "status": "playing", "stream": None, "update": None, "post_feed": False,
            "post_spoilers": False, "post_mature_content": False, "user_collection_playthrough_id": 21,
        }
        self.assertEqual(self.sent(), [SLUG, COPIES, LIST, ("POST", self.ADD, {}, body)])
        self.assertEqual((out["status"], out["playthrough"], out["session"]["id"]), ("created", "Hard run", 71))

    async def test_new_session_saves_the_default_playthrough_and_takes_old_status_names(self):
        self.fresh(pts=(DEFAULT,))
        self.net.on("GET", PTS, [FIRST])
        self.net.on("POST", INIT, {})
        self.net.on("POST", "/user_collection_playthroughs/20/sessions", lambda call: call.body)
        out = await self.run_op("log_session", slug="hades--1", date="2026-03-04", status="Beaten")
        self.assertEqual(out["session"]["status"], "campaignCompleted")
        self.assertEqual([c.path for c in self.writes()], [INIT, "/user_collection_playthroughs/20/sessions"])

    async def test_fix3_editing_a_session_keeps_status_dlc_season_stream_update_and_friends(self):
        self.net.on("PUT", self.EDIT, lambda call: call.body)
        out = await self.run_op("log_session", slug="hades--1", session_id=70, notes="New note")
        self.assertEqual(
            self.sent(),
            [SLUG, COPIES, LIST,
             ("PUT", self.EDIT, {"user_collection_id": ["11"]}, {**SESSION, "content": "New note"})],
        )
        self.assertEqual((out["status"], out["session"]["status"]), ("updated", "completed"))

    async def test_fix3_an_edit_finds_the_session_in_any_playthrough_and_changes_only_what_is_given(self):
        self.fresh(pts=(FIRST, SECOND))
        self.net.on("PUT", self.EDIT, lambda call: call.body)
        await self.run_op("log_session", slug="hades--1", session_id=70, date="2026-02-02", minutes=20)
        self.assertEqual(self.writes()[0].body, {**SESSION, "date": "2026-02-02", "duration": 20})

    async def test_an_edit_never_saves_a_default_playthrough(self):
        self.fresh(pts=(DEFAULT,))
        error = await self.refused("log_session", slug="hades--1", session_id=70, notes="x")
        self.assertEqual((error.code, error.failure, self.writes()), ("session_not_found", "not_found", []))

    async def test_a_session_outside_the_named_playthrough_is_not_found(self):
        self.fresh(pts=(FIRST, SECOND))
        error = await self.refused("log_session", slug="hades--1", session_id=70, playthrough="20", notes="x")
        self.assertEqual((error.code, self.writes()), ("session_not_found", []))

    async def test_bad_arguments_send_nothing(self):
        cases = (
            ({}, "invalid_date"),
            ({"date": "4 March"}, "invalid_date"),
            ({"date": "2026-03-04", "status": "resting"}, "unknown_status"),
            ({"date": "2026-03-04", "hours": 25}, "too_long"),
            ({"date": "2026-03-04", "minutes": -5}, "invalid_input"),
            ({"session_id": 70}, "nothing_to_change"),
        )
        for arguments, code in cases:
            with self.subTest(arguments=arguments):
                error = await self.refused("log_session", slug="hades--1", **arguments)
                self.assertEqual((error.code, self.net.calls), (code, []))

    async def test_fix1_a_500_on_each_lookup_writes_nothing(self):
        for arguments in ({"date": "2026-03-04"}, {"session_id": 70, "notes": "x"}):
            for path, _ in LOOKUPS:
                with self.subTest(path=path, arguments=arguments):
                    self.fresh(failing=path)
                    await self.refused("log_session", slug="hades--1", **arguments)
                    self.assertEqual(self.writes(), [])


class JournalTests(Case):
    PATH = "/user_collection_playthrough_sessions"

    def journal(self, reply, **options):
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        self.net.on("GET", self.PATH, reply, **options)

    async def test_concise_rows_newest_first(self):
        row = {**SESSION, "game": {"name": "Hades", "slug": "hades--1", "cover": "x"}}
        self.journal([row], total=30)
        out = await self.run_op("get_play_journal", limit=1, offset=2)
        params = {"user_id": ["7"], "limit": ["1"], "offset": ["2"], "sort_field": ["date"], "sort_order": ["desc"]}
        self.assertEqual(self.sent(), [("GET", self.PATH, params, None)])
        self.assertEqual(
            out,
            {
                "count": 1, "total": 30, "next_offset": 3,
                "sessions": [{
                    "id": 70, "date": "2026-02-01", "duration": 90, "status": "completed", "content": "Old note",
                    "game": {"name": "Hades", "slug": "hades--1"},
                }],
            },
        )

    async def test_fix7_a_large_journal_is_not_cut(self):
        self.journal([{"id": i, "content": "x" * 1000} for i in range(100)])
        out = await self.run_op("get_play_journal", limit=100)
        self.assertEqual((out["count"], len(out["sessions"][99]["content"])), (100, 1000))

    async def test_limits_and_failures(self):
        self.journal({"error": "down"}, status=500)
        for arguments in ({"limit": 0}, {"limit": 101}, {"offset": -1}):
            self.assertEqual((await self.refused("get_play_journal", **arguments)).code, "invalid_input")
        self.assertEqual(self.net.calls, [])
        self.assertEqual((await self.refused("get_play_journal")).code, "api_error")


if __name__ == "__main__":
    unittest.main()
