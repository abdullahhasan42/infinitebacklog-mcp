"""Your collection: copies, progress, details, acquisition and attached DLC."""
from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import Field

from ..client import GameCopy, IBClient, clean_slug, pick_row, rows_of, unexpected_reply
from ..config import (
    ACQUISITION_NAMES,
    ADDON_CATEGORIES,
    COMPLETION_NAMES,
    DIGITAL_STORE_NAMES,
    DLC_CATEGORIES,
    OWNERSHIP_NAMES,
    STATUS_NAMES,
)
from ..names import _names_match
from ..normalize import (
    normalize_acquisition,
    normalize_completion,
    normalize_digital_store,
    normalize_ownership,
    normalize_status,
    parse_minutes,
    resolve_platform,
)
from ..registry import OpError, op
from .common import (
    CollectionId,
    Detail,
    Limit,
    Offset,
    Slug,
    compact,
    copy_view,
    game_line,
    nothing_to_change,
    paged,
    part,
    platform_names,
    unknown_value,
    update_copy,
)
from .reviews import my_rating, rating_view

CONDITIONS = ("cib", "incomplete", "loose", "sealed")
PART_CONDITIONS = ("mint", "good", "acceptable", "poor", "missing", "na")
STATES = ("new", "used")
REGIONS = ("pal", "ntsc-u", "ntsc-j", "ntsc-c", "australia", "brazil", "asia", "korea", "other")
REGION_ALIASES = {
    "eu": "pal", "europe": "pal", "uk": "pal", "pal": "pal",
    "us": "ntsc-u", "usa": "ntsc-u", "na": "ntsc-u", "north america": "ntsc-u", "ntsc": "ntsc-u", "ntsc-u": "ntsc-u",
    "jp": "ntsc-j", "japan": "ntsc-j", "ntsc-j": "ntsc-j",
    "cn": "ntsc-c", "china": "ntsc-c", "ntsc-c": "ntsc-c",
    "au": "australia", "australia": "australia",
    "br": "brazil", "brazil": "brazil",
    "asia": "asia", "kr": "korea", "korea": "korea", "other": "other",
}
ZERO_DECIMAL_CURRENCIES = ("JPY", "VND", "KRW", "CLP")
DATE_RE = re.compile(r"^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?$")
_ATTACHABLE = DLC_CATEGORIES | ADDON_CATEGORIES
_REVIEW_KEYS = ("id", "title", "published", "language", "completion", "spoilers", "updated_at")
_PLAYTHROUGH_KEYS = ("id", "name", "type", "playtime", "difficulty")


def _text(description: str) -> Any:
    return Field(description=description)


def _number(description: str) -> Any:
    return Field(description=description, ge=0, allow_inf_nan=False)


Status = Annotated[str | None, _text("unplayed, playing, played or noStatus.")]
NewStatus = Annotated[str, _text("unplayed, playing, played or noStatus.")]
Search = Annotated[str | None, _text("Only games whose title contains this.")]
Sort = Annotated[str, _text("Field the site sorts by.")]
Order = Annotated[Literal["asc", "desc"], _text("Sort direction.")]
Content = Annotated[list[Literal["content"]] | None, _text("content adds the DLC and add-ons not attached yet.")]
Platform = Annotated[str | None, _text("Platform name. Needed when the game is on several.")]
Digital = Annotated[bool, _text("true for a digital copy, false for a physical one.")]
AllowDuplicate = Annotated[bool, _text("Add a second copy even if you have one on this platform.")]

