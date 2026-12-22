"""Opens a console window where the user signs in, so the password never passes through the MCP client."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .registry import OpError
from .store import SessionStore

WAIT_S = 45.0
POLL_S = 1.0
PAUSE_AFTER_CLOSE_S = 120.0


class SignInWindow:
    """Given to IBClient(sign_in_prompt=...). It returns once there is something new to check."""

    def __init__(
        self,
        store: SessionStore | None = None,
        *,
        popen: Callable[..., Any] = subprocess.Popen,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        platform: str = sys.platform,
    ) -> None:
        self._store = store if store is not None else SessionStore()
        self._popen = popen
        self._clock = clock
        self._sleep = sleep
        self._platform = platform
        self._process: Any = None
        self._closed_at: float | None = None

    async def __call__(self) -> None:
        if os.environ.get("IB_LOGIN_ON_DEMAND", "").strip().lower() == "off" or self._platform != "win32":
            return
        if self._closed_at is not None and self._clock() - self._closed_at < PAUSE_AFTER_CLOSE_S:
            return
        process = self._process
        if process is None or process.poll() is not None:
            try:
                process = self._open()
            except OSError:
                return
            self._process = process
        deadline = self._clock() + WAIT_S
        while not await self._signed_in():
            if process.poll() is not None:
                # One more look: the window may have saved the session just before it closed.
                if not await self._signed_in():
                    self._closed_at = self._clock()
                return
            if self._clock() >= deadline:
                raise OpError(
                    "login_pending",
                    "A sign-in window is open and nobody has signed in yet.",
                    hint="Sign in there, then try again.",
                    failure="sign_in",
                )
            await self._sleep(POLL_S)

    def _open(self) -> Any:
        # The server may run from a source folder that the new Python would not know about.
        source = [str(Path(__file__).resolve().parents[1]), os.environ.get("PYTHONPATH", "")]
        # No standard handles are passed, so the window can never touch the server's stdin or stdout.
        return self._popen(
            [sys.executable, "-m", "infinitebacklog_mcp.cli", "login", "--window"],
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10),
            close_fds=True,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in source if p)},
        )

    async def _signed_in(self) -> bool:
        return await asyncio.to_thread(self._store.load) is not None
