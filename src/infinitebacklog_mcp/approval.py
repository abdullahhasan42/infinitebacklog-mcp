"""Which changes ask first, what the user is shown, and the one-time codes that carry a yes."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from .registry import ApprovalRequest, OpError
from .render import label, value_text
from .store import config_dir

Choice = Literal["ask", "auto"]

# No 0, O, 1, I or L: a code is sometimes read and typed by a person.
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
CODE_LENGTH = 6
CODE_LIFETIME_S = 600.0


@dataclass(frozen=True)
class Settings:
    delete: Choice = "ask"
    publish: Choice = "ask"
    playtime: Choice = "ask"
    backups: bool = True


def _settings_path() -> Path:
    return config_dir() / "settings.json"


def load_settings() -> Settings:
    """Anything missing, unreadable or unknown counts as "ask" and backups on."""
    try:
        data = json.loads(_settings_path().read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return Settings()
    if not isinstance(data, dict):
        return Settings()
    choices: dict[str, Any] = {k: "auto" if data.get(k) == "auto" else "ask" for k in ("delete", "publish", "playtime")}
    return Settings(backups=data.get("backups") is not False, **choices)


def save_settings(settings: Settings) -> None:
    try:
        path = _settings_path()
        draft = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        draft.write_text(json.dumps(asdict(settings), indent=2) + "\n", encoding="utf-8")
        os.replace(draft, path)
    except OSError:
        raise OpError(
            "settings_not_saved",
            "The settings could not be saved.",
            hint="Check that your Infinite Backlog config folder can be written to, then try again.",
        ) from None


def settings_saved() -> bool:
    return _settings_path().is_file()


def preview_text(request: ApprovalRequest) -> str:
    lines = [request.title]
    lines += [f"{label(str(key))}: {value_text(value)}" for key, value in request.preview.items()]
    return "\n".join(lines)


def fingerprint(operation: str, arguments: Mapping[str, Any], request: ApprovalRequest) -> str:
    """One hash for exactly this change, so a yes for it cannot be used for anything else."""
    whole = {
        "operation": operation,
        "arguments": dict(arguments),
        "risk": request.risk,
        "title": request.title,
        "preview": dict(request.preview),
    }
    text = json.dumps(whole, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


class Codes:
    """One-time codes, in memory only."""

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._issued: dict[str, tuple[str, float]] = {}

    def issue(self, fingerprint: str) -> str:
        now = self._now()
        self._issued = {code: entry for code, entry in self._issued.items() if entry[1] > now}
        code = ""
        while not code or code in self._issued:
            code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        self._issued[code] = (fingerprint, now + CODE_LIFETIME_S)
        return code

    def redeem(self, code: str, fingerprint: str) -> bool:
        """True once, for the change the code was issued for. A code that was presented is spent."""
        given = code.strip().upper().encode("utf-8", "replace")
        found = next((known for known in self._issued if secrets.compare_digest(known.encode(), given)), None)
        if found is None:
            return False
        wanted, expires = self._issued.pop(found)
        return secrets.compare_digest(wanted.encode(), fingerprint.encode()) and self._now() < expires
