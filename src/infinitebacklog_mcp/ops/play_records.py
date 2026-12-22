"""Play records: the categories of key/values, checklists, progress bars, tables and notes on one copy."""
from __future__ import annotations

import json
import re
from typing import Annotated, Any, Literal

from pydantic import Field

from ..client import IBClient, clean_slug, rows_of, unexpected_reply
from ..config import PLAY_RECORD_TYPES
from ..normalize import normalize_play_record_type, text_to_html
from ..registry import OpError, op
from .common import CollectionId, Slug, compact, game_line, nothing_to_change, unknown_value

_TRUE = ("1", "true", "yes", "y", "done", "unlocked", "x", "checked")


def _empty_category(name: str, type_id: str, columns: int, order: int, parent_id: Any = None) -> dict[str, Any]:
    """The site's new-category object (v2.1.0)."""
    return {
        "name": name,
        "bordered": False,
        "columns": columns,
        "type": type_id,
        "description_available": False,
        "date_available": False,
        "data": [],
        "order": order,
        "icon": None,
        "parent_id": parent_id,
        "icon_size": "small",
        "dlc_game_id": None,
        "bundled_game_id": None,
    }


def _walk(categories: list[dict[str, Any]]):
    for cat in categories or []:
        yield cat
        yield from _walk(cat.get("children") or [])


def _find_category(stats: dict[str, Any], category: str) -> dict[str, Any] | None:
    key = (category or "").strip()
    cats = list(_walk(stats.get("categories") or []))
    if key.isdigit():
        for cat in cats:
            if str(cat.get("id")) == key:
                return cat
    for cat in cats:
        if str(cat.get("name") or "").casefold() == key.casefold():
            return cat
    return None


def _summarize(cat: dict[str, Any]) -> dict[str, Any]:
    rows = []
    for idx, item in enumerate(cat.get("data") or [], start=1):
        if not isinstance(item, dict):
            continue
        clean = {k: v for k, v in item.items() if k not in ("icon", "order") and v not in (None, "")}
        rows.append({"row": idx, **clean})
    out = {
        "id": cat.get("id"),
        "name": cat.get("name"),
        "type": cat.get("type"),
        "columns": cat.get("columns"),
        "rows": rows,
    }
    if cat.get("achievements"):
        out["achievements"] = True
    if cat.get("children"):
        out["children"] = [_summarize(c) for c in cat["children"]]
    return out


def _require_category(stats: dict[str, Any], category: str) -> dict[str, Any]:
    found = _find_category(stats, category)
    if found is None:
        have = [str(c.get("name")) for c in _walk(stats.get("categories") or [])]
        raise OpError(
            "category_not_found",
            f"This copy has no play records category called {category!r}.",
            hint=f"Use one of: {', '.join(have)}." if have else "Create one with set_play_record_category.",
            failure="not_found",
            details={"have": have},
        )
    return found


def _require_parent(stats: dict[str, Any], parent: str) -> dict[str, Any]:
    above = _find_category(stats, parent)
    if above is None:
        raise OpError(
            "parent_not_found",
            f"This copy has no play records category called {parent!r}.",
            hint="Use a name or id from list_play_records.",
            failure="not_found",
            details={"have": [str(c.get("name")) for c in _walk(stats.get("categories") or [])]},
        )
    return above


async def _read_records(client: IBClient, stats_id: Any) -> dict[str, Any]:
    data = (
        await client.api("GET", f"/user_collection_gameplay_stats/{int(stats_id)}", action="get_play_records")
    ).data
    if not isinstance(data, dict) or not str(data.get("id") or "").isdigit():
        raise unexpected_reply("get_play_records")
    rows_of(data.get("categories"), "get_play_records")
    return data


def _stored(reply: Any, sent: dict[str, Any]) -> dict[str, Any]:
    """The record after a write: what was sent, overlaid with what the site answered."""
    return {**sent, **reply} if isinstance(reply, dict) else sent


def _member_id(item: Any) -> str:
    return str(item.get("id") if isinstance(item, dict) else item)


def _member_ids(members: Any) -> list[Any]:
    return [int(m) if m.isdigit() else m for m in (_member_id(x) for x in members or [])]


def _parse_values(value: str) -> list[str]:
    raw = (value or "").strip()
    if raw.startswith("["):
        try:
            return [str(x) for x in json.loads(raw)]
        except ValueError:
            raise OpError(
                "invalid_values",
                "The table row could not be read from value.",
                hint="Pass the cells as values, one entry per column.",
                failure="input",
            ) from None
    return [p.strip() for p in raw.split("|")]


