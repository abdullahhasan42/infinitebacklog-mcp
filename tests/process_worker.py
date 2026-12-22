"""One of the two processes in the two-process tests. Not a test itself.

    python process_worker.py count <folder> <name>   add 1 to <folder>/counter 50 times under FileLock
    python process_worker.py renew <folder> <name>   make one API call with a session that is about to expire

Each worker waits for <folder>/go, so that both work at the same time.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

from keyring.errors import PasswordDeleteError

from infinitebacklog_mcp.store import FileLock, SessionStore
from infinitebacklog_mcp.transport import Response

WAIT_S = 20.0


def wait_for(*paths: Path) -> None:
    deadline = time.monotonic() + WAIT_S
    while not all(p.exists() for p in paths):
        if time.monotonic() > deadline:
            raise SystemExit(f"gave up waiting for {[p.name for p in paths]}")
        time.sleep(0.005)


def start_together(folder: Path, name: str) -> None:
    (folder / f"ready-{name}").write_text("", encoding="utf-8")
    wait_for(folder / "go")


class FileKeyring:
    """A keyring in one JSON file, which both processes share."""

    def __init__(self, folder: Path) -> None:
        self.path = folder / "keyring.json"
        self.lock = folder / "keyring.lock"

    def _change(self, edit):
        with FileLock(self.lock, WAIT_S):
            entries = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
            result = edit(entries)
            self.path.write_text(json.dumps(entries), encoding="utf-8")
        return result

    def get_password(self, service, username):
        return self._change(lambda entries: entries.get(f"{service}|{username}"))

    def set_password(self, service, username, password):
        self._change(lambda entries: entries.update({f"{service}|{username}": password}))

    def delete_password(self, service, username):
        if self._change(lambda entries: entries.pop(f"{service}|{username}", None)) is None:
            raise PasswordDeleteError(service)


class BothSawTheOldSession(SessionStore):
    """Holds the first read until the other process has read too, so both find the token nearly expired."""

    def __init__(self, folder: Path, name: str) -> None:
        super().__init__(FileKeyring(folder))
        self.folder, self.name, self.first = folder, name, True

    def load(self):
        session = super().load()
        if self.first:
            self.first = False
            (self.folder / f"loaded-{self.name}").write_text("", encoding="utf-8")
            wait_for(self.folder / "loaded-a", self.folder / "loaded-b")
        return session


class LoggingTransport:
    """Notes every renewal in a shared file, and takes a while so that the other process must wait."""

    def __init__(self, folder: Path, name: str) -> None:
        self.folder, self.name, self.bearer = folder, name, ""

    def send(self, method, url, *, headers, body=None):
        if url.endswith("/protocol/openid-connect/token"):
            with (self.folder / "renewals").open("a", encoding="utf-8") as log:
                log.write(f"{self.name}\n")
            time.sleep(0.4)
            reply = {"access_token": f"renewed-by-{self.name}", "refresh_token": "next", "expires_in": 1800}
        else:
            self.bearer = headers.get("Authorization", "")
            reply = {"id": 7}
        return Response(200, {}, json.dumps(reply).encode())


def count(folder: Path, name: str) -> None:
    start_together(folder, name)
    counter = folder / "counter"
    for _ in range(50):
        with FileLock(folder / "counter.lock", WAIT_S):
            value = int(counter.read_text(encoding="utf-8"))
            time.sleep(0.001)
            counter.write_text(str(value + 1), encoding="utf-8")


def renew(folder: Path, name: str) -> None:
    from infinitebacklog_mcp.client import IBClient

    transport = LoggingTransport(folder, name)
    client = IBClient(transport, BothSawTheOldSession(folder, name))
    start_together(folder, name)
    asyncio.run(client.api("GET", "/users/me/complete"))
    session = client.store.load()
    print(json.dumps({"bearer": transport.bearer, "stored": session.tokens.access_token if session else None}))


if __name__ == "__main__":
    mode, folder, name = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
    os.environ["IB_CONFIG_DIR"] = str(folder)
    {"count": count, "renew": renew}[mode](folder, name)
