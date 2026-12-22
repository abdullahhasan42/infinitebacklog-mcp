"""Argument types and small helpers that several operations share."""
from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping
from typing import Annotated, Any, Literal

from pydantic import Field

from ..client import GameCopy, IBClient
from ..normalize import slim_collection_row, slim_game
from ..registry import OpError

Slug = Annotated[str, Field(description="Game slug from search_games, or the game's URL.")]
CollectionId = Annotated[int | None, Field(description="Which copy. Needed only when you own several.")]
Limit = Annotated[int, Field(description="How many to return.", ge=1, le=100)]
Offset = Annotated[int, Field(description="How many to skip; use next_offset from the last reply.", ge=0)]
Detail = Annotated[Literal["concise", "full"], Field(description="full adds every stored field.")]

# What a copy shows by default. detail="full" returns the whole row.
COPY_KEYS = (
    "id",
    "platform",
    "format",
    "status_name",
    "completion_name",
    "manual_progress",
    "playtime_minutes",
    "times_completed",
    "completion_date",
    "ownership_name",
    "notes",
    "tags",
    "additions",
)


def compact(value: Any) -> Any:
    """The same data without None, empty text, empty lists and empty objects. Zero and False stay."""
    if isinstance(value, Mapping):
        out = {k: compact(v) for k, v in value.items()}
        return {k: v for k, v in out.items() if v is not None and v != "" and v != [] and v != {}}
    if isinstance(value, (list, tuple)):
        return [compact(v) for v in value]
    return value


def paged(key: str, rows: list[Any], *, total: int | None, limit: int, offset: int) -> dict[str, Any]:
    """A page of results. next_offset is there only when more may follow."""
    out: dict[str, Any] = {"count": len(rows), key: rows}
    if total is not None:
        out["total"] = total
    more = offset + len(rows) < total if total is not None else len(rows) == limit
    if rows and more:
        out["next_offset"] = offset + len(rows)
    return out


def game_line(game: Mapping[str, Any] | None) -> dict[str, Any]:
    """Name, slug, year and kind of a game."""
    slim = slim_game(dict(game)) if game else None
    return {k: v for k, v in (slim or {}).items() if k in ("id", "name", "slug", "year", "category")}


async def platform_names(client: IBClient) -> dict[int, str]:
    return {int(p["id"]): str(p.get("name")) for p in await client.platforms() if p.get("id") is not None}


def copy_view(row: Mapping[str, Any], names: dict[int, str], detail: str = "concise") -> dict[str, Any]:
    """One collection copy as a reply: a short view, or every stored field."""
    slim = slim_collection_row(dict(row), names) or {}
    if detail == "full":
        return slim
    return compact({k: slim.get(k) for k in COPY_KEYS})


async def part(call: Awaitable[Any]) -> Any:
    """One section of a reply that has several. A failed section shows its error in place,
    so it never looks empty. Sign-in and network failures stop the whole operation."""
    try:
        return await call
    except OpError as exc:
        if exc.failure in ("sign_in", "network"):
            raise
        return exc.to_dict()


Changes = Callable[[GameCopy], "dict[str, Any] | Awaitable[dict[str, Any]]"]


async def update_copy(client: IBClient, slug: str, collection_id: int | None, changes: Changes) -> dict[str, Any]:
    """Read a copy, apply changes, and send the whole row back, all inside the write lock.

    changes gets the fresh GameCopy and returns the fields to set. An empty dict means
    there is nothing to save, and nothing is sent.
    """
    # Read before anything is written, so that a failure here cannot hide a save that worked.
    names = await platform_names(client)
    async with client.write_lock():
        found = await client.game_copy(slug, collection_id)
        wanted = changes(found)
        if inspect.isawaitable(wanted):
            wanted = await wanted
        row = found.copy
        if wanted:
            saved = await client.save_copies([{**row, **wanted}])
            row = saved[0] if isinstance(saved, list) and saved else {**row, **wanted}
    return {
        "game": game_line(found.game),
        "changed": sorted(wanted),
        "copy": compact(copy_view(row, names, "full")),
    }


def nothing_to_change() -> OpError:
    return OpError("nothing_to_change", "No change was given.", hint="Pass at least one field to change.", failure="input")


def unknown_value(argument: str, value: Any, allowed: Any) -> OpError:
    return OpError(
        f"unknown_{argument}",
        f"{value!r} is not a known {argument.replace('_', ' ')}.",
        hint=f"Use one of: {', '.join(str(a) for a in allowed)}.",
        failure="input",
    )
