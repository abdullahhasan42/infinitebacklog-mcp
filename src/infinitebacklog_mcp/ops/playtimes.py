"""Community playtime figures: your time to beat and time to complete a game."""
from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from ..client import IBClient, rows_of, unexpected_reply
from ..normalize import parse_minutes
from ..registry import OpError, op
from .common import Limit, Offset, Slug, compact, game_line, paged

BEATEN_STATUSES = ("campaignCompleted", "completed")
_FIELDS = ("campaign_completed", "completed")
_PUBLIC_NOTE = "These figures are public. They cannot be deleted, only changed."


def playtime_body(beaten_minutes: int | None, completed_minutes: int | None) -> dict[str, Any]:
    return {"campaign_completed": beaten_minutes, "completed": completed_minutes}


def _target_game_id(game: dict[str, Any]) -> int:
    """Versions and editions report playtime against their parent game."""
    parent = game.get("version_parent")
    if parent and game.get("category") in (0, 3):
        parent_id = parent.get("id") if isinstance(parent, dict) else parent
        if parent_id:
            return int(parent_id)
    return int(game["id"])


def _submitted(game: dict[str, Any]) -> dict[str, Any] | None:
    """Your stored figure for the game, or None before the first one."""
    existing = game.get("user_playtime")
    if not existing:
        return None
    if not isinstance(existing, dict):
        raise unexpected_reply("find_game")
    if not existing.get("id"):
        return None
    # A figure under another name would otherwise be overwritten with nothing.
    if not all(field in existing for field in _FIELDS):
        raise unexpected_reply("find_game")
    return existing


async def _read_submission(client: IBClient, slug: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    game = await client.game(slug, full=True)
    copies = await client.copies(int(game["id"]))
    if not any(str(c.get("completion")) in BEATEN_STATUSES for c in copies):
        raise OpError(
            "needs_beaten_or_completed",
            "Infinite Backlog takes playtimes only for a copy marked Beaten or Completed.",
            hint="Mark the copy with set_game_progress first.",
            failure="input",
        )
    return game, _submitted(game)


def _figures(stored: dict[str, Any] | None, beaten: int | None, completed: int | None) -> dict[str, Any]:
    """A figure you leave out keeps the stored one. On a first submission it is 0."""
    kept = stored or {"campaign_completed": 0, "completed": 0}
    return playtime_body(
        kept["campaign_completed"] if beaten is None else beaten,
        kept["completed"] if completed is None else completed,
    )


def _time(minutes: Any) -> str:
    if not isinstance(minutes, (int, float)):
        return "none"
    hours, rest = divmod(int(minutes), 60)
    return f"{hours} h {rest} min"


def _times(figures: dict[str, Any]) -> dict[str, str]:
    return {
        "time_to_beat": _time(figures["campaign_completed"]),
        "time_to_complete": _time(figures["completed"]),
    }


def _preview(game: dict[str, Any], stored: dict[str, Any] | None, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "game": game.get("name"),
        **_times(body),
        "stored_now": _times(stored) if stored else "nothing yet",
        "note": _PUBLIC_NOTE,
    }


@op(name="list_playtime_contributions", group="playtime", title="List your playtime figures", read_only=True)
async def list_playtime_contributions(client: IBClient, limit: Limit = 25, offset: Offset = 0) -> dict:
    """List the time-to-beat and time-to-complete figures you have submitted, newest first, in minutes."""
    me = await client.user()
    found = await client.api(
        "GET",
        "/user_playtimes",
        params={"user_id": me.id, "limit": limit, "offset": offset, "sort_field": "updated_at", "sort_order": "desc"},
        action="list_playtime_contributions",
    )
    rows = [
        compact(
            {
                "id": r.get("id"),
                "game": game_line(r.get("game")),
                "beaten_minutes": r.get("campaign_completed"),
                "completed_minutes": r.get("completed"),
                "updated_at": r.get("updated_at"),
            }
        )
        for r in rows_of(found.data, "list_playtime_contributions")
    ]
    return paged("contributions", rows, total=found.total, limit=limit, offset=offset)


@op(name="submit_playtime", group="playtime", title="Submit your playtime", idempotent=True, asks=["playtime"],
    positional=["slug"])
async def submit_playtime(
    client: IBClient,
    slug: Slug,
    beaten_hours: Annotated[
        float | None, Field(description="Time to beat the main game: hours.", ge=0, allow_inf_nan=False)
    ] = None,
    beaten_minutes: Annotated[
        float | None, Field(description="Time to beat the main game: minutes.", ge=0, allow_inf_nan=False)
    ] = None,
    completed_hours: Annotated[
        float | None, Field(description="Time to complete everything: hours.", ge=0, allow_inf_nan=False)
    ] = None,
    completed_minutes: Annotated[
        float | None, Field(description="Time to complete everything: minutes.", ge=0, allow_inf_nan=False)
    ] = None,
) -> dict:
    """Send your time to beat or complete a game to the public playtime data.
    It cannot be deleted. Needs a Beaten or Completed copy."""
    beaten = parse_minutes(beaten_hours, beaten_minutes)
    completed = parse_minutes(completed_hours, completed_minutes)
    if not beaten and not completed:
        raise OpError(
            "nothing_to_submit",
            "No time was given.",
            hint="Pass beaten_hours or beaten_minutes, completed_hours or completed_minutes.",
            failure="input",
        )
    game, stored = await _read_submission(client, slug)
    approved = _preview(game, stored, _figures(stored, beaten, completed))
    await client.approve("playtime", f"Submit your playtime for {game.get('name')}", approved)
    async with client.write_lock():
        game, stored = await _read_submission(client, slug)
        body = _figures(stored, beaten, completed)
        if _preview(game, stored, body) != approved:
            raise OpError(
                "playtime_changed",
                "Your stored figures changed while this was being confirmed, so nothing was sent.",
                hint="Check list_playtime_contributions, then try again.",
            )
        if stored:
            saved = await client.api(
                "PUT", f"/user_playtimes/{int(stored['id'])}", body=body, action="submit_playtime"
            )
        else:
            saved = await client.api(
                "POST",
                "/user_playtimes",
                body={"game_id": _target_game_id(game), **body},
                action="submit_playtime",
            )
    now = {**body, **saved.data} if isinstance(saved.data, dict) else body
    return compact(
        {
            "status": "updated" if stored else "created",
            "game": game_line(game),
            "beaten_minutes": now["campaign_completed"],
            "completed_minutes": now["completed"],
        }
    )
