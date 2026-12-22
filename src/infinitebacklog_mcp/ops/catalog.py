"""Catalog search, game details and achievements. Public reads: none of these needs a session."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Literal
from urllib.parse import quote

from pydantic import Field

from ..client import IBClient, rows_of, unexpected_reply
from ..config import ADDON_CATEGORIES, DLC_CATEGORIES, EDITION_CATEGORIES
from ..registry import OpError, op
from .common import Detail, Limit, Offset, Slug, compact, game_line, paged, part, platform_names

# service id -> per-user achievement list endpoint (what the copy editor's Achievements tab calls)
ACHIEVEMENT_LIST_PATHS = {
    1: "/user_steam_games/{ext}/achievements",
    5: "/user_gog_games/{ext}/achievements",
    12: "/user_psn_games/{ext}/trophies",
    18: "/user_xbox_games/{ext}/achievements",
    102: "/user_retro_achievement_games/{ext}/achievements",
}

ACHIEVEMENT_SERVICES = {
    1: "steam",
    5: "gog",
    12: "playstation",
    18: "xbox",
    101: "ffxiv",
    102: "retroAchievements",
    103: "battle.net",
}

_ACHIEVEMENT_KEYS = (
    "name", "description", "unlocked", "earned", "earned_date", "unlock_date", "rarity", "type", "grade"
)
_MINE = ("user_collection", "user_rating", "user_playtime", "user_wishlist")
_MAX_SEARCH_OFFSET = 5000

Query = Annotated[str, Field(description="Words from the game's title.")]
SearchLimit = Annotated[int, Field(description="How many to return.", ge=1, le=50)]
SearchOffset = Annotated[
    int, Field(description="How many to skip; use next_offset from the last reply.", ge=0, le=_MAX_SEARCH_OFFSET)
]
Include = Annotated[
    list[Literal["stats", "related"]] | None,
    Field(description="Extra sections: community stats, or DLC, editions and related games."),
]
AchievementSlug = Annotated[str | None, Field(description="Game slug. Leave out to list your synced games.")]
IncludeList = Annotated[bool, Field(description="Also list each achievement in every set.")]


async def section(
    client: IBClient,
    path: str,
    *,
    params: Mapping[str, Any] | None = None,
    auth: Literal["required", "optional"] = "required",
    action: str,
) -> Any:
    """Data that is passed on as the site sent it. Text in place of data is not an answer."""
    data = (await client.api("GET", path, params=params, auth=auth, action=action)).data
    if data is not None and not isinstance(data, (dict, list)):
        raise unexpected_reply(action)
    return data


@op(name="search_games", group="catalog", title="Search games", read_only=True, auth="optional", positional=["query"])
async def search_games(client: IBClient, query: Query, limit: SearchLimit = 10, offset: SearchOffset = 0) -> dict:
    """Search the Infinite Backlog catalog by title. Returns name, slug, year and kind. Use the slug with
    other operations: games that share a title get slugs such as hades--1."""
    text = query.strip()
    if not text:
        raise OpError("query_required", "No search words were given.", hint="Pass part of the title.",
                      failure="input")
    found = await client.api(
        "GET", "/games", params={"query": text, "limit": limit, "offset": offset}, auth="optional",
        action="search_games",
    )
    rows = [game_line(g) for g in rows_of(found.data, "search_games")]
    out = paged("games", rows, total=found.total, limit=limit, offset=offset)
    if out.get("next_offset", 0) > _MAX_SEARCH_OFFSET:
        del out["next_offset"]
    return out


@op(name="get_game", group="catalog", title="Game details", read_only=True, auth="optional", positional=["slug"])
async def get_game(client: IBClient, slug: Slug, include: Include = None, detail: Detail = "concise") -> dict:
    """Details of one game: summary, platforms, makers, scores and playtime, plus your own records when
    signed in. include adds community stats or related games. detail=full adds storyline and genres."""
    game = await client.game(slug, full=True)
    game_id = int(game["id"])
    names = await platform_names(client)
    out: dict[str, Any] = {
        **game_line(game),
        "summary": game.get("summary"),
        "platforms": [_platform(p, names) for p in game.get("platforms") or []],
        "developers": _company_names(game.get("developers")),
        "publishers": _company_names(game.get("publishers")),
        "ib_rating": game.get("rating_ib"),
        "ib_rating_count": game.get("rating_count_ib"),
        "critic_rating": game.get("aggregated_rating"),
        "playtime_minutes": game.get("playtime"),
        "mine": {k: game.get(k) for k in _MINE if game.get(k) not in (None, {}, [])},
    }
    if detail == "full":
        for key in ("storyline", "genres", "version_parent", "parent_game"):
            out[key] = game.get(key)
    out = compact(out)
    wanted = include or []
    if "stats" in wanted:
        out["stats"] = {
            "collection": await part(section(client, "/user_collections/statistics", params={"game_id": game_id},
                                             auth="optional", action="statistics")),
            "ratings": await part(section(client, f"/games/{game_id}/ratings", auth="optional", action="ratings")),
        }
    if "related" in wanted:
        out["related"] = _grouped(await client.related_games(game_id), game_id)
    return out


def _platform(value: Any, names: dict[int, str]) -> str:
    return names.get(int(value), str(value)) if str(value).isdigit() else str(value)


def _company_names(rows: Any) -> list[Any]:
    return [r.get("name") for r in rows or [] if isinstance(r, dict)]


def _grouped(games: list[dict], game_id: int) -> dict[str, list[dict]]:
    """The way the collection editor groups them: dlc, addons, editions and the rest."""
    groups: dict[str, list[dict]] = {"dlc": [], "addons": [], "editions": [], "other": []}
    for item in games:
        if item.get("id") == game_id:
            continue
        category = item.get("category")
        if category in DLC_CATEGORIES:
            key = "dlc"
        elif category in ADDON_CATEGORIES:
            key = "addons"
        elif category in EDITION_CATEGORIES:
            key = "editions"
        else:
            key = "other"
        groups[key].append(game_line(item))
    return groups


@op(name="list_achievements", group="catalog", title="Achievements and trophies", read_only=True, auth="optional")
async def list_achievements(
    client: IBClient,
    slug: AchievementSlug = None,
    include_list: IncludeList = False,
    limit: Limit = 30,
    offset: Offset = 0,
) -> dict:
    """Achievement sets of a game, with your earned count when signed in. include_list adds the
    achievements in each set, paged by limit and offset. Without a slug: your synced games."""
    if not (slug or "").strip():
        return await _synced_games(client, limit, offset)
    game = await client.game(slug)
    user_id = await _signed_in_user_id(client)
    params: dict[str, Any] = {"game_id": int(game["id"])}
    if user_id:
        params["user_id"] = user_id
    found = await client.api("GET", "/accomplishment_games", params=params, auth="optional",
                             action="accomplishment_games")
    sets = []
    for item in rows_of(found.data, "accomplishment_games"):
        entry = compact({
            "id": item.get("id"),
            "service": ACHIEVEMENT_SERVICES.get(item.get("service"), item.get("service")),
            "name": item.get("name"),
            "platform_ids": item.get("platforms"),
            "total": item.get("total_accomplishments"),
            "earned": item.get("earned_accomplishments"),
            "progress": item.get("progress"),
            "trophies": {k: item.get(k) for k in ("platinum", "gold", "silver", "bronze")},
        })
        path = ACHIEVEMENT_LIST_PATHS.get(item.get("service"))
        if include_list and path and item.get("external_id"):
            url = path.format(ext=quote(str(item["external_id"]), safe=""))
            listed = await part(_achievements(client, url, user_id))
            if isinstance(listed, list):
                entry["achievements"] = listed[offset:offset + limit]
                if offset + limit < len(listed):
                    entry["next_offset"] = offset + limit
            else:
                entry["achievements"] = listed
        sets.append(entry)
    out: dict[str, Any] = {"game": game_line(game), "signed_in": bool(user_id), "sets": sets}
    if not any(s.get("earned") is not None for s in sets):
        out["hint"] = (
            "No synced progress. Link Steam, PlayStation, Xbox, GOG or RetroAchievements in your "
            "Infinite Backlog settings to sync it."
        )
    return out


async def _synced_games(client: IBClient, limit: int, offset: int) -> dict:
    me = await client.user()
    found = await client.api(
        "GET", "/user_accomplishment_games", params={"user_id": me.id, "limit": limit, "offset": offset},
        action="user_accomplishment_games",
    )
    rows = compact(rows_of(found.data, "user_accomplishment_games"))
    out = paged("games", rows, total=found.total, limit=limit, offset=offset)
    out["sync_status"] = await part(section(client, "/user_accomplishment_games/status", params={"user_id": me.id},
                                            action="sync_status"))
    return out


async def _signed_in_user_id(client: IBClient) -> int | None:
    """Your id when a session is stored. Never asks anyone to sign in."""
    try:
        if not client.signed_in():
            return None
    except OpError as error:
        if error.code != "keyring_unavailable":
            raise
        return None
    return (await client.user()).id


async def _achievements(client: IBClient, path: str, user_id: int | None) -> list[dict]:
    data = (
        await client.api("GET", path, params={"user_id": user_id} if user_id else None, auth="optional",
                         action="achievement_list")
    ).data
    if data is None or data == []:
        return []
    if not isinstance(data, dict):
        raise unexpected_reply("achievement_list")
    rows = data.get("achievements") or data.get("trophies")
    if rows is None:
        rows = [t for group in data.get("trophy_groups") or [] for t in group.get("trophies") or []]
    if not isinstance(rows, list):
        raise unexpected_reply("achievement_list")
    return [
        {k: a.get(k) for k in _ACHIEVEMENT_KEYS if a.get(k) not in (None, "")}
        for a in rows
        if isinstance(a, dict)
    ]
