"""Deleting one thing: read it, ask, read it again, back it up, then remove it."""
from __future__ import annotations

import html
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import Field

from .. import backup
from ..approval import load_settings
from ..client import IBClient, clean_slug, rows_of, unexpected_reply
from ..registry import OpError, op
from .collection import _match
from .common import CollectionId, compact, copy_view, game_line, platform_names
from .lists import _owned_list, _slim_list, list_body
from .play_records import _member_ids, _read_records, _require_category, _summarize, _walk
from .playthroughs import _find, _slim_playthrough, _slim_session
from .reviews import _SUB_SCORES, _my_review, my_rating, rating_view
from .tags import all_tags
from .wishlist import _wish_row

Kind = Literal[
    "copy", "content", "rating", "review", "play_record_row", "play_record_category", "playthrough", "session",
    "tag", "wishlist", "list",
]

# For each kind: the arguments it needs, and the ones it may take.
_ARGUMENTS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "copy": (("slug", "collection_id"), ()),
    "content": (("slug", "name"), ("collection_id",)),
    "rating": (("slug",), ()),
    "review": (("slug",), ()),
    "play_record_row": (("slug", "name", "row"), ("collection_id",)),
    "play_record_category": (("slug", "name"), ("collection_id",)),
    "playthrough": (("slug",), ("name", "item_id", "collection_id")),
    "session": (("slug", "item_id"), ("collection_id",)),
    "tag": (("name",), ()),
    "wishlist": (("slug",), ()),
    "list": (("item_id",), ()),
}
_TEXT_SHOWN = 200


@dataclass(frozen=True)
class _Target:
    label: str  # "your copy of Hades (PC)"
    preview: dict[str, Any]
    data: dict[str, Any]  # what the backup holds
    state: Any  # if this differs on the second read, the yes no longer applies
    view: dict[str, Any]
    remove: Callable[[], Awaitable[Any]]


def _check(kind: str, given: dict[str, Any]) -> None:
    needs, takes = _ARGUMENTS[kind]
    unused = [k for k, v in given.items() if v is not None and k not in needs and k not in takes]
    if unused:
        raise OpError(
            "argument_not_used",
            f"Deleting a {kind.replace('_', ' ')} does not use: {', '.join(unused)}.",
            hint=f"Pass only: {', '.join([*needs, *takes])}.",
            failure="input",
            details={"arguments": unused},
        )
    absent = {k for k, v in given.items() if v is None or (isinstance(v, str) and not v.strip())}
    missing = [k for k in needs if k in absent]
    if kind == "playthrough" and {"name", "item_id"} <= absent:
        missing.append("name or item_id")
    if missing:
        raise OpError(
            "argument_missing",
            f"Deleting a {kind.replace('_', ' ')} needs: {', '.join(missing)}.",
            hint="Pass it and try again.",
            failure="input",
            details={"arguments": missing},
        )
    if kind == "playthrough" and not {"name", "item_id"} & absent:
        raise OpError("conflicting_fields", "Both name and item_id were given.", hint="Pass one of the two.",
                      failure="input")


def _stable(value: Any) -> Any:
    """Without the nested game and user objects, whose site counters change on their own."""
    if isinstance(value, Mapping):
        return {k: _stable(v) for k, v in value.items() if k not in ("game", "user")}
    if isinstance(value, list):
        return [_stable(v) for v in value]
    return value


def _short(value: Any) -> Any:
    return value[:_TEXT_SHOWN] if isinstance(value, str) else value


def _deleting(client: IBClient, path: str) -> Callable[[], Awaitable[Any]]:
    # A DELETE is sent again after a network failure, and then answers 404 although the first one worked.
    return lambda: client.api("DELETE", path, missing_ok=True, action="delete_item")


def _not_found(code: str, message: str, hint: str, **details: Any) -> OpError:
    return OpError(code, message, hint=hint, failure="not_found", details=details)


async def _game(client: IBClient, slug: str) -> tuple[str, dict[str, Any], str]:
    safe = clean_slug(slug)
    game = await client.game(safe)
    return safe, {**game_line(game), "id": int(game["id"])}, str(game.get("name") or safe)


# --- one reader per kind ------------------------------------------------------


