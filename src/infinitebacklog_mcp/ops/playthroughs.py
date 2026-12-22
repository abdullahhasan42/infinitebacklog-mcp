"""Playthroughs and play sessions (the play log) of one copy, and the journal across games."""
from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import Field

from ..client import IBClient, rows_of
from ..config import PLAYTHROUGH_TYPES, SESSION_STATUSES
from ..normalize import normalize_playthrough_type, normalize_session_status, parse_minutes
from ..registry import OpError, op
from .common import CollectionId, Offset, Slug, compact, game_line, nothing_to_change, paged, unknown_value

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_SESSION_MINUTES = 1440

Playthrough = Annotated[str | None, Field(description="Id or name of the playthrough.")]


def _slim_session(s: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "date", "duration", "status", "content", "platform_id")
    return {k: s.get(k) for k in keys if s.get(k) not in (None, "")}


def _slim_playthrough(p: dict[str, Any]) -> dict[str, Any]:
    return compact(
        {
            "id": p.get("id"),
            "name": p.get("name"),
            "type": p.get("type"),
            "difficulty": p.get("difficulty"),
            "notes": p.get("notes"),
            "playtime_type": p.get("playtime_type"),
            "playtime_minutes": p.get("playtime"),
            "duration_minutes": p.get("duration"),
            "extra_minutes": p.get("playtime_offset"),
            "copies": p.get("collection_games"),
            "sessions": [_slim_session(s) for s in p.get("sessions") or [] if isinstance(s, dict)],
        }
    )


async def _playthroughs(client: IBClient, cid: int) -> list[dict[str, Any]]:
    found = await client.api("GET", f"/user_collections/{cid}/playthroughs", action="list_playthroughs")
    return rows_of(found.data, "list_playthroughs")


async def _saved_playthroughs(client: IBClient, cid: int) -> list[dict[str, Any]]:
    """The stored playthroughs. A copy with none shows an unsaved default, which is saved first."""
    found = await _playthroughs(client, cid)
    if not any(p.get("id") for p in found):
        await client.api("POST", f"/user_collections/{cid}/playthroughs/init", action="init_playthrough")
        found = await _playthroughs(client, cid)
    return [p for p in found if p.get("id")]


def _find(pts: list[dict[str, Any]], key: str) -> dict[str, Any] | None:
    key = (key or "").strip()
    if not key:
        saved = [p for p in pts if p.get("id")]
        return saved[0] if len(saved) == 1 else None
    for p in pts:
        if str(p.get("id")) == key:
            return p
    hits = [p for p in pts if str(p.get("name") or "").casefold() == key.casefold()]
    return hits[0] if len(hits) == 1 else None


def _require_playthrough(pts: list[dict[str, Any]], key: str | None) -> dict[str, Any]:
    found = _find(pts, key or "")
    if found is None:
        raise OpError(
            "playthrough_required",
            "It is not clear which playthrough is meant.",
            hint="Pass playthrough with an id, or a name that only one of them has.",
            failure="input",
            details={"playthroughs": [compact({k: p.get(k) for k in ("id", "name", "type")}) for p in pts]},
        )
    return found


@op(name="list_playthroughs", group="playthroughs", title="List playthroughs", read_only=True, positional=["slug"])
async def list_playthroughs(client: IBClient, slug: Slug, collection_id: CollectionId = None) -> dict:
    """List the playthroughs of one copy with their sessions. An unsaved default playthrough has no id."""
    found = await client.game_copy(slug, collection_id)
    pts = await _playthroughs(client, int(found.copy["id"]))
    return {
        "game": game_line(found.game),
        "collection_id": found.copy["id"],
        "playthroughs": [_slim_playthrough(p) for p in pts],
    }


