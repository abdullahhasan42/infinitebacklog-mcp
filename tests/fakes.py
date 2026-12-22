"""Stand-ins for the keyring and the network, shared by every test that uses the client.

Typical use:

    class MyCase(unittest.IsolatedAsyncioTestCase):
        def setUp(self):
            use_temp_config(self)                       # locks go to a temporary folder
            self.net = FakeTransport()
            self.client = signed_in_client(self.net)    # user 7, "tester"

        async def test_it(self):
            self.net.on("GET", "/games/slug/hades--1", [{"id": 3}])
            ...
            self.assertEqual(self.net.calls[0].path, "/games/slug/hades--1")
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, parse_qsl, urlsplit

from keyring.errors import PasswordDeleteError, PasswordSetError

from infinitebacklog_mcp.auth import LOGIN_ACTION_PREFIX, Tokens
from infinitebacklog_mcp.client import IBClient
from infinitebacklog_mcp.store import Session, SessionStore
from infinitebacklog_mcp.transport import Response

# Paths for FakeTransport.on. API paths are relative to /api; sign-in paths are whole.
AUTH_PATH = "/auth/realms/ib/protocol/openid-connect/auth"
TOKEN_PATH = "/auth/realms/ib/protocol/openid-connect/token"
LOGOUT_PATH = "/auth/realms/ib/protocol/openid-connect/logout"
ACTION_URL = f"{LOGIN_ACTION_PREFIX}authenticate?session_code=abc&tab_id=1"
ACTION_PATH = "/auth/realms/ib/login-actions/authenticate"
ME_PATH = "/users/me/complete"

ACCESS = "fake-access-token-7"
REFRESH = "fake-refresh-token-7"

# Python removes it when the test run ends.
_root: tempfile.TemporaryDirectory | None = None


def temp_dir() -> Path:
    """A new empty folder, under one folder per test run."""
    global _root
    if _root is None:
        _root = tempfile.TemporaryDirectory(prefix="ibl-tests-", ignore_cleanup_errors=True)
    return Path(tempfile.mkdtemp(dir=_root.name))


def use_temp_config(case: unittest.TestCase) -> Path:
    """Point IB_CONFIG_DIR at a temporary folder for the length of one test."""
    folder = temp_dir()
    patcher = patch.dict(os.environ, {"IB_CONFIG_DIR": str(folder)})
    patcher.start()
    case.addCleanup(patcher.stop)
    return folder


class MemoryKeyring:
    """A keyring in a dict. It refuses long entries, as the Windows one does."""

    LIMIT = 1280

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.entries.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        if len(password) > self.LIMIT:
            raise PasswordSetError(f"an entry holds at most {self.LIMIT} characters")
        self.entries[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if self.entries.pop((service, username), None) is None:
            raise PasswordDeleteError(service)


@dataclass(frozen=True)
class Call:
    method: str
    path: str  # relative to /api for API calls, without the query
    params: dict[str, list[str]]
    body: Any  # decoded JSON; a form post becomes a dict of strings
    headers: dict[str, str] = field(repr=False)


class FakeTransport:
    """Answers from a table of routes and records every call. An unknown call fails the test."""

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self._routes: dict[tuple[str, str], list[tuple[Any, int, int | None]]] = {}

    def on(self, method: str, path: str, reply: Any = None, *, status: int = 200, total: int | None = None) -> None:
        """reply is data, a Response, an exception, or a function (call) -> data or Response.

        Registering a route again queues the replies in order, and the last one repeats.
        """
        self._routes.setdefault((method.upper(), path), []).append((reply, status, total))

    def seen(self, method: str, path: str) -> list[Call]:
        return [c for c in self.calls if (c.method, c.path) == (method.upper(), path)]

    def send(self, method: str, url: str, *, headers: Mapping[str, str], body: bytes | None = None) -> Response:
        parts = urlsplit(url)
        path = parts.path[4:] if parts.path.startswith("/api/") else parts.path
        call = Call(method, path, parse_qs(parts.query), _decode(headers, body), dict(headers))
        self.calls.append(call)
        queue = self._routes.get((method, path))
        if not queue:
            raise AssertionError(f"FakeTransport: no reply is registered for {method} {path}")
        reply, status, total = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, BaseException) or (isinstance(reply, type) and issubclass(reply, BaseException)):
            raise reply
        if callable(reply):
            reply = reply(call)
        if isinstance(reply, Response):
            return reply
        found = {"content-type": "application/json"}
        if total is not None:
            found["x-total-count"] = str(total)
        return Response(status, found, b"" if status == 204 else json.dumps(reply).encode())


def _decode(headers: Mapping[str, str], body: bytes | None) -> Any:
    if body is None:
        return None
    if headers.get("Content-Type") == "application/x-www-form-urlencoded":
        return dict(parse_qsl(body.decode(), keep_blank_values=True))
    return json.loads(body)


def signed_in_client(transport: Any, **options: Any) -> IBClient:
    """A client whose memory keyring already holds a valid session for user 7, "tester"."""
    now = options.get("now", time.time)
    store = options.pop("store", None) or SessionStore(MemoryKeyring())
    store.save(Session(Tokens(ACCESS, REFRESH, now() + 1800), 7, "tester"))
    return IBClient(transport, store, **options)