Completion = Annotated[str | None, _text("notStarted, unfinished, beaten, completed, continuous, dropped or noStatus.")]
Progress = Annotated[int | None, Field(description="Progress bar, 0 to 100.", ge=0, le=100)]
Notes = Annotated[str | None, _text("Your notes on this copy. Empty text removes them.")]
Hours = Annotated[float | None, _number("Total hours played. Added to minutes.")]
Minutes = Annotated[float | None, _number("Total minutes played. Added to hours.")]
TimesCompleted = Annotated[int | None, Field(description="How many playthroughs you finished.", ge=0)]
CompletionDate = Annotated[str | None, _text("YYYY, YYYY-MM or YYYY-MM-DD.")]
PlaytimeType = Annotated[
    Literal["manual", "playthrough", "synced"] | None, _text("Where playtime comes from. New hours default to manual.")
]
ProgressClear = Annotated[
    list[Literal["notes", "progress", "playtime", "times_completed", "completion_date"]] | None,
    _text("Fields to empty."),
]

NewPlatform = Annotated[str | None, _text("Move the copy to this platform.")]
Ownership = Annotated[str | None, _text("owned, household, subscription, borrowed, rented, lentOut and so on.")]
MaybeDigital = Annotated[bool | None, _text("true for a digital copy, false for a physical one.")]
Region = Annotated[str | None, _text("pal, ntsc-u, ntsc-j, ntsc-c, australia, brazil, asia, korea or other.")]
EditionSlug = Annotated[str | None, _text("Slug of the edition, from get_game with related games.")]
LentTo = Annotated[str | None, _text("Who has your copy. Empty text removes it.")]
BorrowedFrom = Annotated[str | None, _text("Who you borrowed it from. Empty text removes it.")]
DetailsClear = Annotated[
    list[Literal["edition", "region", "lent_to", "borrowed_from"]] | None, _text("Fields to empty.")
]

Acquisition = Annotated[str | None, _text("purchase, subscription, gift, trade, keyBundle, free and so on.")]
Source = Annotated[str | None, _text("Store or shop name. Empty text removes it.")]
PurchaseDate = Annotated[str | None, _text("When you got it: YYYY, YYYY-MM or YYYY-MM-DD.")]
Amount = Annotated[float | None, _number("Price in your account currency, such as 9.99.")]
Costs = Annotated[float | None, _number("Extra costs such as shipping, in your account currency.")]
AcquisitionNotes = Annotated[str | None, _text("Notes on how you got it. Empty text removes them.")]
DigitalService = Annotated[str | None, _text("Digital store: steam, gog, psn, xboxLive, nintendoEShop and so on.")]
State = Annotated[str | None, _text("new or used.")]
Condition = Annotated[str | None, _text("cib, incomplete, loose or sealed.")]
ConditionGame = Annotated[str | None, _text("Disc or cartridge: mint, good, acceptable, poor, missing or na.")]
ConditionBox = Annotated[str | None, _text("Box: mint, good, acceptable, poor, missing or na.")]
ConditionManual = Annotated[str | None, _text("Manual: mint, good, acceptable, poor, missing or na.")]
AcquisitionClear = Annotated[
    list[
        Literal[
            "acquisition", "source", "date", "amount", "additional_costs", "notes", "digital_service", "state",
            "condition", "condition_game", "condition_box", "condition_manual",
        ]
    ]
    | None,
    _text("Fields to empty."),
]

Names = Annotated[list[str], _text("Titles or game ids of DLC and add-ons to attach.")]
DlcCompletion = Annotated[str | None, _text("Completion to set on the DLC added. Add-ons have none.")]


def to_minor_units(amount: float | str, currency: str | None) -> int:
    """IB stores prices as integers in the currency's minor unit (cents), like its UI."""
    value = float(str(amount).replace(",", ".").strip())
    if (currency or "").upper() in ZERO_DECIMAL_CURRENCIES:
        return int(round(value))
    return int(round(value * 100))


def _date_and_type(value: str) -> tuple[str, str]:
    """YYYY, YYYY-MM or YYYY-MM-DD -> (YYYY-MM-DD, year|month|day)."""
    m = DATE_RE.match((value or "").strip())
    if not m:
        raise ValueError("Use YYYY, YYYY-MM or YYYY-MM-DD.")
    year, month, day = m.group(1), m.group(2), m.group(3)
    if day:
        return f"{year}-{month}-{day}", "day"
    if month:
        return f"{year}-{month}-01", "month"
    return f"{year}-01-01", "year"


