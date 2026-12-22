"""Backups of what delete_item removes, and putting it back.

A backup holds the records as the site returned them. A restore only adds private things, so it
does not ask first, and it never saves over something that is there now.
"""
from __future__ import annotations

import json
import os
import re
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .client import IBClient, rows_of, unexpected_reply
from .ops.collection import new_row
from .ops.lists import list_body, ranked_games
from .ops.play_records import _find_category, _member_id, _member_ids, _read_records, _walk
from .ops.playthroughs import _playthroughs
from .ops.reviews import _SUB_SCORES, RATING_KEYS, _my_review, my_rating
from .ops.tags import all_tags
from .ops.wishlist import _wish_row
from .registry import OpError
from .store import config_dir

ID_RE = re.compile(r"[0-9]{8}-[0-9]{6}-[a-z]+(?:_[a-z]+)*-[0-9a-f]{4}")
# The site makes these itself, so a new record is sent without them.
SITE_FIELDS = ("id", "user_id", "created_at", "updated_at")
# These point at the old copy's own records, so the new copy keeps what it was given.
_NEW_ROW_FIELDS = (*SITE_FIELDS, "gameplay_stats_id", "playthrough_id")


@dataclass(frozen=True)
class Backup:
    id: str
    kind: str
    title: str
    saved_at: str
    user_id: int
    data: dict
    restored: dict | None
    error: str = ""  # set by listing() for a file that cannot be read


def _root() -> Path:
    return config_dir() / "backups"


def _path(backup_id: str) -> Path:
    return _root() / f"{backup_id[:4]}-{backup_id[4:6]}-{backup_id[6:8]}" / f"{backup_id}.json"


def _read(path: Path) -> bytes:
    return path.read_bytes()


