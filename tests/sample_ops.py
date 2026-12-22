"""Three made-up operations for the front end tests. They are never registered globally.

Run as a script it serves them over stdio, for the test that needs a real process.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Any, Literal

from pydantic import Field

from infinitebacklog_mcp import registry
from infinitebacklog_mcp.registry import OpError

WRITES: list[dict[str, Any]] = []
# What delete_item shows in its preview. A test changes it to change the preview.
STATE = {"copies": 2}

Slug = Annotated[str, Field(description="Game slug.")]

FAILURES = {
    "missing": OpError("game_not_found", "There is no such game.", hint="Search first.", failure="not_found"),
    "offline": OpError("network_error", "The site could not be reached.", failure="network"),
    "signed-out": OpError("not_logged_in", "You are not signed in.", hint="Run ibl login.", failure="sign_in"),
    "refused": OpError("api_error", "The site refused the request.", failure="api"),
    "bad": OpError("nothing_to_change", "No change was given.", failure="input"),
}


async def get_item(client, slug: Slug, full: Annotated[bool, Field(description="Every field.")] = False) -> dict:
    """Show one item."""
    if slug in FAILURES:
        error = FAILURES[slug]
        raise OpError(error.code, error.message, hint=error.hint, failure=error.failure)
    if slug == "crash":
        raise RuntimeError("private detail 12345")
    if slug == "noisy":
        print("a log line from an operation")
        logging.getLogger("sample").warning("a warning from an operation")
    return {"name": "ゼルダの伝説" if slug == "japanese" else slug, "full": full, "platforms": ["PC", "Switch"]}


async def delete_item(client, slug: Slug) -> dict:
    """Delete one item."""
    await client.approve("delete", "Delete an item", {"game": slug, "copies": STATE["copies"]})
    WRITES.append({"deleted": slug})
    return {"deleted": slug}


async def set_item(
    client,
    slug: Slug,
    add: Annotated[list[str] | None, Field(description="Tags to add.")] = None,
    mode: Annotated[Literal["overall", "story"], Field(description="Which score.")] = "overall",
    publish: Annotated[bool | None, Field(description="Show it to everyone.")] = None,
    score: Annotated[int | None, Field(description="1 to 10.", ge=1, le=10)] = None,
) -> dict:
    """Change one item."""
    change = {"slug": slug, "add": add, "mode": mode, "publish": publish, "score": score}
    WRITES.append(change)
    return change


def _operation(func, **meta):
    defaults = {"read_only": False, "destructive": False, "idempotent": False, "auth": "required", "asks": (),
                "positional": ("slug",)}
    return registry._build(func, name=func.__name__, **{**defaults, **meta})


def build() -> list[registry.Operation]:
    return [
        _operation(get_item, group="catalog", title="Show an item", read_only=True, idempotent=True, auth="optional"),
        _operation(delete_item, group="delete", title="Delete an item", destructive=True, asks=("delete",)),
        _operation(set_item, group="collection", title="Change an item", idempotent=True),
    ]


if __name__ == "__main__":
    from fakes import FakeTransport, signed_in_client

    from infinitebacklog_mcp.mcp_server import build_server, serve

    logging.basicConfig(level=logging.WARNING)
    asyncio.run(serve(build_server(signed_in_client(FakeTransport()), build())))
