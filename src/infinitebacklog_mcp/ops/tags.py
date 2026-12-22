"""Custom collection tags (a supporter feature of Infinite Backlog)."""
from __future__ import annotations

import re
from typing import Annotated, Any

from pydantic import Field

from ..client import GameCopy, IBClient, rows_of
from ..registry import OpError, op
from .common import CollectionId, Slug, compact, nothing_to_change, update_copy

COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_PAGE = 100


async def all_tags(client: IBClient, user_id: int) -> list[dict[str, Any]]:
    """The whole tag library. A page that fails raises, so a tag is never taken for missing."""
    out: list[dict[str, Any]] = []
    offset = 0
    while True:
        found = await client.api(
            "GET",
            "/user_collection_tags",
            params={"user_id": user_id, "limit": _PAGE, "offset": offset, "sort_field": "name", "sort_order": "asc"},
            action="list_tags",
        )
        batch = rows_of(found.data, "list_tags")
        out.extend(batch)
        if len(batch) < _PAGE:
            return out
        offset += _PAGE


def _clean(names: list[str] | None) -> list[str]:
    """Trimmed names, each once whatever its case."""
    unique: dict[str, str] = {}
    for name in names or []:
        if name.strip():
            unique.setdefault(name.strip().casefold(), name.strip())
    return list(unique.values())


@op(name="list_tags", group="tags", title="List your tags", read_only=True)
async def list_tags(client: IBClient) -> dict:
    """List your custom collection tags with their colour and description."""
    me = await client.user()
    keys = ("id", "name", "color", "description")
    tags = [compact({k: t.get(k) for k in keys}) for t in await all_tags(client, me.id)]
    out: dict[str, Any] = {"count": len(tags), "tags": tags}
    if not tags:
        out["note"] = "No custom tags yet. Creating them needs a supporter account."
    return out


@op(name="set_tags", group="tags", title="Add or remove tags on a copy", idempotent=True, positional=["slug"])
async def set_tags(
    client: IBClient,
    slug: Slug,
    add: Annotated[list[str] | None, Field(description="Tag names to put on the copy.")] = None,
    remove: Annotated[list[str] | None, Field(description="Tag names to take off the copy.")] = None,
    collection_id: CollectionId = None,
    create_missing: Annotated[bool, Field(description="Create tags that do not exist yet.")] = False,
    color: Annotated[str, Field(description="Colour for new tags, as #RRGGBB.")] = "#272727",
) -> dict:
    """Add or remove your custom tags on one copy.
    A tag that does not exist stops the call unless create_missing is true."""
    to_add, to_remove = _clean(add), _clean(remove)
    if not to_add and not to_remove:
        raise nothing_to_change()
    drop = {n.casefold() for n in to_remove}
    if both := [n for n in to_add if n.casefold() in drop]:
        raise OpError(
            "conflicting_fields",
            f"These tags are in both add and remove: {', '.join(both)}.",
            hint="Keep each tag in one of the two.",
            failure="input",
            details={"tags": both},
        )
    if color and not COLOR_RE.match(color):
        raise OpError("invalid_color", "That is not a colour.", hint="Use #RRGGBB.", failure="input")
    created: list[str] = []

    async def changes(found: GameCopy) -> dict[str, Any]:
        library = {str(t.get("name")).casefold(): t for t in await all_tags(client, found.user.id)}
        before = rows_of(found.copy.get("tags"), "list_copies")
        have = {str(t.get("name")).casefold() for t in before}
        new = [n for n in to_add if n.casefold() not in have]
        missing = [n for n in new if n.casefold() not in library]
        if missing and not create_missing:
            raise OpError(
                "tag_missing",
                f"You have no tag called: {', '.join(missing)}. Nothing was changed.",
                hint="Use names from list_tags, or pass create_missing true.",
                failure="not_found",
                details={"tags": missing},
            )
        current = list(before)
        for name in new:
            tag = library.get(name.casefold())
            if tag is None:
                made = await client.api(
                    "POST",
                    "/user_collection_tags",
                    body={"name": name, "description": "", "color": color},
                    action="create_tag",
                )
                tag = made.data
                if not isinstance(tag, dict) or tag.get("id") is None:
                    raise OpError(
                        "unexpected_reply",
                        f"Infinite Backlog did not return the new tag {name}.",
                        hint="Check with list_tags before you try again.",
                    )
                created.append(name)
            current.append({k: tag.get(k) for k in ("id", "name", "color", "description")})
        current = [t for t in current if str(t.get("name")).casefold() not in drop]
        if [t.get("id") for t in current] == [t.get("id") for t in before]:
            return {}
        return {"tags": current}

    out = await update_copy(client, slug, collection_id, changes)
    if created:
        out["created"] = created
    return out