def _write(path: Path, record: Mapping[str, Any]) -> None:
    """Write beside the file, move into place, then read it back."""
    payload = json.dumps(record, ensure_ascii=True, indent=2).encode()
    draft = path.with_name(f"{path.stem}.{os.getpid()}.tmp")
    with open(draft, "wb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(draft, path)
    if _read(path) != payload:
        raise OSError("the file differs from what was written")


def save(kind: str, title: str, user_id: int, data: dict) -> Backup:
    now = datetime.now().astimezone()
    try:
        while True:
            backup_id = f"{now:%Y%m%d-%H%M%S}-{kind}-{secrets.token_hex(2)}"
            path = _path(backup_id)
            if not path.exists():
                break
        found = Backup(backup_id, kind, title, now.isoformat(timespec="seconds"), user_id, data, None)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = asdict(found)
        del record["error"]
        _write(path, record)
    except (OSError, TypeError, ValueError):
        raise OpError(
            "backup_failed",
            "The backup could not be saved, so nothing was deleted.",
            hint="Check that your Infinite Backlog config folder can be written to, then try again.",
        ) from None
    return found


def _parse(path: Path) -> Backup:
    """Raises OSError or ValueError for a file that is not a whole backup."""
    record = json.loads(_read(path).decode("utf-8"))
    if not (
        isinstance(record, dict)
        and record.get("id") == path.stem
        and ID_RE.fullmatch(path.stem)
        and isinstance(record.get("kind"), str)
        and record["kind"] in _RESTORERS
        and isinstance(record.get("data"), dict)
        and isinstance(record.get("user_id"), int)
    ):
        raise ValueError("not a backup")
    restored = record.get("restored")
    return Backup(
        record["id"],
        record["kind"],
        str(record.get("title") or ""),
        str(record.get("saved_at") or ""),
        record["user_id"],
        record["data"],
        restored if isinstance(restored, dict) else None,
    )


def listing(limit: int = 50) -> list[Backup]:
    """The newest backups first."""
    paths = sorted(_root().glob("*/*.json"), key=lambda p: (p.stem[:15], p.stat().st_mtime_ns), reverse=True)
    out = []
    for path in paths[: max(limit, 0)]:
        try:
            out.append(_parse(path))
        except (OSError, ValueError):
            out.append(Backup(path.stem, "", "", "", 0, {}, None, "This backup file cannot be read."))
    return out


def load(backup_id: str) -> Backup:
    missing = OpError(
        "backup_not_found",
        "There is no backup with that id.",
        hint="Run ibl backups to see the ids.",
        failure="not_found",
    )
    # The pattern leaves no room for a slash or a dot, so an id can never name another file.
    if not ID_RE.fullmatch(backup_id or ""):
        raise missing
    path = _path(backup_id)
    if not path.is_file():
        raise missing
    try:
        return _parse(path)
    except (OSError, ValueError):
        raise OpError(
            "backup_unreadable",
            "That backup file cannot be read.",
            hint=f"Look at the file {path}.",
        ) from None


async def saved_playthroughs(client: IBClient, copy_id: int) -> list[dict]:
    """The stored playthroughs of one copy, with their sessions. Nothing is created."""
    found = [p for p in await _playthroughs(client, copy_id) if p.get("id")]
    for playthrough in found:
        rows_of(playthrough.get("sessions"), "list_playthroughs")
    return found


# --- restoring ----------------------------------------------------------------


@dataclass
class _Run:
    client: IBClient
    user_id: int
    data: dict
    anyway: bool
    todo: list[str] = field(default_factory=list)
    created: list[dict] = field(default_factory=list)
    not_restored: list[str] = field(default_factory=list)
    note: str = ""

    def made(self, what: str, new_id: Any = None) -> None:
        self.created.append({"what": what} if new_id is None else {"what": what, "id": new_id})

    def done(self, step: str) -> None:
        self.todo.remove(step)

    async def post(self, path: str, body: Any, what: str, *, needs_id: bool = True) -> dict:
        reply = (await self.client.api("POST", path, body=body, action="restore")).data
        record = reply if isinstance(reply, dict) else {}
        # Noted before the id is checked: the site has accepted it either way.
        self.made(what, record.get("id"))
        if needs_id and not str(record.get("id") or "").isdigit():
            raise unexpected_reply("restore")
        return record


def _without(record: Mapping[str, Any], *keys: str) -> dict[str, Any]:
    return {k: v for k, v in record.items() if k not in (*SITE_FIELDS, *keys)}


def _exists(what: str, hint: str = "Delete it first if you want the old one back.") -> OpError:
    return OpError("already_exists", f"{what}, so nothing was restored.", hint=hint, failure="input")


def _parent_missing(what: str, **details: Any) -> OpError:
    return OpError(
        "parent_missing",
        f"{what} is gone, so there is nowhere to put this back.",
        hint="Restore that first, if you have a backup of it.",
        failure="not_found",
        details=details,
    )


async def _copy_of(run: _Run) -> dict:
    """The copy this belonged to, as it is now."""
    wanted = run.data["collection_id"]
    for row in await run.client.copies(int(run.data["game"]["id"])):
        if str(row.get("id")) == str(wanted):
            return row
    raise _parent_missing(f"Your copy of {run.data['game'].get('name')} (collection_id {wanted})",
                          collection_id=wanted)


async def _new_records(run: _Run, copy_id: int) -> int:
    record = await run.post(f"/user_collections/{int(copy_id)}/gameplay_stats", None, "play records")
    return int(record["id"])


async def _add_category(run: _Run, stats_id: int, category: dict, parent_id: Any) -> None:
    """The category, then its rows, then the categories under it."""
    step = f"play records category {category.get('name')}"
    body = {**_without(category, "children"), "parent_id": parent_id}
    rows = category.get("data") or []
    # The site makes a new text or table category with one empty row.
    body["data"] = []
    if category.get("type") == "text":
        body["data"] = [{"content": "", "order": 1}]
    if category.get("type") == "table":
        width = len((rows[0].get("values") or []) if rows else []) or 2
        body["data"] = [{"values": [""] * width, "order": 1}]
    base = f"/user_collection_gameplay_stats/{int(stats_id)}/categories"
    made = await run.post(base, body, step)
    if rows:
        full = {**body, **made, "data": rows, "parent_id": parent_id}
        full.pop("children", None)
        await run.client.api("PUT", f"{base}/{int(made['id'])}", body=full, action="restore")
    run.done(step)
    for child in category.get("children") or []:
        await _add_category(run, stats_id, child, made["id"])


async def _add_session(run: _Run, playthrough_id: int, session: dict) -> None:
    step = f"session of {session.get('date')}"
    body = {**_without(session), "user_collection_playthrough_id": int(playthrough_id), "post_feed": False}
    await run.post(f"/user_collection_playthroughs/{int(playthrough_id)}/sessions", body, step, needs_id=False)
    run.done(step)


async def _add_playthrough(run: _Run, copy_id: int, playthrough: dict) -> None:
    step = f"playthrough {playthrough.get('name')}"
    body = {**_without(playthrough), "collection_games": [int(copy_id)], "sessions": []}
    made = await run.post(f"/user_collections/{int(copy_id)}/playthroughs", body, step)
    run.done(step)
    for session in playthrough.get("sessions") or []:
        await _add_session(run, made["id"], session)


def _playthrough_steps(playthrough: dict) -> list[str]:
    return [f"playthrough {playthrough.get('name')}",
            *[f"session of {s.get('date')}" for s in playthrough.get("sessions") or []]]


async def _restore_copy(run: _Run) -> None:
    client, data = run.client, run.data
    old, game_id = data["copy"], int(data["game"]["id"])
    old_id = str(old.get("id"))
    copies = await client.copies(game_id)
    if not run.anyway and any(c.get("platform_id") == old.get("platform_id") for c in copies):
        raise _exists("You have a copy of this game on this platform",
                      "Pass --anyway to add the old one as a second copy.")

    tags = []
    if old.get("tags"):
        library = {str(t.get("id")) for t in await all_tags(client, run.user_id)}
        for tag in old["tags"]:
            if str(tag.get("id")) in library:
                tags.append(tag)
            else:
                run.not_restored.append(f"tag {tag.get('name')}: it no longer exists")

    # A playthrough shared with another copy may still be there. Making it again would double it.
    playthroughs = []
    others: dict[str, list[dict]] = {}
    for playthrough in data.get("playthroughs") or []:
        kept = False
        for member in (str(m) for m in _member_ids(playthrough.get("collection_games"))):
            if member == old_id or not any(str(c.get("id")) == member for c in copies):
                continue
            if member not in others:
                others[member] = await saved_playthroughs(client, int(member))
            kept = kept or any(str(p.get("id")) == str(playthrough.get("id")) for p in others[member])
        if kept:
            run.not_restored.append(
                f"playthrough {playthrough.get('name')}: another copy shares it and still has it"
            )
        else:
            playthroughs.append(playthrough)

    records = data.get("play_records")
    holder = None
    if records:
        holder = next((c for c in copies if str(c.get("gameplay_stats_id")) == str(records.get("id"))), None)
    categories = (records or {}).get("categories") or []
    run.todo = ["the copy", "the details of the copy"]
    for playthrough in playthroughs:
        run.todo += _playthrough_steps(playthrough)
    if records:
        run.todo.append("play records")
        if holder is None:
            run.todo += [f"play records category {c.get('name')}" for c in _walk(categories)]

    plain = new_row(game_id, old.get("platform_id"), digital=not old.get("physical"),
                    status=old.get("status") or "unplayed")
    saved = await client.save_copies([plain])
    new = saved[0] if isinstance(saved, list) and saved and isinstance(saved[0], dict) else {}
    run.made("copy", new.get("id"))
    if not str(new.get("id") or "").isdigit():
        raise unexpected_reply("restore")
    run.done("the copy")

    row = {k: v for k, v in old.items() if k not in _NEW_ROW_FIELDS}
    row.update({k: new[k] for k in _NEW_ROW_FIELDS if k in new})
    row["tags"] = tags
    await client.save_copies([row])
    run.done("the details of the copy")

    for playthrough in playthroughs:
        await _add_playthrough(run, new["id"], playthrough)

    if not records:
        return
    if holder is None:
        stats_id = await _new_records(run, new["id"])
        run.done("play records")
        for category in categories:
            await _add_category(run, stats_id, category, None)
        return
    stats = await _read_records(client, records["id"])
    members = stats.get("collection_games")
    if not isinstance(members, list):
        raise unexpected_reply("restore")
    if not any(_member_id(m) == str(new["id"]) for m in members):
        members = [*members, int(new["id"])]
    await client.api("PATCH", f"/user_collection_gameplay_stats/{int(records['id'])}",
                     body={**stats, "collection_games": members}, action="restore")
    run.done("play records")


async def _restore_content(run: _Run) -> None:
    row = await _copy_of(run)
    entry = run.data["entry"]
    additions = row.get("additions") or []
    if any(str(a.get("game_id")) == str(entry.get("game_id")) for a in additions if isinstance(a, dict)):
        raise _exists("That content is on the copy", "Nothing needs to be done.")
    await run.client.save_copies([{**row, "additions": [*additions, entry]}])


async def _restore_rating(run: _Run) -> None:
    game_id = int(run.data["game"]["id"])
    if await my_rating(run.client, run.user_id, game_id) is not None:
        raise _exists("You have a rating for this game")
    old = run.data["rating"]
    body = {"game_id": game_id, **{k: old.get(k) for k in RATING_KEYS if k != "id"}}
    await run.post("/ratings", body, "rating", needs_id=False)


async def _restore_review(run: _Run) -> None:
    me = await run.client.user()
    if await _my_review(run.client, me.username, run.data["game"]["slug"]) is not None:
        raise _exists("You have a review of this game")
    old = run.data["review"]
    keys = (*_SUB_SCORES, "edition_id", "platform_id", "title", "content", "language", "acquisition",
            "completion", "playtime", "score", "spoilers", "mature_content")
    body = {k: old.get(k) for k in keys}
    body.update(
        {
            "game_id": int(run.data["game"]["id"]),
            "pros": old.get("pros") or [],
            "cons": old.get("cons") or [],
            "images": old.get("images") or [],
            "published": False,
            "post_feed": False,
        }
    )
    await run.post("/reviews/", body, "review", needs_id=False)
    if old.get("published"):
        run.note = "The review was public before. It is back as a draft, so publish it again if you want that."


async def _records_of(run: _Run) -> dict | None:
    """The play records of the copy this belonged to, or None when it has none now."""
    row = await _copy_of(run)
    stats_id = row.get("gameplay_stats_id")
    return await _read_records(run.client, stats_id) if stats_id else None


def _same_category(stats: dict, category_id: Any, name: Any) -> dict | None:
    """By id, or by name when the category was made again since."""
    found = next((c for c in _walk(stats.get("categories") or []) if str(c.get("id")) == str(category_id)), None)
    return found or (_find_category(stats, str(name)) if name else None)


def _unordered(rows: list[dict]) -> list[dict]:
    return [{k: v for k, v in row.items() if k != "order"} for row in rows]


async def _restore_row(run: _Run) -> None:
    old = run.data["category"]
    stats = await _records_of(run)
    category = None if stats is None else _same_category(stats, old.get("id"), old.get("name"))
    if category is None or category.get("type") != old.get("type"):
        raise _parent_missing(f"The play records category {old.get('name')}", category=old.get("name"))
    rows = [dict(r) for r in rows_of(category.get("data"), "restore")]
    if _unordered(rows) == _unordered(old.get("data") or []):
        raise _exists("The row is still in the category", "Nothing needs to be done.")
    if category.get("type") == "text" and rows:
        raise _exists("This text category has a note now, and it holds only one")
    rows.insert(min(int(run.data["row_number"]) - 1, len(rows)), dict(run.data["row"]))
    body = {**category, "data": [{**r, "order": i} for i, r in enumerate(rows, start=1)]}
    body.pop("children", None)
    path = f"/user_collection_gameplay_stats/{int(stats['id'])}/categories/{int(category['id'])}"
    await run.client.api("PUT", path, body=body, action="restore")


async def _restore_category(run: _Run) -> None:
    old = run.data["category"]
    stats = await _records_of(run)
    parent_id = None
    have = []
    if stats is not None:
        have = stats.get("categories") or []
        if old.get("parent_id"):
            parent = _same_category(stats, old["parent_id"], run.data.get("parent_name"))
            if parent is None:
                raise _parent_missing(f"The category {run.data.get('parent_name')} above it",
                                      category=run.data.get("parent_name"))
            parent_id = parent["id"]
            have = parent.get("children") or []
    elif old.get("parent_id"):
        raise _parent_missing(f"The category {run.data.get('parent_name')} above it",
                              category=run.data.get("parent_name"))
    name = str(old.get("name") or "").casefold()
    if any(str(c.get("id")) == str(old.get("id")) or str(c.get("name") or "").casefold() == name for c in have):
        raise _exists("There is a category with this name")
    run.todo = [f"play records category {c.get('name')}" for c in _walk([old])]
    stats_id = stats["id"] if stats is not None else await _new_records(run, run.data["collection_id"])
    await _add_category(run, stats_id, old, parent_id)


async def _restore_playthrough(run: _Run) -> None:
    row = await _copy_of(run)
    old = run.data["playthrough"]
    if any(str(p.get("id")) == str(old.get("id")) for p in await saved_playthroughs(run.client, int(row["id"]))):
        raise _exists("That playthrough is there", "Nothing needs to be done.")
    run.todo = _playthrough_steps(old)
    await _add_playthrough(run, row["id"], old)


async def _restore_session(run: _Run) -> None:
    row = await _copy_of(run)
    old, parent = run.data["session"], run.data["playthrough"]
    found = next(
        (p for p in await saved_playthroughs(run.client, int(row["id"])) if str(p.get("id")) == str(parent["id"])),
        None,
    )
    if found is None:
        raise _parent_missing(f"The playthrough {parent.get('name')}", playthrough=parent.get("name"))
    if any(str(s.get("id")) == str(old.get("id")) for s in found.get("sessions") or []):
        raise _exists("That session is there", "Nothing needs to be done.")
    run.todo = [f"session of {old.get('date')}"]
    await _add_session(run, found["id"], old)


async def _restore_tag(run: _Run) -> None:
    old = run.data["tag"]
    name = str(old.get("name") or "").casefold()
    if any(str(t.get("name") or "").casefold() == name for t in await all_tags(run.client, run.user_id)):
        raise _exists(f"You have a tag called {old.get('name')}")
    body = {k: old.get(k) for k in ("name", "description", "color")}
    await run.post("/user_collection_tags", body, "tag", needs_id=False)
    run.note = "The tag is back in your tag list. It is not put back on any game."


async def _restore_wishlist(run: _Run) -> None:
    game_id = int(run.data["game"]["id"])
    if await _wish_row(run.client, run.user_id, game_id) is not None:
        raise _exists("This game is on your wishlist")
    old = run.data["entry"]
    run.todo = ["wishlist entry", "the note and pre-order flag"]
    await run.post("/user_wishlists", {"game_id": game_id}, "wishlist entry", needs_id=False)
    run.done("wishlist entry")
    row = await _wish_row(run.client, run.user_id, game_id)
    if row is None:
        raise unexpected_reply("restore")
    body = {**row, "notes": old.get("notes"), "preorder": old.get("preorder")}
    await run.client.api("PUT", f"/user_wishlists/{int(row['id'])}", body=body, action="restore")
    run.done("the note and pre-order flag")
    if old.get("favourite"):
        run.not_restored.append("the favourite mark")


async def _restore_list(run: _Run) -> None:
    old = run.data["list"]
    there = await run.client.api("GET", f"/lists/{int(old['id'])}", missing_ok=True, action="restore")
    if there.data:
        raise _exists("That list is there", "Nothing needs to be done.")
    body = list_body(old.get("title"), old.get("description") or "", old.get("games") or [])
    body.update({k: old[k] for k in body if k in old})
    body.update({"games": ranked_games(old.get("games") or []), "published": False, "post_feed": False})
    await run.post("/lists", body, "list", needs_id=False)
    if old.get("published"):
        run.note = "The list was public before. It is back as a draft, so publish it again if you want that."


_RESTORERS: dict[str, Callable[[_Run], Awaitable[None]]] = {
    "copy": _restore_copy,
    "content": _restore_content,
    "rating": _restore_rating,
    "review": _restore_review,
    "play_record_row": _restore_row,
    "play_record_category": _restore_category,
    "playthrough": _restore_playthrough,
    "session": _restore_session,
    "tag": _restore_tag,
    "wishlist": _restore_wishlist,
    "list": _restore_list,
}


def _mark(found: Backup, restored: dict) -> bool:
    record = asdict(found)
    del record["error"]
    record["restored"] = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), **restored}
    try:
        _write(_path(found.id), record)
    except OSError:
        return False
    return True


