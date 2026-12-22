"""Operations of ops/stats.py: the calls they send, their replies and their failures."""
from __future__ import annotations

import unittest

from fakes import FakeTransport, MemoryKeyring, signed_in_client, use_temp_config

from infinitebacklog_mcp import registry
from infinitebacklog_mcp.client import IBClient
from infinitebacklog_mcp.ops import stats  # noqa: F401  (registers the operations)
from infinitebacklog_mcp.registry import OpError
from infinitebacklog_mcp.store import SessionStore


class StatsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_temp_config(self)
        self.wire()

    def wire(self, fail=None, user=7):
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        table = {
            "/users": [{"id": 1, "username": "other_one"}, {"id": 40, "username": "Friend"}],
            f"/users/{user}/statistics": {"games": 3, "note": None},
            f"/users/{user}/statistics/profile": {},
            f"/users/{user}/statistics/rating": [0, 1],
            f"/users/{user}/user_collection_statistic": {"added": 2},
        }
        for path, reply in table.items():
            if path == fail:
                self.net.on("GET", path, {"down": True}, status=500)
            else:
                self.net.on("GET", path, reply)

    def calls(self):
        return [(c.method, c.path, c.params) for c in self.net.calls]

    async def run_op(self, **arguments):
        return await registry.get("get_user_stats").run(self.client, arguments)

    async def fails(self, code, **arguments):
        with self.assertRaises(OpError) as caught:
            await self.run_op(**arguments)
        self.assertEqual(caught.exception.code, code)

    async def test_your_own_statistics(self):
        out = await self.run_op()
        self.assertEqual(self.calls(), [
            ("GET", "/users/7/statistics", {}),
            ("GET", "/users/7/statistics/profile", {}),
            ("GET", "/users/7/statistics/rating", {}),
        ])
        self.assertEqual(out, {"user": "tester", "user_id": 7, "overview": {"games": 3}, "profile": {},
                               "ratings": [0, 1]})

    async def test_another_user_with_a_year_and_a_month(self):
        self.wire(user=40)
        out = await self.run_op(username="friend", year="2026", month=3)
        self.assertEqual(self.calls()[0], ("GET", "/users", {"search": ["friend"], "limit": ["20"], "offset": ["0"]}))
        self.assertEqual(self.calls()[-1],
                         ("GET", "/users/40/user_collection_statistic", {"year": ["2026"], "month": ["3"]}))
        self.assertEqual((out["user"], out["user_id"], out["period"]), ("friend", 40, {"added": 2}))

    async def test_a_year_alone(self):
        await self.run_op(year=2025)
        self.assertEqual(self.calls()[-1][2], {"year": ["2025"]})

    async def test_bad_arguments_send_nothing(self):
        await self.fails("year_required", month=3)
        await self.fails("invalid_username", username="a b")
        await self.fails("invalid_input", year=2026, month=13)
        self.assertEqual(self.calls(), [])

    async def test_no_match_is_user_not_found(self):
        await self.fails("user_not_found", username="nobody")
        self.assertEqual(len(self.calls()), 1)

    async def test_a_failed_user_search_raises(self):
        self.wire(fail="/users")
        await self.fails("api_error", username="friend")
        self.assertEqual(len(self.calls()), 1)

    async def test_each_failed_section_shows_its_error_in_place(self):
        for key, path in (
            ("overview", "/users/7/statistics"),
            ("profile", "/users/7/statistics/profile"),
            ("ratings", "/users/7/statistics/rating"),
            ("period", "/users/7/user_collection_statistic"),
        ):
            with self.subTest(key=key):
                self.wire(fail=path)
                self.assertEqual((await self.run_op(year=2026))[key]["error"], "api_error")

    async def test_signed_out(self):
        self.client = IBClient(self.net, SessionStore(MemoryKeyring()))
        await self.fails("not_logged_in")
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
