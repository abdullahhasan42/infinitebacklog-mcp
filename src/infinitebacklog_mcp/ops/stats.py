"""Profile and yearly statistics."""
from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from ..client import IBClient, rows_of, user_id_from_search
from ..registry import OpError, op
from ..security import sanitize_username
from .catalog import section
from .common import compact, part

Username = Annotated[str | None, Field(description="Another public profile. Leave out for your own.")]
Year = Annotated[int | None, Field(description="Adds the recap of this year.")]
Month = Annotated[int | None, Field(description="Narrows the recap to one month. Needs year.", ge=1, le=12)]


@op(name="get_user_stats", group="stats", title="Profile statistics", read_only=True, positional=["username"])
async def get_user_stats(client: IBClient, username: Username = None, year: Year = None, month: Month = None) -> dict:
    """Collection, activity, achievement and rating statistics, for you or another public profile. year, and
    optionally month, adds the recap of that period."""
    if month is not None and year is None:
        raise OpError("year_required", "A month needs a year.", hint="Pass year too.", failure="input")
    if (username or "").strip():
        name = sanitize_username(username)
        found = await client.api("GET", "/users", params={"search": name, "limit": 20, "offset": 0},
                                 action="search_users")
        user_id = user_id_from_search(name, rows_of(found.data, "search_users"))
        if not user_id:
            raise OpError(
                "user_not_found",
                f"Infinite Backlog has no user called {name}.",
                hint="Check the spelling of the username.",
                failure="not_found",
                details={"username": name},
            )
    else:
        me = await client.user()
        name, user_id = me.username, me.id
    out: dict[str, Any] = {"user": name, "user_id": user_id}
    for key, path in (
        ("overview", f"/users/{user_id}/statistics"),
        ("profile", f"/users/{user_id}/statistics/profile"),
        ("ratings", f"/users/{user_id}/statistics/rating"),
    ):
        out[key] = await part(_compacted(client, path, None, key))
    if year is not None:
        params = {"year": year} if month is None else {"year": year, "month": month}
        out["period"] = await part(
            _compacted(client, f"/users/{user_id}/user_collection_statistic", params, "period")
        )
    return out


async def _compacted(client: IBClient, path: str, params: dict[str, int] | None, action: str) -> Any:
    return compact(await section(client, path, params=params, action=action))