async def _copy(client: IBClient, args: dict) -> _Target:
    found = await client.game_copy(args["slug"], args["collection_id"])
    row, cid = found.copy, int(found.copy["id"])
    names = await platform_names(client)
    view = copy_view(row, names)
    playthroughs = await backup.saved_playthroughs(client, cid)
    stats_id = row.get("gameplay_stats_id")
    records, shared = None, False
    if stats_id:
        records = await _read_records(client, stats_id)
        shared = any(str(m) != str(cid) for m in _member_ids(records.get("collection_games"))) or any(
            str(c.get("id")) != str(cid) and str(c.get("gameplay_stats_id")) == str(stats_id) for c in found.copies
        )
    name = str(found.game.get("name") or found.slug)
    preview = {
        "game": name,
        "platform": view.get("platform"),
        "status": view.get("status_name"),
        "completion": view.get("completion_name"),
        "playtime_minutes": view.get("playtime_minutes"),
        "playthroughs": len(playthroughs),
        "sessions": sum(len(p.get("sessions") or []) for p in playthroughs),
        "play_record_categories": 0 if shared else len(list(_walk((records or {}).get("categories") or []))),
        "dlc_and_add_ons": len(row.get("additions") or []),
        "tags": len(row.get("tags") or []),
    }
    if shared:
        preview["play_records"] = "shared with another copy, so they stay"
    game = {**game_line(found.game), "id": found.game_id}
    data = {"game": game, "copy": row, "playthroughs": playthroughs, "play_records": records}
    return _Target(
        f"your copy of {name} ({view.get('platform') or 'unknown platform'})",
        preview,
        data,
        _stable(data),
        {"game": game_line(found.game), "copy": view},
        _deleting(client, f"/user_collections/{cid}"),
    )


async def _content(client: IBClient, args: dict) -> _Target:
    found = await client.game_copy(args["slug"], args["collection_id"])
    row = found.copy
    names = await platform_names(client)
    platform = copy_view(row, names).get("platform")
    additions = [a for a in row.get("additions") or [] if isinstance(a, dict)]
    owned = [{"id": a.get("game_id"), "name": (a.get("game") or {}).get("name"), "entry": a} for a in additions]
    wanted = args["name"].strip()
    name = str(found.game.get("name") or found.slug)
    hits = _match(wanted, owned, name)
    if not hits:
        raise _not_found("content_not_found", f"This copy has no content called {wanted!r}.",
                         "Use a title or game id from get_copies.", name=wanted)
    if len(hits) > 1:
        raise OpError(
            "ambiguous_content",
            f"Several things on this copy match {wanted!r}.",
            hint="Pass the game id as name.",
            failure="input",
            details={"matches": [{"id": h["id"], "name": h["name"]} for h in hits]},
        )
    entry = hits[0]["entry"]
    title = str(hits[0]["name"] or hits[0]["id"])
    keep = [a for a in row.get("additions") or [] if a != entry]
    data = {"game": {**game_line(found.game), "id": found.game_id}, "collection_id": row["id"], "entry": entry}
    preview = compact({"game": name, "platform": platform, "content": title, "completion": entry.get("completion")})
    return _Target(
        f"{title} from your copy of {name} ({platform or 'unknown platform'})",
        preview,
        data,
        _stable(row),
        compact({"game": game_line(found.game), "collection_id": row["id"], "content": title}),
        lambda: client.save_copies([{**row, "additions": keep}]),
    )


async def _rating(client: IBClient, args: dict) -> _Target:
    me = await client.user()
    slug, game, name = await _game(client, args["slug"])
    record = await my_rating(client, me.id, game["id"])
    if record is None:
        raise _not_found("no_rating", f"You have not rated {name}.", "There is nothing to delete.")
    # The site refuses this too, but only after a backup nobody needs has been saved.
    if await _my_review(client, me.username, slug) is not None:
        raise OpError("review_attached", f"Your review of {name} uses this rating.",
                      hint="Delete the review first, then the rating.", failure="input")
    scores = {k: v for k, v in (rating_view(record) or {}).items() if k != "id"}
    return _Target(
        f"your rating of {name}",
        {"game": name, **scores},
        {"game": game, "rating": record},
        _stable(record),
        {"game": game, "rating": scores},
        _deleting(client, f"/ratings/{int(record['id'])}"),
    )