def _date(value: str) -> tuple[str, str]:
    try:
        return _date_and_type(value)
    except ValueError as exc:
        raise OpError("invalid_date", "The date could not be read.", hint=str(exc), failure="input") from None


def new_row(game_id: int, platform_id: int, *, digital: bool, status: str = "unplayed") -> dict[str, Any]:
    """The object the SPA posts when a game is first added (captured from v2.1.0)."""
    return {
        "game_id": int(game_id),
        "status": status,
        "completion": "notStarted",
        "platform_id": int(platform_id),
        "ownership": "owned",
        "playtime_type": "manual",
        "subscription": None,
        "physical": not digital,
        "tags": [],
        "bundled_games": [],
        "edition_id": None,
        "edition": None,
        "additions": [],
    }


def _known(argument: str, value: str, normalize: Any, allowed: Any) -> str:
    found = normalize(value)
    if not found:
        raise unknown_value(argument, value, allowed)
    return found


def _one_of(argument: str, value: str, allowed: tuple[str, ...]) -> str:
    return _known(argument, value, lambda v: v.strip().lower() if v.strip().lower() in allowed else None, allowed)


def _cleared(clear: list[str] | None, given: dict[str, Any]) -> list[str]:
    """The fields to empty. given maps a field name to the new value passed for it, if any."""
    fields = list(dict.fromkeys(clear or []))
    both = [name for name in fields if given.get(name) is not None]
    if both:
        raise OpError(
            "conflicting_fields",
            f"These were both given and cleared: {', '.join(both)}.",
            hint="Give a new value or clear the field, not both.",
            failure="input",
            details={"fields": both},
        )
    return fields


async def _pick_platform(client: IBClient, game: dict, platform: str | None) -> dict:
    all_platforms = await client.platforms()
    game_ids = {int(p) for p in game.get("platforms") or [] if str(p).isdigit()}
    on_game = [p for p in all_platforms if p.get("id") in game_ids]
    available = [p.get("name") for p in on_game]
    hint = f"This game is on: {', '.join(str(n) for n in available)}." if available else "Name the platform."
    if not (platform or "").strip():
        if len(on_game) == 1:
            return on_game[0]
        raise OpError("platform_required", "The platform is needed.", hint=hint, failure="input",
                      details={"available": available})
    hit = resolve_platform(platform, on_game) or resolve_platform(platform, all_platforms)
    if not hit:
        raise OpError("unknown_platform", f"{platform!r} is not a known platform.", hint=hint, failure="input",
                      details={"available": available})
    return hit


@op(name="list_collection", group="collection", title="List your collection", read_only=True)
async def list_collection(
    client: IBClient,
    status: Status = None,
    search: Search = None,
    limit: Limit = 25,
    offset: Offset = 0,
    sort: Sort = "updated_at",
    order: Order = "desc",
    detail: Detail = "concise",
) -> dict:
    """List the copies in your collection, newest change first. Filter by status or part of a title."""
    params: dict[str, Any] = {
        "search": (search or "").strip(),
        "offset": offset,
        "limit": limit,
        "sort_field": (sort or "updated_at").strip(),
        "sort_order": order,
    }
    if status:
        params["status"] = _known("status", status, normalize_status, STATUS_NAMES)
    me = await client.user()
    found = await client.api("GET", "/user_collections", params={"user_id": me.id, **params},
                             action="list_collection")
    rows = rows_of(found.data, "list_collection")
    names = await platform_names(client)
    games = [{**game_line(r.get("game")), "copy": copy_view(r, names, detail)} for r in rows]
    return paged("games", games, total=found.total, limit=limit, offset=offset)


