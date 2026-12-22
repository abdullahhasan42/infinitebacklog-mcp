"""Your custom game lists. A list can be public, so publishing and changing a public one is asked first."""
from __future__ import annotations

import html
import re
from typing import Annotated, Any

from pydantic import Field

from ..client import IBClient, clean_slug, rows_of, unexpected_reply
from ..normalize import text_to_html
from ..registry import OpError, op
from .common import Limit, Offset, compact, nothing_to_change, paged

TITLE_MAX = 100
LIST_URL = "https://infinitebacklog.net/lists/{}"
_NAMES_SHOWN = 10

Slugs = list[str] | None


def list_body(
    title, description_html, games, *, ranked=False, publish=False, spoilers=False, mature_content=False
) -> dict[str, Any]:
    """The JSON body the site posts for a personal list. A draft unless publish is true."""
    return {
        "banner": None,
        "description": description_html,
        "display": "grid",
        "games": ranked_games(games),
        "list_template_id": None,
        "mature_content": bool(mature_content),
        "post_feed": False,
        "published": bool(publish),
        "ranked": bool(ranked),
        "sorting": "list",
        "sorting_order": "asc",
        "spoilers": bool(spoilers),
        "tags": [],
        "title": title,
        "type": "personal",
    }


def ranked_games(games: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The API needs a 1-based rank on every list entry, in list order."""
    return [{**g, "rank": i} for i, g in enumerate(games, start=1)]


def _slim_list(data: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "title", "description", "published", "ranked", "spoilers", "mature_content", "type")
    out = compact({**{k: data.get(k) for k in keys}, "user": (data.get("user") or {}).get("username")})
    out["games"] = [
        compact({k: g.get(k) for k in ("id", "name", "slug")})
        for g in data.get("games") or []
        if isinstance(g, dict)
    ]
    return out


async def _read_list(client: IBClient, list_id: int) -> dict[str, Any]:
    data = (await client.api("GET", f"/lists/{int(list_id)}", action="get_list")).data
    if not data:
        raise OpError(
            "list_not_found",
            f"Infinite Backlog has no list with the id {list_id}.",
            hint="Use a list_id from get_lists.",
            failure="not_found",
            details={"list_id": list_id},
        )
    if not isinstance(data, dict):
        raise unexpected_reply("get_list")
    return data


async def _owned_list(client: IBClient, list_id: int) -> dict[str, Any]:
    """The list, only when it belongs to the signed-in user."""
    me = await client.user()
    data = await _read_list(client, list_id)
    if str((data.get("user") or {}).get("id")) != str(me.id):
        raise OpError(
            "not_your_list",
            f"List {list_id} belongs to someone else.",
            hint="Use a list_id from get_lists.",
            failure="input",
            details={"list_id": list_id},
        )
    return data


async def _resolve_games(client: IBClient, slugs: list[str]) -> list[dict[str, Any]]:
    items: dict[str, dict[str, Any]] = {}
    for slug in slugs:
        game = await client.game(slug)
        items.setdefault(str(game["id"]), {k: game.get(k) for k in ("id", "name", "slug")})
    return list(items.values())


def _is_entry(game: dict[str, Any], wanted: str) -> bool:
    return wanted in (str(game.get("id")).casefold(), str(game.get("slug") or "").casefold())


def _edited(
    current: dict[str, Any],
    changes: dict[str, Any],
    games: list[dict[str, Any]] | None,
    added: list[dict[str, Any]],
    removed: list[str],
) -> dict[str, Any]:
    """The whole list as it will be sent: the stored record with only the asked changes."""
    # An entry list that is missing would be sent back empty and wipe the list.
    if "games" not in current:
        raise unexpected_reply("get_list")
    before = rows_of(current["games"], "get_list")
    if games is not None:
        # Entries that stay keep whatever else the site stored on them.
        stored = {str(g.get("id")): g for g in before}
        after = [stored.get(str(g["id"]), g) for g in games]
    else:
        missing = [n for n in removed if not any(_is_entry(g, n.casefold()) for g in before)]
        if missing:
            raise OpError(
                "game_not_on_list",
                f"Not on this list: {', '.join(missing)}. Nothing was changed.",
                hint="Use slugs or ids from get_lists with this list_id.",
                failure="not_found",
                details={"games": missing},
            )
        have = {str(g.get("id")) for g in before}
        after = [*before, *(g for g in added if str(g["id"]) not in have)]
        drop = [n.casefold() for n in removed]
        after = [g for g in after if not any(_is_entry(g, n) for n in drop)]
    return {**current, **changes, "games": ranked_games(after), "post_feed": False}


def _shown(body: dict[str, Any]) -> tuple[Any, ...]:
    """What an approval covers. A different value at write time means it no longer applies."""
    keys = ("title", "description", "published", "ranked", "spoilers", "mature_content")
    return (*(body.get(k) for k in keys), [str(g.get("id")) for g in body.get("games") or []])


def _preview(body: dict[str, Any], before: list[dict[str, Any]], change: str) -> dict[str, Any]:
    after = body.get("games") or []
    old = {str(g.get("id")) for g in before}
    new = {str(g.get("id")) for g in after}
    added = [g.get("name") for g in after if str(g.get("id")) not in old]
    removed = [g.get("name") for g in before if str(g.get("id")) not in new]
    text = " ".join(html.unescape(re.sub(r"<[^>]*>", " ", str(body.get("description") or ""))).split())
    return compact(
        {
            "title": body.get("title"),
            "change": change,
            "games": len(after),
            "game_names": [g.get("name") for g in after[:_NAMES_SHOWN]],
            "added": added[:_NAMES_SHOWN],
            "added_count": len(added) or None,
            "removed": removed[:_NAMES_SHOWN],
            "removed_count": len(removed) or None,
            "description": text[:300],
            "spoilers": body.get("spoilers") or None,
            "mature_content": body.get("mature_content") or None,
        }
    )


def _list_reply(status: str, reply: Any, sent: dict[str, Any]) -> dict[str, Any]:
    stored = {**sent, **reply} if isinstance(reply, dict) else sent
    out: dict[str, Any] = {"status": status, "list": _slim_list(stored)}
    if stored.get("id"):
        out["url"] = LIST_URL.format(stored["id"])
    return out


@op(name="get_lists", group="lists", title="Read your lists", read_only=True, positional=["list_id"])
async def get_lists(
    client: IBClient,
    list_id: Annotated[int | None, Field(description="One list with its games. Left out: your lists.", ge=1)] = None,
    limit: Limit = 25,
    offset: Offset = 0,
) -> dict:
    """List your custom game lists, or show one list with its games in order. limit and offset page your lists."""
    if list_id is not None:
        return {"list": _slim_list(await _read_list(client, list_id))}
    me = await client.user()
    found = await client.api(
        "GET", "/lists", params={"user_id": me.id, "limit": limit, "offset": offset}, action="list_my_lists"
    )
    keys = ("id", "title", "published", "total_games", "updated_at")
    rows = [compact({k: r.get(k) for k in keys}) for r in rows_of(found.data, "list_my_lists")]
    return paged("lists", rows, total=found.total, limit=limit, offset=offset)


@op(name="save_list", group="lists", title="Create or edit a list", asks=["publish"], positional=["list_id"])
async def save_list(
    client: IBClient,
    list_id: Annotated[int | None, Field(description="List to edit. Left out: create a new list.", ge=1)] = None,
    title: Annotated[str | None, Field(description="1 to 100 characters. Needed for a new list.")] = None,
    description: Annotated[str | None, Field(description="Text about the list. An empty string clears it.")] = None,
    games: Annotated[Slugs, Field(description="Game slugs in order. On an edit it replaces all entries.")] = None,
    add_games: Annotated[Slugs, Field(description="Edit only: game slugs to add at the end.")] = None,
    remove_games: Annotated[Slugs, Field(description="Edit only: slugs or ids of entries to remove.")] = None,
    ranked: Annotated[bool | None, Field(description="Show positions as a ranking.")] = None,
    publish: Annotated[bool | None, Field(description="true makes it public, false makes it a draft.")] = None,
    spoilers: Annotated[bool | None, Field(description="Mark that it has spoilers.")] = None,
    mature_content: Annotated[bool | None, Field(description="Mark that it has mature content.")] = None,
) -> dict:
    """Create a game list, or edit one of yours.
    A new list is a draft unless publish is true. Saving a public list asks you first."""
    name = None if title is None else title.strip()
    if (list_id is None and name is None) or (name is not None and not 1 <= len(name) <= TITLE_MAX):
        raise OpError("invalid_title", "A list needs a title.", hint="Use 1 to 100 characters.", failure="input")
    add = [s for s in add_games or [] if s.strip()]
    remove = [s.strip() for s in remove_games or [] if s.strip()]
    if list_id is None and (add or remove):
        raise OpError(
            "conflicting_fields",
            "add_games and remove_games are for editing a list.",
            hint="Pass games for a new list.",
            failure="input",
        )
    if games is not None and (add or remove):
        raise OpError(
            "conflicting_fields",
            "games replaces all entries, so it cannot be combined with add_games or remove_games.",
            hint="Pass games, or add_games and remove_games.",
            failure="input",
        )
    text = None
    if description is not None:
        text = text_to_html(description) if description.strip() else ""
    given = {
        "title": name,
        "description": text,
        "ranked": ranked,
        "published": publish,
        "spoilers": spoilers,
        "mature_content": mature_content,
    }
    changes = {k: v for k, v in given.items() if v is not None}
    if list_id is not None and not changes and games is None and not add and not remove:
        raise nothing_to_change()
    # Every slug is checked and looked up before anything is written.
    slugs = None if games is None else [clean_slug(s) for s in games if s.strip()]
    add = [clean_slug(s) for s in add]
    order = None if slugs is None else await _resolve_games(client, slugs)
    added = await _resolve_games(client, add)

    if list_id is None:
        body = list_body(
            name, text or "", order or [], ranked=ranked, publish=publish, spoilers=spoilers,
            mature_content=mature_content,
        )
        if body["published"]:
            preview = _preview(body, body["games"], "new public list")
            await client.approve("publish", f"Publish your new list {name}", preview)
        async with client.write_lock():
            made = await client.api("POST", "/lists", body=body, action="create_list")
        return _list_reply("created", made.data, body)

    current = await _owned_list(client, list_id)
    body = _edited(current, changes, order, added, remove)
    approved = None
    if body.get("published"):
        change = "edit of a public list" if current.get("published") else "draft going public"
        preview = _preview(body, rows_of(current["games"], "get_list"), change)
        approved = _shown(body)
        await client.approve("publish", f"Publish your list {body.get('title')}", preview)
    async with client.write_lock():
        body = _edited(await _owned_list(client, list_id), changes, order, added, remove)
        if body.get("published") and _shown(body) != approved:
            raise OpError(
                "list_changed",
                "The list changed while it was being saved, so nothing was changed.",
                hint="Look at it with get_lists, then try again.",
            )
        saved = await client.api("PUT", f"/lists/{int(list_id)}", body=body, action="update_list")
    return _list_reply("updated", saved.data, body)
