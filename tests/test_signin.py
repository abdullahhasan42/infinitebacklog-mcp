"""The sign-in window, with a made-up process, clock and sleep. No window is ever opened."""
from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fakes import MemoryKeyring, use_temp_config
from infinitebacklog_mcp import signin
from infinitebacklog_mcp.auth import Tokens
from infinitebacklog_mcp.registry import OpError
from infinitebacklog_mcp.signin import SignInWindow
from infinitebacklog_mcp.store import Session, SessionStore


class Process:
    def __init__(self):
        self.code = None

    def poll(self):
        return self.code


class SignInTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_temp_config(self)
        patcher = patch.dict(os.environ, {"IB_LOGIN_ON_DEMAND": ""})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = SessionStore(MemoryKeyring())
        self.now = 0.0
        self.started: list[tuple[list[str], dict]] = []
        self.process = Process()
        self.on_sleep = lambda: None
        self.window = self.make()

    def make(self, platform="win32"):
        def popen(command, **options):
            self.started.append((command, options))
            self.process = Process()
            return self.process

        async def sleep(seconds):
            self.now += seconds
            self.on_sleep()

        return SignInWindow(self.store, popen=popen, clock=lambda: self.now, sleep=sleep, platform=platform)

    def sign_in(self):
        self.store.save(Session(Tokens("a", "r", time.time() + 100), 7, "tester"))

    async def test_switched_off_or_not_windows(self):
        with patch.dict(os.environ, {"IB_LOGIN_ON_DEMAND": "OFF"}):
            await self.window()
        await self.make("linux")()
        self.assertEqual(self.started, [])

    async def test_it_returns_when_a_session_appears(self):
        self.on_sleep = lambda: self.now >= 3 and self.sign_in()
        await self.window()
        self.assertEqual(self.now, 3)
        command, options = self.started[0]
        self.assertEqual(command, [sys.executable, "-m", "infinitebacklog_mcp.cli", "login", "--window"])
        self.assertEqual(set(options), {"creationflags", "close_fds", "env"})
        self.assertTrue(options["close_fds"])
        # The package folder comes first, so the window starts even when nothing is installed.
        source = str(Path(signin.__file__).resolve().parents[1])
        self.assertTrue(options["env"]["PYTHONPATH"].startswith(source))

    async def test_a_closed_window_pauses_for_two_minutes(self):
        self.on_sleep = lambda: setattr(self.process, "code", 0)
        await self.window()
        self.assertEqual((self.now, len(self.started)), (1, 1))
        self.now += 119
        await self.window()
        self.assertEqual(len(self.started), 1)
        self.now += 1
        await self.window()
        self.assertEqual(len(self.started), 2)

    async def test_time_up_keeps_the_one_window(self):
        for _ in range(2):
            with self.assertRaises(OpError) as caught:
                await self.window()
            error = caught.exception
            self.assertEqual((error.code, error.failure), ("login_pending", "sign_in"))
            self.assertIn("sign-in window is open", error.message)
        self.assertEqual((self.now, len(self.started)), (90, 1))

    async def test_a_window_that_cannot_start_is_not_an_error(self):
        def popen(command, **options):
            raise OSError("no")

        await SignInWindow(self.store, popen=popen, platform="win32")()


if __name__ == "__main__":
    unittest.main()