@op(name="get_copies", group="collection", title="Your copies of a game", read_only=True, positional=["slug"])
async def get_copies(
    client: IBClient,
    slug: Slug,
    collection_id: CollectionId = None,
    include: Content = None,
    detail: Detail = "concise",
) -> dict:
    """Your copies of one game with progress, tags, DLC and playthroughs, plus your rating and review.
    include=content adds what can still be attached to each copy."""
    safe = clean_slug(slug)
    me = await client.user()
    game = await client.game(safe)
    game_id = int(game["id"])
    rows = await client.copies(game_id)
    if collection_id is not None:
        try:
            rows = [pick_row(rows, collection_id)]
        except OpError as error:
            error.details["slug"] = safe
            raise
    names = await platform_names(client)
    attachable = None
    if include and "content" in include:
        attachable = [g for g in await client.related_games(game_id) if g.get("category") in _ATTACHABLE]
    copies = []
    for row in rows:
        view = copy_view(row, names, detail)
        view["playthroughs"] = await part(_playthroughs(client, int(row["id"])))
        if attachable is not None:
            view["available"] = _available(row, attachable)
        copies.append(view)
    return {
        "game": game_line(game),
        "copies": copies,
        "rating": await part(_rating(client, me.id, game_id)),
        "review": await part(_review(client, me.id, game_id)),
    }


async def _playthroughs(client: IBClient, copy_id: int) -> list[dict]:
    found = await client.api("GET", f"/user_collections/{copy_id}/playthroughs", action="list_playthroughs")
    return [
        compact({**{k: p.get(k) for k in _PLAYTHROUGH_KEYS}, "sessions": len(p.get("sessions") or [])})
        for p in rows_of(found.data, "list_playthroughs")
    ]


def _available(row: dict, attachable: list[dict]) -> dict[str, list[dict]]:
    owned = {a.get("game_id") for a in row.get("additions") or [] if isinstance(a, dict)}
    groups: dict[str, list[dict]] = {"dlc": [], "addons": []}
    for game in attachable:
        if game.get("id") not in owned:
            groups["dlc" if game.get("category") in DLC_CATEGORIES else "addons"].append(game_line(game))
    return groups


async def _rating(client: IBClient, user_id: int, game_id: int) -> dict | None:
    return rating_view(await my_rating(client, user_id, game_id))


async def _review(client: IBClient, user_id: int, game_id: int) -> dict | None:
    found = await client.api(
        "GET", "/reviews", params={"user_id": user_id, "game_id": game_id, "limit": 1, "offset": 0},
        action="list_reviews",
    )
    rows = rows_of(found.data, "list_reviews")
    return compact({k: rows[0].get(k) for k in _REVIEW_KEYS}) if rows else None


@op(name="add_copy", group="collection", title="Add a copy to your collection", positional=["slug"])
async def add_copy(
    client: IBClient,
    slug: Slug,
    platform: Platform = None,
    digital: Digital = False,
    status: NewStatus = "unplayed",
    allow_duplicate: AllowDuplicate = False,
) -> dict:
    """Add one copy of a game to your collection, on one platform. A second copy on the same platform is
    refused unless allow_duplicate=true."""
    wanted_status = _known("status", status, normalize_status, STATUS_NAMES)
    await client.user()
    game = await client.game(slug)
    game_id = int(game["id"])
    chosen = await _pick_platform(client, game, platform)
    names = await platform_names(client)
    async with client.write_lock():
        copies = await client.copies(game_id)
        same = [r for r in copies if r.get("platform_id") == chosen["id"]]
        if same and not allow_duplicate:
            raise OpError(
                "already_in_collection",
                "You already have a copy of this game on this platform.",
                hint="Change that copy, or pass allow_duplicate=true for a second one.",
                failure="input",
                details={"copies": [copy_view(r, names) for r in same]},
            )
        row = new_row(game_id, chosen["id"], digital=digital, status=wanted_status)
        saved = await client.save_copies([row])
    stored = saved[0] if isinstance(saved, list) and saved and isinstance(saved[0], dict) else row
    return {"game": game_line(game), "copy": copy_view(stored, names)}