async def _review(client: IBClient, args: dict) -> _Target:
    me = await client.user()
    slug, game, name = await _game(client, args["slug"])
    record = await _my_review(client, me.username, slug)
    if record is None:
        raise _not_found("no_review", f"You have no review of {name}.", "There is nothing to delete.")
    text = " ".join(html.unescape(re.sub(r"<[^>]*>", " ", str(record.get("content") or ""))).split())
    public = bool(record.get("published"))
    preview = compact(
        {
            "game": name,
            "public": public,
            "title": record.get("title"),
            "score": record.get("score"),
            "characters": len(text),
            "text_start": _short(text),
        }
    )
    # The fields you wrote. Counters such as views may move while the question is open.
    keys = ("id", "published", "title", "content", "pros", "cons", "score", "spoilers", "mature_content",
            "language", "completion", "acquisition", "platform_id", "edition_id", *_SUB_SCORES)
    return _Target(
        f"your review of {name}",
        preview,
        {"game": game, "review": record},
        {k: record.get(k) for k in keys},
        compact({"game": game, "review_id": record.get("id"), "title": record.get("title"), "public": public}),
        _deleting(client, f"/reviews/{int(record['id'])}"),
    )


async def _records(client: IBClient, args: dict) -> tuple[Any, int, dict, dict, int]:
    """The copy, its records, the named category and how many other copies share them."""
    found = await client.game_copy(args["slug"], args["collection_id"])
    stats_id = found.copy.get("gameplay_stats_id")
    if not stats_id:
        raise _not_found("no_play_records", "This copy has no play records.", "There is nothing to delete.")
    stats = await _read_records(client, stats_id)
    category = _require_category(stats, args["name"].strip())
    others = [m for m in _member_ids(stats.get("collection_games")) if str(m) != str(found.copy.get("id"))]
    return found, int(stats["id"]), stats, category, len(others)


async def _row(client: IBClient, args: dict) -> _Target:
    found, stats_id, _, category, others = await _records(client, args)
    rows = [dict(r) for r in rows_of(category.get("data"), "get_play_records")]
    number = args["row"]
    if number > len(rows):
        raise _not_found("row_not_found", "No such row in this category.",
                         "Use a row number from list_play_records.", rows=len(rows))
    shown = {k: _short(v) for k, v in _summarize(category)["rows"][number - 1].items() if k != "row"}
    removed = rows[number - 1]
    left = [{**r, "order": i} for i, r in enumerate(rows[: number - 1] + rows[number:], start=1)]
    body = {**category, "data": left}
    body.pop("children", None)
    name = str(found.game.get("name") or found.slug)
    preview = {"game": name, "category": category.get("name"), "row_number": number, "row": shown}
    if others:
        preview["also_on_other_copies"] = others
    data = {
        "game": {**game_line(found.game), "id": found.game_id},
        "collection_id": found.copy["id"],
        "play_records_id": stats_id,
        "category": category,
        "row_number": number,
        "row": removed,
    }
    path = f"/user_collection_gameplay_stats/{stats_id}/categories/{int(category['id'])}"
    return _Target(
        f"row {number} of {category.get('name')} on {name}",
        preview,
        data,
        _stable(data),
        {"game": game_line(found.game), "category": category.get("name"), "row": shown},
        lambda: client.api("PUT", path, body=body, action="delete_item"),
    )


async def _category(client: IBClient, args: dict) -> _Target:
    found, stats_id, stats, category, others = await _records(client, args)
    tree = list(_walk([category]))
    parent = next(
        (c.get("name") for c in _walk(stats.get("categories") or []) if c.get("id") == category.get("parent_id")),
        None,
    )
    name = str(found.game.get("name") or found.slug)
    preview = {
        "game": name,
        "category": category.get("name"),
        "type": category.get("type"),
        "rows": sum(len(c.get("data") or []) for c in tree),
        "sub_categories": len(tree) - 1,
    }
    if others:
        preview["also_on_other_copies"] = others
    data = {
        "game": {**game_line(found.game), "id": found.game_id},
        "collection_id": found.copy["id"],
        "play_records_id": stats_id,
        "parent_name": parent,
        "category": category,
    }
    return _Target(
        f"the category {category.get('name')} on {name}",
        preview,
        data,
        _stable(data),
        {"game": game_line(found.game), "category": category.get("name"), "rows": preview["rows"]},
        _deleting(client, f"/user_collection_gameplay_stats/{stats_id}/categories/{int(category['id'])}"),
    )


