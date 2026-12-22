"""Your rating and your review of a game. Both are per game, not per copy."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import Field

from ..client import IBClient, User, clean_slug, pick_row, unexpected_reply
from ..config import IB_ORIGIN, REVIEW_MIN_PUBLISH_CHARS
from ..normalize import html_text_length, normalize_acquisition, normalize_completion, rating_label, text_to_html
from ..registry import OpError, op
from ..security import sanitize_username
from .common import CollectionId, Slug, compact, game_line, nothing_to_change, unknown_value

RATING_KEYS = ("id", "score", "gameplay", "story", "visual", "sound", "accessibility")
_SUB_SCORES = ("visual", "story", "gameplay", "sound", "accessibility")
_PREVIEW_CHARS = 200


def _score_field(description: str) -> Any:
    return Field(description=description, ge=1, le=10)


Score = Annotated[int | None, _score_field("Overall score, 1 to 10.")]
Gameplay = Annotated[int | None, _score_field("Gameplay score, 1 to 10.")]
Story = Annotated[int | None, _score_field("Story score, 1 to 10.")]
Visual = Annotated[int | None, _score_field("Visual score, 1 to 10.")]
Audio = Annotated[int | None, _score_field("Audio score, 1 to 10.")]
Playability = Annotated[int | None, _score_field("Playability score, 1 to 10.")]

Body = Annotated[str | None, Field(description="Review text, plain or simple HTML. Required for a new review.")]
Title = Annotated[str | None, Field(description="Title of 5 to 100 characters. Empty text removes it.")]
Pros = Annotated[list[str] | None, Field(description="Good points. Replaces the stored list; [] empties it.")]
Cons = Annotated[list[str] | None, Field(description="Bad points. Replaces the stored list; [] empties it.")]
Spoilers = Annotated[bool | None, Field(description="Mark the review as containing spoilers.")]
Mature = Annotated[bool | None, Field(description="Mark the review as mature content.")]
Completion = Annotated[str | None, Field(description="unfinished, beaten, completed, continuous or dropped.")]
Acquisition = Annotated[str | None, Field(description="How you got it: purchase, gift, subscription and so on.")]
Language = Annotated[str | None, Field(description="Language code of the text, such as en.")]
Publish = Annotated[bool | None, Field(description="true makes it public, false turns it back into a draft.")]


async def my_rating(client: IBClient, user_id: int, game_id: int) -> dict | None:
    """Your rating of a game, or None when there is none yet."""
    data = (
        await client.api("GET", "/ratings", params={"user_id": user_id, "game_id": game_id}, missing_ok=True,
                         action="read_rating")
    ).data
    if data in (None, "", [], {}):
        return None
    if not isinstance(data, dict) or not str(data.get("id") or "").isdigit():
        raise unexpected_reply("read_rating")
    return data


def rating_view(record: dict | None) -> dict[str, Any] | None:
    if record is None:
        return None
    return compact({**{k: record.get(k) for k in RATING_KEYS}, "label": rating_label(record.get("score"))})


@op(name="set_rating", group="reviews", title="Rate a game", idempotent=True, positional=["slug", "score"])
async def set_rating(
    client: IBClient,
    slug: Slug,
    score: Score = None,
    gameplay: Gameplay = None,
    story: Story = None,
    visual: Visual = None,
    audio: Audio = None,
    playability: Playability = None,
) -> dict:
    """Rate a game from 1 to 10, with optional scores for gameplay, story, visuals, audio and playability.
    What you leave out stays as it is. A first rating needs the overall score."""
    values = {"score": score, "gameplay": gameplay, "story": story, "visual": visual, "sound": audio,
              "accessibility": playability}
    if all(v is None for v in values.values()):
        raise nothing_to_change()
    me = await client.user()
    game = await client.game(slug)
    game_id = int(game["id"])
    async with client.write_lock():
        current = await my_rating(client, me.id, game_id)
        body: dict[str, Any] = {"game_id": game_id, **{k: (current or {}).get(k) for k in values}}
        body.update({k: v for k, v in values.items() if v is not None})
        if not body.get("score"):
            raise OpError("score_required", "A new rating needs an overall score.",
                          hint="Pass score from 1 to 10.", failure="input")
        if current:
            found = await client.api("PUT", f"/ratings/{int(current['id'])}", body=body, action="set_rating")
        else:
            found = await client.api("POST", "/ratings", body=body, action="set_rating")
    saved = found.data if isinstance(found.data, dict) and found.data else {**(current or {}), **body}
    return {"game": game_line(game), "rating": rating_view(saved)}


@dataclass(frozen=True)
class _Planned:
    review_id: int | None  # None for a new review
    was_public: bool
    payload: dict[str, Any]

    def same_text_as(self, other: _Planned) -> bool:
        """Images are left out: they go back as they were read and are not part of the question."""
        def told(planned: _Planned) -> dict[str, Any]:
            return {k: v for k, v in planned.payload.items() if k != "images"}

        return self.review_id == other.review_id and told(self) == told(other)


async def _my_review(client: IBClient, username: str, slug: str) -> dict | None:
    path = f"/users/{sanitize_username(username).lower()}/reviews/{slug}"
    data = (await client.api("GET", path, missing_ok=True, action="read_review")).data
    if data in (None, "", [], {}):
        return None
    if not isinstance(data, dict) or not str(data.get("id") or "").isdigit():
        raise unexpected_reply("read_review")
    return data


async def _plan(
    client: IBClient, me: User, slug: str, game: dict, collection_id: int | None, given: dict[str, Any]
) -> _Planned:
    """Read the copies and the stored review, and build the whole review to send."""
    game_id = int(game["id"])
    copies = await client.copies(game_id)
    current = await _my_review(client, me.username, slug)
    if collection_id is not None:
        try:
            row = pick_row(copies, collection_id)
        except OpError as error:
            error.details["slug"] = slug
            raise
    else:
        row = copies[0] if copies else {}
    stored = current or {}

    body = given["body"]
    if current is None and not (body or "").strip():
        raise OpError("body_required", "A new review needs its text.", hint="Pass body.", failure="input")
    if body is not None:
        content = text_to_html(body)
    else:
        content = stored.get("content")
        if not isinstance(content, str):
            raise unexpected_reply("read_review")
    # Without the flag a public review would be saved back as a draft.
    if current is not None and given["publish"] is None and current.get("published") is None:
        raise unexpected_reply("read_review")

    def flag(name: str, key: str) -> bool:
        return given[name] if given[name] is not None else bool(stored.get(key))

    def points(name: str) -> list[str]:
        if given[name] is None:
            return stored.get(name) or []
        return [text.strip() for text in given[name] if text.strip()]

    edition_id = row.get("edition_id")
    platform_id = row.get("platform_id") or (game.get("platforms") or [None])[0]
    if current is not None and collection_id is None:
        edition_id = stored.get("edition_id", edition_id)
        platform_id = stored.get("platform_id") or platform_id
    title = stored.get("title") if given["title"] is None else given["title"].strip()
    score = stored.get("score") if given["score"] is None else given["score"]
    images = stored.get("images")

    payload: dict[str, Any] = {k: stored.get(k) for k in _SUB_SCORES}
    payload.update(
        {
            "game_id": game_id,
            "edition_id": edition_id,
            "platform_id": None if platform_id is None else int(platform_id),
            "title": title or None,
            "content": content,
            "pros": points("pros"),
            "cons": points("cons"),
            "language": given["language"] or stored.get("language") or me.review_language or "en",
            "acquisition": given["acquisition"] or stored.get("acquisition") or row.get("acquisition") or "purchase",
            "completion": given["completion"] or stored.get("completion") or row.get("completion") or "unfinished",
            "playtime": stored.get("playtime") or row.get("playtime") or 0,
            "score": int(score) if score else None,
            "spoilers": flag("spoilers", "spoilers"),
            "mature_content": flag("mature_content", "mature_content"),
            "post_feed": False,
            "published": flag("publish", "published"),
            "images": [] if images is None else images,
        }
    )
    if payload["published"]:
        chars = html_text_length(content)
        if chars < REVIEW_MIN_PUBLISH_CHARS:
            raise OpError(
                "too_short_to_publish",
                f"A public review needs {REVIEW_MIN_PUBLISH_CHARS} characters of text; this one has {chars}.",
                hint="Write more, or pass publish=false to keep it as a draft.",
                failure="input",
                details={"chars": chars, "min": REVIEW_MIN_PUBLISH_CHARS},
            )
        if not payload["score"]:
            raise OpError("score_required_to_publish", "A public review needs an overall score.",
                          hint="Pass score from 1 to 10.", failure="input")
    return _Planned(int(current["id"]) if current else None, bool(stored.get("published")), payload)


def _plain_text(content: str) -> str:
    spaced = re.sub(r"<(?:br|/p|/div|/li|/h\d|/blockquote)[^>]*>", " ", content, flags=re.I)
    return " ".join(html.unescape(re.sub(r"<[^>]*>?", "", spaced)).split())


def _preview(game_name: str, planned: _Planned) -> dict[str, Any]:
    if planned.review_id is None:
        change = "new review"
    elif planned.was_public:
        change = "edit of a public review"
    else:
        change = "draft going public"
    content = planned.payload["content"]
    return {
        "game": game_name,
        "change": change,
        "title": planned.payload["title"],
        "score": planned.payload["score"],
        "characters": html_text_length(content),
        "text_start": _plain_text(content)[:_PREVIEW_CHARS],
    }


async def _send(client: IBClient, me: User, slug: str, game: dict, planned: _Planned) -> dict:
    """Call inside the write lock."""
    if planned.review_id is None:
        found = await client.api("POST", "/reviews/", body=planned.payload, action="save_review")
    else:
        found = await client.api("PUT", f"/reviews/{planned.review_id}", body=planned.payload, action="save_review")
    saved = found.data if isinstance(found.data, dict) and found.data else planned.payload
    return compact(
        {
            "game": game_line(game),
            "review_id": saved.get("id") or planned.review_id,
            "published": saved.get("published"),
            "status": "created" if planned.review_id is None else "updated",
            "chars": html_text_length(planned.payload["content"]),
            "url": f"{IB_ORIGIN}/users/{me.username.lower()}/reviews/{slug}",
        }
    )


@op(name="save_review", group="reviews", title="Write or edit your review", idempotent=True, asks=["publish"],
    positional=["slug"])
async def save_review(
    client: IBClient,
    slug: Slug,
    body: Body = None,
    title: Title = None,
    score: Score = None,
    pros: Pros = None,
    cons: Cons = None,
    spoilers: Spoilers = None,
    mature_content: Mature = None,
    completion: Completion = None,
    acquisition: Acquisition = None,
    language: Language = None,
    publish: Publish = None,
    collection_id: CollectionId = None,
) -> dict:
    """Write or edit your review of a game. A new one is a draft unless publish=true. What you leave out
    stays as it is. A public review needs 800 characters and a score, and you are asked before it is saved."""
    given: dict[str, Any] = {
        "body": body, "title": title, "score": score, "pros": pros, "cons": cons, "spoilers": spoilers,
        "mature_content": mature_content, "completion": completion, "acquisition": acquisition,
        "language": language, "publish": publish,
    }
    if collection_id is None and all(v is None for v in given.values()):
        raise nothing_to_change()
    if title is not None and title.strip() and not 5 <= len(title.strip()) <= 100:
        raise OpError("invalid_title", "The title must be 5 to 100 characters.", hint="Change the title.",
                      failure="input")
    if completion is not None:
        given["completion"] = normalize_completion(completion)
        if not given["completion"]:
            raise unknown_value("completion", completion, ("unfinished", "beaten", "completed", "continuous",
                                                           "dropped"))
    if acquisition is not None:
        given["acquisition"] = normalize_acquisition(acquisition)
        if not given["acquisition"]:
            raise unknown_value("acquisition", acquisition, ("purchase", "subscription", "gift", "trade",
                                                             "keyBundle", "promotionalCopy", "reviewCopy", "free",
                                                             "freeToPlay"))

    safe = clean_slug(slug)
    me = await client.user()
    game = await client.game(safe)
    async with client.write_lock():
        planned = await _plan(client, me, safe, game, collection_id, given)
        if not planned.payload["published"]:
            return await _send(client, me, safe, game, planned)

    # The question is asked without the lock; the records are then read again.
    name = str(game.get("name") or safe)
    await client.approve("publish", f"Publish your review of {name}", _preview(name, planned))
    async with client.write_lock():
        fresh = await _plan(client, me, safe, game, collection_id, given)
        if not fresh.same_text_as(planned):
            raise OpError(
                "review_changed",
                "The review changed while you were being asked, so nothing was saved.",
                hint="Run save_review again.",
                failure="api",
            )
        return await _send(client, me, safe, game, fresh)