@op(name="set_game_progress", group="collection", title="Update progress", idempotent=True, positional=["slug"])
async def set_game_progress(
    client: IBClient,
    slug: Slug,
    collection_id: CollectionId = None,
    status: Status = None,
    completion: Completion = None,
    progress: Progress = None,
    notes: Notes = None,
    hours: Hours = None,
    minutes: Minutes = None,
    times_completed: TimesCompleted = None,
    completion_date: CompletionDate = None,
    playtime_type: PlaytimeType = None,
    clear: ProgressClear = None,
) -> dict:
    """Update progress on one copy: status, completion, progress bar, notes, playtime, times completed and
    completion date. What you leave out stays; clear empties fields."""
    changes: dict[str, Any] = {}
    if status is not None:
        changes["status"] = _known("status", status, normalize_status, STATUS_NAMES)
    if completion is not None:
        changes["completion"] = _known("completion", completion, normalize_completion, COMPLETION_NAMES)
    if progress is not None:
        changes["manual_progress"] = progress
    if notes is not None:
        changes["notes"] = notes
    if playtime_type is not None:
        changes["playtime_type"] = playtime_type
    total = parse_minutes(hours, minutes)
    if total is not None:
        changes["playtime"] = total
        changes.setdefault("playtime_type", "manual")
    if times_completed is not None:
        changes["times_completed"] = times_completed
    if completion_date is not None:
        changes["completion_date"], changes["completion_date_type"] = _date(completion_date)
    empties = {
        "notes": {"notes": ""},
        "progress": {"manual_progress": None},
        "playtime": {"playtime": 0},
        "times_completed": {"times_completed": None},
        "completion_date": {"completion_date": None, "completion_date_type": None},
    }
    given = {"notes": notes, "progress": progress, "playtime": total, "times_completed": times_completed,
             "completion_date": completion_date}
    for name in _cleared(clear, given):
        changes.update(empties[name])
    if not changes:
        raise nothing_to_change()
    return await update_copy(client, slug, collection_id, lambda found: changes)


@op(name="set_game_details", group="collection", title="Change copy details", idempotent=True, positional=["slug"])
async def set_game_details(
    client: IBClient,
    slug: Slug,
    collection_id: CollectionId = None,
    platform: NewPlatform = None,
    ownership: Ownership = None,
    digital: MaybeDigital = None,
    region: Region = None,
    edition_slug: EditionSlug = None,
    lent_to: LentTo = None,
    borrowed_from: BorrowedFrom = None,
    clear: DetailsClear = None,
) -> dict:
    """Change one copy: platform, ownership, physical or digital, region, edition, lent to and borrowed
    from. What you leave out stays; clear empties fields."""
    changes: dict[str, Any] = {}
    if platform is not None and not platform.strip():
        raise OpError("unknown_platform", "No platform was named.", hint="Name it, or leave platform out.",
                      failure="input")
    if ownership is not None:
        changes["ownership"] = _known("ownership", ownership, normalize_ownership, OWNERSHIP_NAMES)
    if digital is not None:
        changes["physical"] = not digital
    if region is not None:
        changes["region"] = _known("region", region, lambda v: REGION_ALIASES.get(v.strip().lower()), REGIONS)
    edition = None if edition_slug is None else clean_slug(edition_slug)
    if lent_to is not None:
        changes["lent_to"] = lent_to
        changes["lent_out"] = True if lent_to else None
    if borrowed_from is not None:
        changes["borrowed_from"] = borrowed_from
    empties = {
        "edition": {"edition_id": None, "edition": None},
        "region": {"region": None},
        "lent_to": {"lent_to": "", "lent_out": None},
        "borrowed_from": {"borrowed_from": ""},
    }
    given = {"edition": edition, "region": region, "lent_to": lent_to, "borrowed_from": borrowed_from}
    for name in _cleared(clear, given):
        changes.update(empties[name])
    if not changes and platform is None and edition is None:
        raise nothing_to_change()

    async def apply(found: GameCopy) -> dict[str, Any]:
        wanted = dict(changes)
        if platform is not None:
            wanted["platform_id"] = (await _pick_platform(client, found.game, platform))["id"]
        if edition is not None:
            record = await _edition(client, edition)
            wanted["edition_id"] = record["id"]
            wanted["edition"] = record
        return wanted

    return await update_copy(client, slug, collection_id, apply)