async def _playthrough(client: IBClient, args: dict) -> _Target:
    found = await client.game_copy(args["slug"], args["collection_id"])
    cid = int(found.copy["id"])
    saved = await backup.saved_playthroughs(client, cid)
    if args["item_id"] is not None:
        target = next((p for p in saved if str(p.get("id")) == str(args["item_id"])), None)
    else:
        target = _find(saved, args["name"])
    if target is None:
        raise _not_found(
            "playthrough_not_found",
            "No single playthrough of this copy matches.",
            "Pass an id from list_playthroughs as item_id.",
            playthroughs=[compact({k: p.get(k) for k in ("id", "name", "type")}) for p in saved],
        )
    name = str(found.game.get("name") or found.slug)
    sessions = target.get("sessions") or []
    preview = compact(
        {
            "game": name,
            "playthrough": target.get("name"),
            "type": target.get("type"),
            "sessions": len(sessions),
            "session_minutes": sum(s.get("duration") or 0 for s in sessions),
        }
    )
    others = [m for m in _member_ids(target.get("collection_games")) if str(m) != str(cid)]
    if others:
        preview["also_on_other_copies"] = len(others)
    data = {"game": {**game_line(found.game), "id": found.game_id}, "collection_id": cid, "playthrough": target}
    short = _slim_playthrough(target)
    short.pop("sessions", None)
    return _Target(
        f"the playthrough {target.get('name')} of {name}",
        preview,
        data,
        _stable(data),
        {"game": game_line(found.game), "playthrough": short, "sessions": len(sessions)},
        _deleting(client, f"/user_collection_playthroughs/{int(target['id'])}"),
    )


async def _session(client: IBClient, args: dict) -> _Target:
    found = await client.game_copy(args["slug"], args["collection_id"])
    cid = int(found.copy["id"])
    for playthrough in await backup.saved_playthroughs(client, cid):
        for session in playthrough.get("sessions") or []:
            if str(session.get("id")) != str(args["item_id"]):
                continue
            name = str(found.game.get("name") or found.slug)
            preview = compact(
                {
                    "game": name,
                    "playthrough": playthrough.get("name"),
                    "date": session.get("date"),
                    "minutes": session.get("duration"),
                    "status": session.get("status"),
                    "notes": _short(session.get("content")),
                }
            )
            data = {
                "game": {**game_line(found.game), "id": found.game_id},
                "collection_id": cid,
                "playthrough": {"id": playthrough["id"], "name": playthrough.get("name")},
                "session": session,
            }
            path = f"/user_collection_playthroughs/{int(playthrough['id'])}/sessions/{int(session['id'])}"
            return _Target(
                f"the session of {session.get('date')} on {name}",
                preview,
                data,
                _stable(data),
                {"game": game_line(found.game), "session": _slim_session(session)},
                _deleting(client, path),
            )
    raise _not_found("session_not_found", f"This copy has no session with the id {args['item_id']}.",
                     "Use a session id from list_playthroughs.", session_id=args["item_id"])


async def _tag(client: IBClient, args: dict) -> _Target:
    me = await client.user()
    wanted = args["name"].strip().casefold()
    tag = next((t for t in await all_tags(client, me.id) if str(t.get("name")).casefold() == wanted), None)
    if tag is None:
        raise _not_found("tag_not_found", f"You have no tag called {args['name'].strip()!r}.",
                         "Use a name from list_tags.")
    preview = compact(
        {
            "tag": tag.get("name"),
            "color": tag.get("color"),
            "description": tag.get("description"),
            "effect": "It is taken off every game that has it.",
        }
    )
    return _Target(
        f"your tag {tag.get('name')}",
        preview,
        {"tag": tag},
        _stable(tag),
        {"tag": tag.get("name")},
        _deleting(client, f"/user_collection_tags/{int(tag['id'])}"),
    )


