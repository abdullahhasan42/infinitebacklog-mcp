"""Whether you are signed in, and which changes ask first."""
from __future__ import annotations

import asyncio

from ..approval import load_settings
from ..client import IBClient
from ..registry import OpError, op


@op(name="auth_status", group="session", title="Sign-in status", read_only=True, auth="optional")
async def auth_status(client: IBClient) -> dict:
    """Say whether you are signed in to Infinite Backlog, and which changes ask for approval first."""
    settings = load_settings()
    out = {
        "signed_in": False,
        "username": None,
        "approvals": {"delete": settings.delete, "publish": settings.publish, "playtime": settings.playtime},
        "backups": settings.backups,
    }
    session = await asyncio.to_thread(client.store.load)
    if session is None:
        return out
    try:
        # "optional" so that a session that has ended never opens the sign-in window from here.
        data = (await client.api("GET", "/users/me/complete", auth="optional", action="read_user")).data
    except OpError as error:
        if error.failure == "network":
            return {**out, "signed_in": True, "username": session.username or None, "checked": False}
        if error.failure == "sign_in":
            return out
        raise
    if isinstance(data, dict) and data.get("id"):
        out.update(signed_in=True, username=data.get("username") or session.username or None)
    return out