@op(name="save_playthrough", group="playthroughs", title="Create or edit a playthrough", positional=["slug"])
async def save_playthrough(
    client: IBClient,
    slug: Slug,
    playthrough: Playthrough = None,
    create: Annotated[bool, Field(description="true adds a new playthrough instead of editing one.")] = False,
    name: Annotated[str | None, Field(description="Name of the playthrough.")] = None,
    type: Annotated[
        str | None,
        Field(description="firstPlaythrough, replay, speedrun, coop, competitive, challengeRun, etc."),
    ] = None,
    difficulty: Annotated[str | None, Field(description="Difficulty setting.")] = None,
    notes: Annotated[str | None, Field(description="Your notes.")] = None,
    playtime_type: Annotated[
        Literal["session", "playthrough"] | None,
        Field(description="session sums the sessions; playthrough uses hours and minutes."),
    ] = None,
    hours: Annotated[
        float | None, Field(description="Total set by hand: hours.", ge=0, allow_inf_nan=False)
    ] = None,
    minutes: Annotated[
        float | None, Field(description="Total set by hand: minutes.", ge=0, allow_inf_nan=False)
    ] = None,
    extra_hours: Annotated[
        float | None, Field(description="Time added on top of the sessions: hours.", ge=0, allow_inf_nan=False)
    ] = None,
    extra_minutes: Annotated[
        float | None, Field(description="Time added on top of the sessions: minutes.", ge=0, allow_inf_nan=False)
    ] = None,
    collection_id: CollectionId = None,
) -> dict:
    """Edit a playthrough of one copy, or add one with create. Pick it by id or name.
    Use log_session to record time you played."""
    fields: dict[str, Any] = {}
    if name is not None:
        fields["name"] = name.strip()
    if type is not None:
        kind = normalize_playthrough_type(type)
        if not kind:
            raise unknown_value("type", type, PLAYTHROUGH_TYPES)
        fields["type"] = kind
    if difficulty is not None:
        fields["difficulty"] = difficulty.strip()
    if notes is not None:
        fields["notes"] = notes
    if playtime_type is not None:
        fields["playtime_type"] = playtime_type
    total = parse_minutes(hours, minutes)
    if total is not None:
        fields["duration"] = total
        fields.setdefault("playtime_type", "playthrough")
    extra = parse_minutes(extra_hours, extra_minutes)
    if extra is not None:
        fields["playtime_offset"] = extra
    if not create and not fields:
        raise nothing_to_change()
    async with client.write_lock():
        found = await client.game_copy(slug, collection_id)
        cid = int(found.copy["id"])
        if create:
            body = {
                "bundle": None,
                "collection_games": [cid],
                "difficulty": None,
                "duration": 0,
                "name": "Playthrough",
                "notes": "",
                "playtime_type": "session",
                "sessions": [],
                "type": "firstPlaythrough",
                **fields,
            }
            made = await client.api(
                "POST", f"/user_collections/{cid}/playthroughs", body=body, action="add_playthrough"
            )
            stored = {**body, **made.data} if isinstance(made.data, dict) else body
            return {"status": "created", "playthrough": _slim_playthrough(stored)}
        target = _require_playthrough(await _saved_playthroughs(client, cid), playthrough)
        body = {**target, **fields}
        body.pop("sessions", None)
        saved = await client.api(
            "PUT",
            f"/user_collection_playthroughs/{int(target['id'])}",
            params={"user_collection_id": cid},
            body=body,
            action="edit_playthrough",
        )
        stored = {**body, **saved.data} if isinstance(saved.data, dict) else body
        return {"status": "updated", "changed": sorted(fields), "playthrough": _slim_playthrough(stored)}