async def restore(client: IBClient, backup_id: str, *, anyway: bool = False) -> dict:
    """Put back what one backup holds."""
    found = load(backup_id)
    me = await client.user()
    if found.user_id != me.id:
        raise OpError(
            "other_account",
            "This backup was made while another account was signed in.",
            hint="Sign in to that account with ibl login, then try again.",
            failure="input",
        )
    async with client.write_lock():
        # Read again: another process may have restored it while we waited.
        found = load(backup_id)
        if found.restored is not None and not anyway:
            complete = found.restored.get("complete")
            raise OpError(
                "already_restored",
                "This backup was restored before." if complete else "This backup was partly restored before.",
                hint="Look at what is there now. Pass --anyway to restore it again.",
                failure="input",
                details={k: v for k, v in found.restored.items() if k != "complete"},
            )
        run = _Run(client, me.id, found.data, anyway)
        try:
            await _RESTORERS[found.kind](run)
        except Exception as error:
            if not run.created:
                raise
            reason = error.message if isinstance(error, OpError) else f"Unexpected {type(error).__name__}."
            _mark(found, {"complete": False, "created": run.created, "missing": run.todo, "reason": reason})
            raise OpError(
                "restore_incomplete",
                "Only part of it was restored.",
                hint=f"Delete what was made with delete_item, then run ibl restore {found.id} --anyway.",
                details={"created": run.created, "missing": run.todo, "reason": reason},
            ) from None
        marked = _mark(found, {"complete": True, "created": run.created})
    out: dict[str, Any] = {"restored": found.kind, "title": found.title, "backup": found.id}
    if run.created:
        out["created"] = run.created
    if run.not_restored:
        out["not_restored"] = run.not_restored
    notes = [run.note] if run.note else []
    if not marked:
        notes.append("The backup file could not be marked as restored.")
    if notes:
        out["note"] = " ".join(notes)
    return out