async def _wishlist(client: IBClient, args: dict) -> _Target:
    me = await client.user()
    _, game, name = await _game(client, args["slug"])
    entry = await _wish_row(client, me.id, game["id"])
    if entry is None:
        raise _not_found("not_on_wishlist", f"{name} is not on your wishlist.", "There is nothing to delete.")
    kept = {k: entry.get(k) for k in ("notes", "preorder", "favourite")}
    preview = compact({"game": name, **kept, "notes": _short(kept["notes"])})
    return _Target(
        f"{name} on your wishlist",
        preview,
        {"game": game, "entry": entry},
        {"id": entry.get("id"), **kept},
        {"game": game},
        _deleting(client, f"/user_wishlists/game/{game['id']}"),
    )


async def _list(client: IBClient, args: dict) -> _Target:
    list_id = args["item_id"]
    record = await _owned_list(client, list_id)
    # A backup without its games would bring back an empty list.
    if "games" not in record:
        raise unexpected_reply("get_list")
    games = rows_of(record["games"], "get_list")
    public = bool(record.get("published"))
    title = record.get("title")
    preview = compact(
        {"title": title, "public": public, "games": len(games), "game_names": [g.get("name") for g in games[:10]]}
    )
    state = {k: record.get(k) for k in list_body("", "", []) if k not in ("games", "post_feed")}
    state["games"] = [g.get("id") for g in games]
    view = _slim_list(record)
    return _Target(
        f"your list {title}",
        preview,
        {"list": record},
        state,
        compact({"list_id": list_id, "title": view.get("title"), "public": public, "games": len(games)}),
        _deleting(client, f"/lists/{int(list_id)}"),
    )


_READERS: dict[str, Callable[[IBClient, dict], Awaitable[_Target]]] = {
    "copy": _copy,
    "content": _content,
    "rating": _rating,
    "review": _review,
    "play_record_row": _row,
    "play_record_category": _category,
    "playthrough": _playthrough,
    "session": _session,
    "tag": _tag,
    "wishlist": _wishlist,
    "list": _list,
}


@op(name="delete_item", group="delete", title="Delete one thing", destructive=True, asks=["delete"],
    positional=["kind", "slug"])
async def delete_item(
    client: IBClient,
    kind: Annotated[Kind, Field(description="What to delete. content means DLC or add-ons on a copy.")],
    slug: Annotated[str | None, Field(description="Game slug or URL. Not used for tag or list.")] = None,
    collection_id: CollectionId = None,
    name: Annotated[str | None, Field(description="Content, category, playthrough or tag name.")] = None,
    item_id: Annotated[int | None, Field(description="Playthrough, session or list id.", ge=1)] = None,
    row: Annotated[int | None, Field(description="play_record_row only: the row number from 1.", ge=1)] = None,
) -> dict:
    """Delete one thing: a copy, DLC on a copy, rating, review, play record row or category, playthrough,
    session, tag, wishlist entry or list of yours. You are asked first, and a backup is saved
    unless backups are off."""
    args = {"slug": slug, "collection_id": collection_id, "name": name, "item_id": item_id, "row": row}
    _check(kind, args)
    read = _READERS[kind]
    shown = await read(client, args)
    backups = load_settings().backups
    note = "yes, so it can be restored" if backups else "no, backups are off, so this cannot be undone"
    await client.approve("delete", f"Delete {shown.label}", {**shown.preview, "backup": note})
    async with client.write_lock():
        current = await read(client, args)
        if current.state != shown.state or current.preview != shown.preview:
            raise OpError(
                "changed_since_preview",
                "It changed after you were shown it, so nothing was deleted.",
                hint="Run delete_item again to see what is there now.",
            )
        saved = None
        if backups:
            me = await client.user()
            title = current.label[:1].upper() + current.label[1:]
            saved = backup.save(kind, title, me.id, current.data)
        try:
            await current.remove()
        except OpError as error:
            if saved:
                error.details["backup"] = saved.id
            raise
    out: dict[str, Any] = {"deleted": current.view, "backup": saved.id if saved else None}
    if saved:
        out["restore"] = f"ibl restore {saved.id}"
    else:
        out["note"] = "Backups are off, so this cannot be undone."
    return out
