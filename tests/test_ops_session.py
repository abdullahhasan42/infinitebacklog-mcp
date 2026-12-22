"""auth_status: signed out, signed in, ended, and offline."""
from __future__ import annotations

import unittest

from fakes import ME_PATH, TOKEN_PATH, FakeTransport, MemoryKeyring, signed_in_client, use_temp_config
from infinitebacklog_mcp import registry
from infinitebacklog_mcp.approval import Settings, save_settings
from infinitebacklog_mcp.client import IBClient
from infinitebacklog_mcp.ops import session  # noqa: F401  (registers auth_status)
from infinitebacklog_mcp.store import SessionStore
from infinitebacklog_mcp.transport import NetworkError

ASK = {"delete": "ask", "publish": "ask", "playtime": "ask"}


class AuthStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_temp_config(self)
        self.net = FakeTransport()
        self.operation = registry.get("auth_status")
        self.prompts = 0

    async def prompt(self):
        self.prompts += 1

    async def run_status(self, client=None):
        client = client or signed_in_client(self.net, sign_in_prompt=self.prompt)
        return await self.operation.run(client, {})

    def test_how_it_is_registered(self):
        o = self.operation
        self.assertEqual((o.group, o.read_only, o.auth, o.params), ("session", True, "optional", ()))

    async def test_signed_out_asks_nothing_of_the_site(self):
        save_settings(Settings(delete="auto", backups=False))
        client = IBClient(self.net, SessionStore(MemoryKeyring()), sign_in_prompt=self.prompt)
        out = await self.run_status(client)
        self.assertEqual(out, {"signed_in": False, "username": None,
                               "approvals": {**ASK, "delete": "auto"}, "backups": False})
        self.assertEqual((self.net.calls, self.prompts), ([], 0))

    async def test_signed_in(self):
        self.net.on("GET", ME_PATH, {"id": 7, "username": "tester"})
        out = await self.run_status()
        self.assertEqual(out, {"signed_in": True, "username": "tester", "approvals": ASK, "backups": True})
        self.assertEqual(len(self.net.calls), 1)

    async def test_an_ended_sign_in_opens_no_window(self):
        self.net.on("GET", ME_PATH, {}, status=401)
        self.net.on("POST", TOKEN_PATH, {}, status=400)
        out = await self.run_status()
        self.assertEqual((out["signed_in"], self.prompts), (False, 0))

    async def test_offline_says_it_was_not_checked(self):
        self.net.on("GET", ME_PATH, NetworkError("down"))
        out = await self.run_status()
        self.assertEqual((out["signed_in"], out["checked"], out["username"]), (True, False, "tester"))


if __name__ == "__main__":
    unittest.main()