def _row_for(cat_type: str, base: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    """Merge the given fields into one row of the category's type. None leaves a field as it is."""
    row = dict(base)
    name, value = fields.get("name"), fields.get("value")
    if cat_type == "keyValue":
        row.setdefault("icon", "")
        if name is not None:
            row["name"] = name
        if value is not None:
            row["value"] = value
    elif cat_type == "checkbox":
        row.setdefault("icon", "")
        row.setdefault("unlocked", False)
        row.setdefault("earned_date", None)
        if name is not None:
            row["name"] = name
        unlocked = fields.get("unlocked")
        if unlocked is None and value:
            unlocked = str(value).strip().lower() in _TRUE
        if unlocked is not None:
            row["unlocked"] = bool(unlocked)
    elif cat_type == "progress":
        row.setdefault("icon", "")
        row.setdefault("description", "")
        row.setdefault("progress_earned", 0)
        row.setdefault("progress_total", 0)
        row.setdefault("earned_date", None)
        if name is not None:
            row["name"] = name
        if value is not None and str(value).strip():
            number = r"(\d+(?:\.\d*)?|\.\d+)"
            m = re.match(rf"^\s*{number}\s*(?:/\s*{number})?\s*$", str(value))
            if m:
                row["progress_earned"] = float(m.group(1))
                if m.group(2):
                    row["progress_total"] = float(m.group(2))
        for key in ("progress_earned", "progress_total"):
            if fields.get(key) is not None:
                row[key] = float(fields[key])
    elif cat_type == "table":
        if fields.get("values") is not None:
            row["values"] = fields["values"]
        elif value:
            row["values"] = _parse_values(str(value))
        row.setdefault("values", [""])
    elif cat_type == "text":
        content = fields.get("content")
        if content is None:
            content = value
        if content is not None:
            row["content"] = text_to_html(str(content))
        row.setdefault("content", "")
    if fields.get("description") is not None and cat_type in ("progress", "checkbox", "keyValue"):
        row["description"] = fields["description"]
    if fields.get("earned_date") is not None:
        row["earned_date"] = fields["earned_date"] or None
    return row


@op(name="list_play_records", group="play_records", title="List play records", read_only=True, positional=["slug"])
async def list_play_records(
    client: IBClient,
    slug: Slug,
    collection_id: CollectionId = None,
    category: Annotated[str | None, Field(description="Name or id of one category. Left out: all of them.")] = None,
) -> dict:
    """List the play records of one copy: each category and its rows, numbered from 1."""
    found = await client.game_copy(slug, collection_id)
    stats_id = found.copy.get("gameplay_stats_id")
    stats = await _read_records(client, stats_id) if stats_id else {}
    chosen = (stats.get("categories") or []) if category is None else [_require_category(stats, category)]
    head = compact(
        {
            "game": game_line(found.game),
            "collection_id": found.copy.get("id"),
            "play_records_id": stats.get("id"),
            "shared_with_copies": _member_ids(stats.get("collection_games")),
        }
    )
    return {**head, "categories": [_summarize(c) for c in chosen]}


@op(
    name="set_play_record_category",
    group="play_records",
    title="Add or edit a play records category",
    idempotent=True,
    positional=["slug", "name"],
)
async def set_play_record_category(
    client: IBClient,
    slug: Slug,
    name: Annotated[str, Field(description="Name or id of a category to edit, or the name of a new one.")],
    collection_id: CollectionId = None,
    type: Annotated[
        str | None, Field(description="keyValue (default for a new one), checkbox, progress, table or text.")
    ] = None,
    columns: Annotated[Literal[1, 2] | None, Field(description="Layout columns, 1 or 2.")] = None,
    parent: Annotated[
        str | None, Field(description="New category only: name or id of the one to put it under.")
    ] = None,
    rename: Annotated[str | None, Field(description="New name for an existing category.")] = None,
    description_available: Annotated[bool | None, Field(description="Show a description on each row.")] = None,
    date_available: Annotated[bool | None, Field(description="Show a date on each row.")] = None,
    table_columns: Annotated[
        int | None, Field(description="New table only: number of columns (default 2).", ge=1, le=12)
    ] = None,
) -> dict:
    """Add a play records category to one copy, or edit one that matches name.
    The type of an existing category cannot change."""
    title = name.strip()
    if not title or (rename is not None and not rename.strip()):
        raise OpError("name_required", "A category needs a name.", hint="Pass a name that is not empty.",
                      failure="input")
    type_id = None
    if type is not None:
        type_id = normalize_play_record_type(type)
        if not type_id:
            raise unknown_value("type", type, PLAY_RECORD_TYPES)
    flags = {
        key: flag
        for key, flag in (("description_available", description_available), ("date_available", date_available))
        if flag is not None
    }
    async with client.write_lock():
        found = await client.game_copy(slug, collection_id)
        stats_id = found.copy.get("gameplay_stats_id")
        if not stats_id:
            made = (
                await client.api(
                    "POST",
                    f"/user_collections/{int(found.copy['id'])}/gameplay_stats",
                    action="create_play_records",
                )
            ).data
            stats_id = made.get("id") if isinstance(made, dict) else None
            if not stats_id:
                raise OpError(
                    "unexpected_reply",
                    "Infinite Backlog did not say which play records it created.",
                    hint="Check with list_play_records before you try again.",
                )
        stats = await _read_records(client, stats_id)
        base = f"/user_collection_gameplay_stats/{int(stats['id'])}/categories"
        existing = _find_category(stats, title)
        if existing:
            if type_id and type_id != existing.get("type"):
                raise OpError(
                    "type_change_not_supported",
                    f"This category is of type {existing.get('type')} and cannot be changed to {type_id}.",
                    hint="Leave type out, or add a new category with the type you want.",
                    failure="input",
                )
            body = {**existing, **flags, "columns": columns or existing.get("columns")}
            if rename is not None:
                body["name"] = rename.strip()
            body.pop("children", None)
            saved = await client.api("PUT", f"{base}/{int(existing['id'])}", body=body, action="update_category")
            return {"status": "updated", "category": _summarize(_stored(saved.data, body))}
        if rename is not None:
            _require_category(stats, title)
        parent_id = None
        siblings = stats.get("categories") or []
        if parent and parent.strip():
            above = _require_parent(stats, parent)
            parent_id = above["id"]
            siblings = above.get("children") or []
        body = _empty_category(title, type_id or "keyValue", columns or 1, len(siblings) + 1, parent_id)
        body.update(flags)
        if body["type"] == "text":
            body["data"] = [{"content": "", "order": 1}]
        if body["type"] == "table":
            body["data"] = [{"values": [""] * (table_columns or 2), "order": 1}]
        saved = await client.api("POST", base, body=body, action="add_category")
        return {
            "status": "created",
            "play_records_id": stats["id"],
            "category": _summarize(_stored(saved.data, body)),
        }


@op(
    name="set_play_record",
    group="play_records",
    title="Add or update a play record row",
    positional=["slug", "category"],
)
async def set_play_record(
    client: IBClient,
    slug: Slug,
    category: Annotated[str, Field(description="Name or id of the category.")],
    row: Annotated[int | None, Field(description="With action update: the row number from 1.", ge=1)] = None,
    name: Annotated[str | None, Field(description="Row name. Without row, update finds the row by it.")] = None,
    value: Annotated[str | None, Field(description="keyValue text, progress as 3/10, or table cells as a | b.")] = None,
    unlocked: Annotated[bool | None, Field(description="checkbox rows: ticked or not.")] = None,
    progress_earned: Annotated[
        float | None, Field(description="progress rows: how far you are.", allow_inf_nan=False)
    ] = None,
    progress_total: Annotated[
        float | None, Field(description="progress rows: the target.", allow_inf_nan=False)
    ] = None,
    description: Annotated[str | None, Field(description="Row description.")] = None,
    earned_date: Annotated[str | None, Field(description="YYYY-MM-DD. An empty string removes the date.")] = None,
    values: Annotated[list[str] | None, Field(description="table rows: one entry per column.")] = None,
    content: Annotated[str | None, Field(description="text categories: the note.")] = None,
    collection_id: CollectionId = None,
    action: Annotated[Literal["add", "update"], Field(description="add a new row or update one.")] = "add",
) -> dict:
    """Add a row to a play records category, or update one by row number or name. A text category holds one row."""
    fields = {
        "name": name,
        "value": value,
        "unlocked": unlocked,
        "progress_earned": progress_earned,
        "progress_total": progress_total,
        "description": description,
        "earned_date": earned_date,
        "values": values,
        "content": content,
    }
    # Without a row number, name only says which row is meant.
    if action == "update" and all(v is None for k, v in fields.items() if not (k == "name" and row is None)):
        raise nothing_to_change()
    async with client.write_lock():
        found = await client.game_copy(slug, collection_id)
        stats_id = found.copy.get("gameplay_stats_id")
        if not stats_id:
            raise OpError(
                "no_play_records",
                "This copy has no play records yet.",
                hint="Create a category first with set_play_record_category.",
                failure="not_found",
            )
        stats = await _read_records(client, stats_id)
        cat = _require_category(stats, category)
        data = [dict(r) for r in rows_of(cat.get("data"), "get_play_records")]
        kind = str(cat.get("type"))
        if action == "add":
            if kind == "text" and data:
                raise OpError(
                    "text_has_one_row",
                    "A text category holds one row, and this one has it.",
                    hint="Use action update with row 1.",
                    failure="input",
                )
            data.append(_row_for(kind, {"order": len(data) + 1}, fields))
            touched = len(data)
        else:
            touched = row
            if touched is None and name:
                touched = next(
                    (i for i, r in enumerate(data, 1) if str(r.get("name") or "").casefold() == name.casefold()), None
                )
            if not touched or touched > len(data):
                raise OpError(
                    "row_not_found",
                    "No such row in this category.",
                    hint="Use a row number or name from list_play_records.",
                    failure="not_found",
                    details={"rows": len(data)},
                )
            data[touched - 1] = _row_for(kind, data[touched - 1], fields)
        body = {**cat, "data": data}
        body.pop("children", None)
        saved = await client.api(
            "PUT",
            f"/user_collection_gameplay_stats/{int(stats['id'])}/categories/{int(cat['id'])}",
            body=body,
            action="set_play_record",
        )
        return {"row": touched, "category": _summarize(_stored(saved.data, body))}


@op(name="link_play_records", group="play_records", title="Copy or share play records", positional=["slug"])
async def link_play_records(
    client: IBClient,
    slug: Slug,
    from_collection_id: Annotated[int, Field(description="The copy that has the play records.")],
    to_collection_id: Annotated[int, Field(description="The other copy of the same game.")],
    action: Annotated[
        Literal["copy", "share", "unshare"], Field(description="copy duplicates, share links, unshare unlinks.")
    ],
) -> dict:
    """Copy play records to another copy of the same game, share them with it, or stop sharing.
    copy needs a target without any, and resets ticks and progress."""
    async with client.write_lock():
        game = await client.game(slug)
        copies = await client.copies(int(game["id"]))
        source = await client.pick_copy(copies, from_collection_id, clean_slug(slug))
        target = await client.pick_copy(copies, to_collection_id, clean_slug(slug))
        stats_id = source.get("gameplay_stats_id")
        if not stats_id:
            raise OpError(
                "no_play_records",
                "The source copy has no play records.",
                hint="Pick the copy that has them. list_play_records shows them for one copy.",
                failure="not_found",
            )
        theirs = target.get("gameplay_stats_id")
        if theirs and (action == "copy" or (action == "share" and str(theirs) != str(stats_id))):
            raise OpError(
                "target_has_play_records",
                "The target copy already has its own play records.",
                hint="Choose a target copy without play records.",
                failure="input",
            )
        if action == "unshare" and str(target["id"]) == str(source["id"]):
            raise OpError(
                "cannot_unshare_source",
                "The source copy always keeps its own play records.",
                hint="Pass the other copy as to_collection_id.",
                failure="input",
            )
        if action == "copy":
            made = await client.api(
                "POST",
                f"/user_collection_gameplay_stats/{int(stats_id)}/copy",
                body={"user_collection_id": int(target["id"])},
                action="copy_play_records",
            )
            new_id = made.data.get("id") if isinstance(made.data, dict) else None
            return compact({"status": "copied", "play_records_id": new_id})
        stats = await _read_records(client, stats_id)
        members = stats.get("collection_games")
        # The list is sent back whole, so a record without it cannot be changed safely.
        if not isinstance(members, list):
            raise unexpected_reply("share_play_records")
        key = str(target["id"])
        if action == "unshare":
            members = [m for m in members if _member_id(m) != key]
        elif not any(_member_id(m) == key for m in members):
            members = [*members, int(target["id"])]
        saved = await client.api(
            "PATCH",
            f"/user_collection_gameplay_stats/{int(stats_id)}",
            body={**stats, "collection_games": members},
            action="share_play_records",
        )
        now = saved.data.get("collection_games") if isinstance(saved.data, dict) else None
        return {
            "status": "shared" if action == "share" else "unshared",
            "play_records_id": int(stats_id),
            "shared_with": _member_ids(now if isinstance(now, list) else members),
        }