@op(name="log_session", group="playthroughs", title="Log or edit a play session", positional=["slug", "date"])
async def log_session(
    client: IBClient,
    slug: Slug,
    date: Annotated[str | None, Field(description="Day played, YYYY-MM-DD. Needed for a new session.")] = None,
    hours: Annotated[float | None, Field(description="Hours played.", ge=0, allow_inf_nan=False)] = None,
    minutes: Annotated[float | None, Field(description="Minutes played.", ge=0, allow_inf_nan=False)] = None,
    status: Annotated[
        str | None,
        Field(description="start, playing (default), beaten, completed, shelved or dropped."),
    ] = None,
    notes: Annotated[str | None, Field(description="Notes for this session.")] = None,
    playthrough: Playthrough = None,
    session_id: Annotated[int | None, Field(description="Edit this session instead of adding one.")] = None,
    collection_id: CollectionId = None,
) -> dict:
    """Log a play session on one copy, at most 24 hours.
    With session_id, edit that session and keep what you leave out."""
    day = None if date is None else date.strip()
    if (day is None and session_id is None) or (day is not None and not DATE_RE.match(day)):
        raise OpError("invalid_date", "A session needs a day.", hint="Pass date as YYYY-MM-DD.", failure="input")
    state = None
    if status is not None:
        state = normalize_session_status(status)
        if not state:
            raise unknown_value("status", status, SESSION_STATUSES)
    duration = parse_minutes(hours, minutes)
    if duration is not None and duration > MAX_SESSION_MINUTES:
        raise OpError(
            "too_long",
            "A session is at most 24 hours (1440 minutes).",
            hint="Log the time as several sessions.",
            failure="input",
        )
    given = {"date": day, "duration": duration, "status": state, "content": notes}
    changes = {k: v for k, v in given.items() if v is not None}
    if session_id is not None and not changes:
        raise nothing_to_change()
    async with client.write_lock():
        found = await client.game_copy(slug, collection_id)
        cid = int(found.copy["id"])
        if session_id is not None:
            return await _edit_session(client, cid, session_id, playthrough, changes)
        target = _require_playthrough(await _saved_playthroughs(client, cid), playthrough)
        pid = int(target["id"])
        body = {
            "content": notes or "",
            "date": day,
            "dlc": None,
            "duration": duration or 0,
            "friends": [],
            "platform_id": found.copy.get("platform_id"),
            "season": None,
            "status": state or "playing",
            "stream": None,
            "update": None,
            "post_feed": False,
            "post_spoilers": False,
            "post_mature_content": False,
            "user_collection_playthrough_id": pid,
        }
        made = await client.api(
            "POST", f"/user_collection_playthroughs/{pid}/sessions", body=body, action="add_session"
        )
        stored = {**body, **made.data} if isinstance(made.data, dict) else body
        return {"status": "created", "playthrough": target.get("name"), "session": _slim_session(stored)}


async def _edit_session(
    client: IBClient, cid: int, session_id: int, playthrough: str | None, changes: dict[str, Any]
) -> dict[str, Any]:
    """Change only the given fields of a stored session. The caller holds the write lock."""
    saved = [p for p in await _playthroughs(client, cid) if p.get("id")]
    searched = saved if playthrough is None else [_require_playthrough(saved, playthrough)]
    for p in searched:
        for session in rows_of(p.get("sessions"), "list_playthroughs"):
            if str(session.get("id")) != str(session_id):
                continue
            body = {**session, **changes}
            reply = await client.api(
                "PUT",
                f"/user_collection_playthroughs/{int(p['id'])}/sessions/{int(session['id'])}",
                params={"user_collection_id": cid},
                body=body,
                action="edit_session",
            )
            stored = {**body, **reply.data} if isinstance(reply.data, dict) else body
            return {"status": "updated", "playthrough": p.get("name"), "session": _slim_session(stored)}
    raise OpError(
        "session_not_found",
        f"No session with the id {session_id} was found there.",
        hint="Use a session id from list_playthroughs.",
        failure="not_found",
        details={"session_id": session_id},
    )


def _journal_line(row: dict[str, Any]) -> dict[str, Any]:
    line = {k: row.get(k) for k in ("id", "date", "duration", "status", "content")}
    game = row.get("game")
    if isinstance(game, dict):
        line["game"] = {"name": game.get("name"), "slug": game.get("slug")}
    return compact(line)


@op(name="get_play_journal", group="playthroughs", title="Read your play journal", read_only=True)
async def get_play_journal(
    client: IBClient,
    limit: Annotated[int, Field(description="How many to return.", ge=1, le=100)] = 20,
    offset: Offset = 0,
) -> dict:
    """List your recent play sessions across all games, newest first. Durations are in minutes."""
    me = await client.user()
    found = await client.api(
        "GET",
        "/user_collection_playthrough_sessions",
        params={"user_id": me.id, "limit": limit, "offset": offset, "sort_field": "date", "sort_order": "desc"},
        action="journal",
    )
    rows = [_journal_line(r) for r in rows_of(found.data, "journal")]
    return paged("sessions", rows, total=found.total, limit=limit, offset=offset)