async def _edition(client: IBClient, slug: str) -> dict[str, Any]:
    data = (
        await client.api("GET", f"/games/slug/{slug}", auth="optional", missing_ok=True, action="find_edition")
    ).data
    if data is None or data == []:
        raise OpError(
            "edition_not_found",
            f"Infinite Backlog has no edition with the slug {slug}.",
            hint="Use get_game with include=related to find the edition's slug.",
            failure="not_found",
            details={"edition_slug": slug},
        )
    game = data[0] if isinstance(data, list) else data
    if not isinstance(game, dict) or not str(game.get("id") or "").isdigit():
        raise unexpected_reply("find_edition")
    return {"id": game["id"], "name": game.get("name"), "slug": game.get("slug")}


@op(name="set_game_acquisition", group="collection", title="Record how you got a copy", idempotent=True,
    positional=["slug"])
async def set_game_acquisition(
    client: IBClient,
    slug: Slug,
    collection_id: CollectionId = None,
    acquisition: Acquisition = None,
    source: Source = None,
    date: PurchaseDate = None,
    amount: Amount = None,
    additional_costs: Costs = None,
    notes: AcquisitionNotes = None,
    digital_service: DigitalService = None,
    state: State = None,
    condition: Condition = None,
    condition_game: ConditionGame = None,
    condition_box: ConditionBox = None,
    condition_manual: ConditionManual = None,
    clear: AcquisitionClear = None,
) -> dict:
    """Record how you got one copy and its condition: type, shop, date, price, costs, digital store, and
    the state of game, box and manual. What you leave out stays; clear empties fields."""
    changes: dict[str, Any] = {}
    if acquisition is not None:
        changes["acquisition"] = _known("acquisition", acquisition, normalize_acquisition, ACQUISITION_NAMES)
    shop = source if source is not None and source.strip() else None
    if source is not None and shop is None:
        changes.update({"purchase_place_id": None, "purchase_place_name": None})
    if date is not None:
        changes["purchase_date"], _ = _date(date)
    if notes is not None:
        changes["acquisition_notes"] = notes
    if digital_service is not None:
        changes["digital_store"] = _known("digital_service", digital_service, normalize_digital_store,
                                          DIGITAL_STORE_NAMES)
    for key, value, allowed in (
        ("state", state, STATES),
        ("condition", condition, CONDITIONS),
        ("condition_game", condition_game, PART_CONDITIONS),
        ("condition_box", condition_box, PART_CONDITIONS),
        ("condition_manual", condition_manual, PART_CONDITIONS),
    ):
        if value is not None:
            changes[key] = _one_of(key, value, allowed)
    empties = {
        "acquisition": {"acquisition": None},
        "source": {"purchase_place_id": None, "purchase_place_name": None},
        "date": {"purchase_date": None},
        "amount": {"purchase_price": None},
        "additional_costs": {"additional_cost": None},
        "notes": {"acquisition_notes": ""},
        "digital_service": {"digital_store": None},
        "state": {"state": None},
        "condition": {"condition": None},
        "condition_game": {"condition_game": None},
        "condition_box": {"condition_box": None},
        "condition_manual": {"condition_manual": None},
    }
    given = {
        "acquisition": acquisition, "source": source, "date": date, "amount": amount,
        "additional_costs": additional_costs, "notes": notes, "digital_service": digital_service, "state": state,
        "condition": condition, "condition_game": condition_game, "condition_box": condition_box,
        "condition_manual": condition_manual,
    }
    for name in _cleared(clear, given):
        changes.update(empties[name])
    prices = {
        key: value
        for key, value in (("purchase_price", amount), ("additional_cost", additional_costs))
        if value is not None
    }
    if not changes and not prices and shop is None:
        raise nothing_to_change()

    async def apply(found: GameCopy) -> dict[str, Any]:
        wanted = dict(changes)
        if shop is not None:
            wanted.update(await _purchase_place(client, shop))
        for key, value in prices.items():
            wanted[key] = to_minor_units(value, found.user.currency)
        return wanted

    return await update_copy(client, slug, collection_id, apply)


