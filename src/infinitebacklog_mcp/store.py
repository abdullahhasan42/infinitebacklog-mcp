"""The saved session in the system keyring, and the file lock that keeps processes apart."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import keyring
import keyring.errors

from .auth import Tokens
from .registry import OpError

SERVICE = "infinitebacklog-mcp"
USERNAME = "session"
# One Windows keyring entry holds 1,280 characters and the two tokens alone are longer.
PIECE_CHARS = 1200
_POLL_S = 0.05


@dataclass(frozen=True)
class Session:
    tokens: Tokens
    user_id: int = 0
    username: str = ""
    review_language: str = "en"
    currency: Any = None


def config_dir() -> Path:
    raw = os.environ.get("IB_CONFIG_DIR", "").strip()
    path = Path(raw).expanduser() if raw else Path.home() / ".config" / "infinitebacklog"
    path.mkdir(parents=True, exist_ok=True)
    return path


class SessionStore:
    """A session split over several keyring entries, with a head entry that names the current set."""

    def __init__(self, backend: Any = None) -> None:
        self._backend = keyring if backend is None else backend

    def load(self) -> Session | None:
        with _keyring_errors():
            # A second look covers another process saving between our read of the head and of its pieces.
            for _ in range(2):
                head = self._head()
                if head is None:
                    return None
                pieces = [self._get(_piece(head["generation"], n)) for n in range(head["pieces"])]
                if None not in pieces:
                    text = "".join(pieces)
                    if _digest(text) == head["sha256"]:
                        return _decode(text)
        return None

    def save(self, session: Session) -> None:
        text = json.dumps(
            {
                "access_token": session.tokens.access_token,
                "refresh_token": session.tokens.refresh_token,
                "expires_at": session.tokens.expires_at,
                "user_id": session.user_id,
                "username": session.username,
                "review_language": session.review_language,
                "currency": session.currency,
            }
        )
        pieces = [text[start : start + PIECE_CHARS] for start in range(0, len(text), PIECE_CHARS)]
        generation = secrets.token_hex(4)
        head = {"v": 1, "generation": generation, "pieces": len(pieces), "sha256": _digest(text)}
        with _keyring_errors():
            try:
                for n, piece in enumerate(pieces):
                    self._backend.set_password(_piece(generation, n), USERNAME, piece)
                old = self._head()
                self._backend.set_password(SERVICE, USERNAME, json.dumps(head))
            except Exception:
                self._discard(generation, len(pieces))
                raise
        if old is not None:
            self._discard(old["generation"], old["pieces"])

    def clear(self) -> None:
        with _keyring_errors():
            head = self._head()
            self._delete(SERVICE)
            if head is not None:
                for n in range(head["pieces"]):
                    self._delete(_piece(head["generation"], n))

    def _get(self, service: str) -> str | None:
        return self._backend.get_password(service, USERNAME)

    def _head(self) -> dict[str, Any] | None:
        raw = self._get(SERVICE)
        if raw is None:
            return None
        try:
            head = json.loads(raw)
        except ValueError:
            return None
        valid = (
            isinstance(head, dict)
            and head.get("v") == 1
            and isinstance(head.get("generation"), str)
            and isinstance(head.get("pieces"), int)
            and isinstance(head.get("sha256"), str)
        )
        return head if valid else None

    def _delete(self, service: str) -> None:
        try:
            self._backend.delete_password(service, USERNAME)
        except keyring.errors.PasswordDeleteError:
            # The same error means "was not there" and "could not remove it".
            if self._get(service) is not None:
                raise

    def _discard(self, generation: str, count: int) -> None:
        """Remove pieces nothing points to. A failure here must not undo or hide the save."""
        for n in range(count):
            try:
                self._delete(_piece(generation, n))
            except Exception as error:
                if not _is_keyring_failure(error):
                    raise


def _piece(generation: str, n: int) -> str:
    return f"{SERVICE}/{generation}/{n}"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _decode(text: str) -> Session | None:
    try:
        data = json.loads(text)
        tokens = Tokens(str(data["access_token"]), str(data["refresh_token"]), float(data["expires_at"]))
        return Session(
            tokens,
            int(data.get("user_id") or 0),
            str(data.get("username") or ""),
            str(data.get("review_language") or "en"),
            data.get("currency"),
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def _is_keyring_failure(error: Exception) -> bool:
    if isinstance(error, keyring.errors.KeyringError):
        return True
    # Matched by name so that pywin32 (or pywin32-ctypes) is never imported here.
    kind = type(error)
    return kind.__name__ == "error" and kind.__module__.rsplit(".", 1)[-1] == "pywintypes"


@contextlib.contextmanager
def _keyring_errors() -> Iterator[None]:
    try:
        yield
    except Exception as error:
        if not _is_keyring_failure(error):
            raise
        raise OpError(
            "keyring_unavailable",
            "The system keyring could not be used, so the sign-in could not be read or changed.",
            hint="Unlock the keyring, or set one up on this computer, then try again.",
            failure="sign_in",
        ) from None


if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class FileLock:
    """One holder at a time across processes and threads. Not re-entrant. The file stays behind."""

    def __init__(self, path: Path, timeout: float) -> None:
        self.path = Path(path)
        self.timeout = timeout
        self._fd: int | None = None

    def __enter__(self) -> FileLock:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                _try_lock(fd)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise OpError(
                        "busy",
                        "Another Infinite Backlog command or server is still working.",
                        hint="Wait for it to finish, then try again.",
                        failure="api",
                    ) from None
                time.sleep(_POLL_S)
        self._fd = fd
        return self

    def __exit__(self, *exc_info: object) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            _unlock(fd)
        finally:
            os.close(fd)
