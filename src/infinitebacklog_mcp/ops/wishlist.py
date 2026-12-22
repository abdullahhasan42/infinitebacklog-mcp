"""Your wishlist: games you want, with notes and a pre-order flag."""
from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from ..client import IBClient, rows_of
from ..registry import OpError, op
from .common import Limit, Offset, Slug, compact, game_line, paged


def _slim_wish(row: dict[str, Any]) -> dict[str, Any]:
    return compact(
        {
            **game_line(row.get("game")),
            "wishlist_id": row.get("id"),
            "notes": row.get("notes"),
            "preorder": row.get("preorder"),
            "favourite": row.get("favourite"),
        }
    )


async def _wish_row(client: IBClient, user_id: int, game_id: int) -> dict[str, Any] | None:
    """The wishlist entry of one game, or None when the game is not on the wishlist."""
    found = await client.api(
        "GET", "/user_wishlists", params={"user_id": user_id, "game_id": game_id}, action="get_wishlist_row"
    )
    rows = rows_of(found.data, "get_wishlist_row")
    return rows[0] if rows else None


@op(name="list_wishlist", group="wishlist", title="List your wishlist", read_only=True)
async def list_wishlist(client: IBClient, limit: Limit = 25, offset: Offset = 0) -> dict:
    """List the games on your wishlist, with notes and pre-order flags."""
    me = await client.user()
    found = await client.api(
        "GET", "/user_wishlists", params={"user_id": me.id, "limit": limit, "offset": offset}, action="list_wishlist"
    )
    rows = [_slim_wish(r) for r in rows_of(found.data, "list_wishlist")]
    return paged("games", rows, total=found.total, limit=limit, offset=offset)


@op(name="save_wishlist_item", group="wishlist", title="Add or edit a wishlist entry", idempotent=True,
    positional=["slug"])
async def save_wishlist_item(
    client: IBClient,
    slug: Slug,
    notes: Annotated[str | None, Field(description="Your note. An empty string clears it.")] = None,
    preorder: Annotated[bool | None, Field(description="Whether you have pre-ordered it.")] = None,
) -> dict:
    """Put a game on your wishlist, or change the note and pre-order flag of one that is there."""
    changing = notes is not None or preorder is not None
    async with client.write_lock():
        me = await client.user()
        game = await client.game(slug)
        game_id = int(game["id"])
        row = await _wish_row(client, me.id, game_id)
        status = "already_on_wishlist" if row else "added"
        if row is None:
            await client.api("POST", "/user_wishlists", body={"game_id": game_id}, action="add_to_wishlist")
        if row is None or changing:
            row = await _wish_row(client, me.id, game_id)
            if row is None:
                raise OpError(
                    "wishlist_row_missing",
                    "The game does not show on your wishlist.",
                    hint="Check with list_wishlist, then try again.",
                )
        if changing:
            body = dict(row)
            if notes is not None:
                body["notes"] = notes
            if preorder is not None:
                body["preorder"] = preorder
            saved = await client.api(
                "PUT", f"/user_wishlists/{int(row['id'])}", body=body, action="save_wishlist_item"
            )
            row = {**body, **saved.data} if isinstance(saved.data, dict) else body
    return {
        "status": status,
        "game": game_line(game),
        "wishlist": compact({k: row.get(k) for k in ("id", "notes", "preorder", "favourite")}),
    }