async def _purchase_place(client: IBClient, source: str) -> dict[str, Any]:
    """The site's purchase place with this name, or the name as your own text."""
    data = (
        await client.api("GET", "/purchase_places", params={"search": source, "limit": 20, "offset": 0},
                         action="search_purchase_places")
    ).data
    if isinstance(data, dict):
        if "data" not in data:
            raise unexpected_reply("search_purchase_places")
        data = data["data"]
    for place in rows_of(data, "search_purchase_places"):
        if str(place.get("name") or "").casefold() == source.strip().casefold():
            return {"purchase_place_id": place.get("id"), "purchase_place_name": place.get("name")}
    return {"purchase_place_id": None, "purchase_place_name": source.strip()}


def _addition_entry(game: dict[str, Any]) -> dict[str, Any]:
    """The addition object the SPA pushes: DLC tracks completion, packs do not."""
    tracked = game.get("category") in DLC_CATEGORIES
    return {"game_id": int(game["id"]), "completion": "notStarted" if tracked else None}


def _match(name: str, candidates: list[dict[str, Any]], parent_title: str) -> list[dict[str, Any]]:
    exact = [c for c in candidates if str(c.get("name") or "").casefold() == name.strip().casefold()]
    if exact:
        return exact
    if name.strip().isdigit():
        return [c for c in candidates if str(c.get("id")) == name.strip()]
    return [c for c in candidates if _names_match(name, str(c.get("name") or ""), parent_title)]


@op(name="add_copy_content", group="collection", title="Attach DLC and add-ons", idempotent=True,
    positional=["slug"])
async def add_copy_content(
    client: IBClient,
    slug: Slug,
    names: Names,
    collection_id: CollectionId = None,
    completion: DlcCompletion = None,
) -> dict:
    """Attach DLC, expansions, packs or add-ons to one copy. Names are matched against the game's related
    content, and what is already attached is skipped."""
    wanted_names = [n.strip() for n in names if n.strip()]
    if not wanted_names:
        raise OpError("no_names", "No content was named.", hint="Pass at least one title or game id.",
                      failure="input")
    wanted_completion = None
    if completion is not None:
        wanted_completion = _known("completion", completion, normalize_completion, COMPLETION_NAMES)
    report: list[dict[str, Any]] = []

    async def apply(found: GameCopy) -> dict[str, Any]:
        parent = str(found.game.get("name") or "")
        candidates = [g for g in await client.related_games(found.game_id) if g.get("category") in _ATTACHABLE]
        additions = [a for a in found.copy.get("additions") or [] if isinstance(a, dict)]
        owned = {a.get("game_id") for a in additions}
        new_entries = []
        for name in wanted_names:
            hits = _match(name, candidates, parent)
            if not hits:
                report.append({"name": name, "status": "not_found"})
                continue
            if len(hits) > 1 and not any(str(h.get("name")).casefold() == name.casefold() for h in hits):
                report.append({"name": name, "status": "ambiguous", "matches": [game_line(h) for h in hits[:8]]})
                continue
            game = hits[0]
            if game["id"] in owned:
                report.append({"name": name, "status": "already_owned", "game": game_line(game)})
                continue
            entry = _addition_entry(game)
            if wanted_completion and entry["completion"] is not None:
                entry["completion"] = wanted_completion
            new_entries.append(entry)
            owned.add(game["id"])
            report.append({"name": name, "status": "added", "game": game_line(game)})
        return {"additions": additions + new_entries} if new_entries else {}

    out = await update_copy(client, slug, collection_id, apply)
    return {**out, "results": report}
