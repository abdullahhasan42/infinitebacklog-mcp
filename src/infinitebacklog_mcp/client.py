"""The signed-in client: one allowlisted door to the site's JSON API, and the lookups built on it.

The session is read from the keyring for every call, so no token stays in memory between calls
and a sign-out in another process counts at once.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal
from urllib.parse import urlencode

from .auth import Tokens, renew
from .auth import sign_in as site_sign_in
from .auth import sign_out as site_sign_out
from .config import IB_ORIGIN
from .normalize import slim_collection_row
from .registry import ApprovalRequest, Approver, OpError, Risk
from .security import check_api_call, sanitize_collection_id, sanitize_slug
from .store import FileLock, Session, SessionStore, config_dir
from .transport import HttpsTransport, NetworkError, Response, Transport

API_BASE = f"{IB_ORIGIN}/api"
RENEW_MARGIN_S = 60.0
RETRY_DELAY_S = 1.0
SESSION_LOCK_TIMEOUT_S = 20.0
WRITE_LOCK_TIMEOUT_S = 20.0
_ME_PATH = "/users/me/complete"
# A second POST or PATCH could create or change something twice.
_NEVER_REPEATED = frozenset({"POST", "PATCH"})


@dataclass(frozen=True)
class User:
    id: int
    username: str
    review_language: str
    currency: Any


@dataclass(frozen=True)
class ApiResult:
    data: Any
    status: int
    total: int | None  # from x-total-count


@dataclass(frozen=True)
class GameCopy:
    user: User
    slug: str
    game: dict
    game_id: int
    copies: list[dict]
    copy: dict


def build_path(path: str, params: Mapping[str, Any] | None = None) -> str:
    """Append params; list values become key[]=a&key[]=b the way the site does."""
    if not params:
        return path
    pairs: list[tuple[str, Any]] = []
    for key, value in params.items():
        if value is None or value == "":
            continue
        if isinstance(value, (list, tuple)):
            pairs.extend((f"{key}[]", item) for item in value)
        elif isinstance(value, bool):
            pairs.append((key, "true" if value else "false"))
        else:
            pairs.append((key, value))
    if not pairs:
        return path
    sep = "&" if "?" in path else "?"
    return path + sep + urlencode(pairs)


def clean_slug(slug: str) -> str:
    """Accept a slug, /games/{slug}, a game URL, or a /users/{u}/collection/{slug} path."""
    raw = (slug or "").strip().strip("/")
    if "infinitebacklog.net/" in raw:
        raw = raw.split("infinitebacklog.net/", 1)[1].split("?", 1)[0].strip("/")
    parts = [p for p in raw.split("/") if p]
    if "collection" in parts and parts.index("collection") + 1 < len(parts):
        raw = parts[parts.index("collection") + 1]
    elif parts and parts[0] == "games" and len(parts) > 1:
        raw = parts[1]
    return sanitize_slug(raw)


def user_id_from_search(username: str, rows: Any) -> int:
    """Pick the search row whose username matches. Never use the first row."""
    wanted = (username or "").casefold()
    if not wanted or not isinstance(rows, list):
        return 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("username") or "").casefold() != wanted:
            continue
        try:
            return int(row.get("id") or 0)
        except (TypeError, ValueError):
            return 0
    return 0


# What tells two copies of one game apart.
_CHOICE = ("id", "platform", "format", "status_name", "completion_name", "notes")


def pick_row(rows: list[dict], collection_id: int | str | None = None) -> dict:
    """The wanted copy. One copy is picked automatically; several need collection_id."""
    # str() first, so that the number 0 is looked up and does not read as "not given".
    cid = sanitize_collection_id("" if collection_id is None else str(collection_id), allow_empty=True)
    if cid:
        for row in rows:
            if str(row.get("id")) == cid:
                return row
        raise OpError(
            "collection_id_not_found",
            f"You have no copy of this game with collection_id {cid}.",
            hint="Use the collection_id of one of the copies listed.",
            failure="not_found",
            details={"collection_id": cid},
        )
    if len(rows) == 1:
        return rows[0]
    if not rows:
        raise OpError("not_in_collection", "This game is not in your collection.", hint="Add the game first.",
                      failure="not_found")
    raise OpError(
        "collection_id_required",
        "This game has more than one copy.",
        hint="Pass collection_id.",
        failure="input",
    )


class IBClient:
    def __init__(
        self,
        transport: Transport | None = None,
        store: SessionStore | None = None,
        *,
        approver: Approver | None = None,
        sign_in_prompt: Callable[[], Awaitable[None]] | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.transport = transport if transport is not None else HttpsTransport()
        self.store = store if store is not None else SessionStore()
        self.approver = approver
        self._sign_in_prompt = sign_in_prompt
        self._now = now
        self._platforms: list[dict] | None = None

    # --- the API ------------------------------------------------------------

    async def api(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
        auth: Literal["required", "optional", "none"] = "required",
        missing_ok: bool = False,
        action: str = "",
    ) -> ApiResult:
        """Call /api{path}. Raises OpError for every answer that is not a success."""
        verb, safe_path = check_api_call(method, build_path(path, params))
        payload = None if body is None else json.dumps(body).encode()
        prompt = self._sign_in_prompt if auth == "required" else None

        async def access_token(stale: str = "") -> str:
            nonlocal prompt
            if auth == "none":
                return ""
            try:
                tokens = await asyncio.to_thread(self._session_tokens, stale)
                if tokens is None and prompt is not None:
                    ask, prompt = prompt, None
                    await ask()
                    tokens = await asyncio.to_thread(self._session_tokens)
            except OpError as error:
                # A public read works without a keyring: there is simply no session to send.
                if auth == "optional" and error.code == "keyring_unavailable":
                    return ""
                raise
            if tokens is not None:
                return tokens.access_token
            if auth == "required":
                raise _not_logged_in()
            return ""

        token = await access_token()
        response = await self._send(verb, safe_path, token, payload)
        if response.status == 401 and token:
            token = await access_token(stale=token)
            response = await self._send(verb, safe_path, token, payload)
        return _result(response, verb, missing_ok=missing_ok, action=action, token=token)

    async def _send(self, verb: str, path: str, token: str, payload: bytes | None) -> Response:
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if payload is not None:
            headers["Content-Type"] = "application/json"
        attempts = 1 if verb in _NEVER_REPEATED else 2
        for attempt in range(1, attempts + 1):
            try:
                return await asyncio.to_thread(
                    self.transport.send, verb, f"{API_BASE}{path}", headers=headers, body=payload
                )
            except NetworkError:
                if attempt < attempts:
                    await asyncio.sleep(RETRY_DELAY_S)
        if verb in _NEVER_REPEATED:
            message = "The connection to Infinite Backlog failed, and the change may still have been saved."
            hint = "Check whether it was saved before you try again."
        else:
            message = "Infinite Backlog could not be reached."
            hint = "Check the internet connection, then try again."
        raise OpError("network_error", message, hint=hint, failure="network")

    def _session_tokens(self, stale: str = "") -> Tokens | None:
        """Blocking. Tokens good for at least another minute, or None when there is no session.

        stale is an access token the site has just refused: it forces a renewal.
        """
        session = self.store.load()
        if session is None:
            return None
        if not stale and self._is_fresh(session.tokens):
            return session.tokens
        with self._session_lock():
            # Another process may have renewed or signed out while we waited for the lock.
            session = self.store.load()
            if session is None:
                return None
            if self._is_fresh(session.tokens) and session.tokens.access_token != stale:
                return session.tokens
            try:
                tokens = renew(self.transport, session.tokens.refresh_token, now=self._now)
            except OpError as error:
                if error.code != "session_expired":
                    raise
                self.store.clear()
                return None
            self.store.save(replace(session, tokens=tokens))
            return tokens

    def _is_fresh(self, tokens: Tokens) -> bool:
        return tokens.expires_at - self._now() > RENEW_MARGIN_S

    def _session_lock(self) -> FileLock:
        return FileLock(config_dir() / "session.lock", SESSION_LOCK_TIMEOUT_S)

    # --- the session --------------------------------------------------------

    def signed_in(self) -> bool:
        """True when a session is stored. The site is not asked whether it still holds."""
        return self.store.load() is not None

    async def sign_in(self, username: str, password: str) -> User:
        tokens = await asyncio.to_thread(site_sign_in, self.transport, username, password, now=self._now)
        try:
            response = await self._send("GET", _ME_PATH, tokens.access_token, None)
            user = _user_from(
                _result(response, "GET", missing_ok=False, action="sign_in", token=tokens.access_token).data
            )
            session = Session(tokens, user.id, user.username, user.review_language, user.currency)
            await asyncio.to_thread(self._save_new_session, session)
        except OpError:
            # A token that could not be saved would stay alive on the site with nobody holding it.
            await asyncio.to_thread(site_sign_out, self.transport, tokens.refresh_token)
            raise
        return user

    def _save_new_session(self, session: Session) -> None:
        with self._session_lock():
            self.store.save(session)

    async def sign_out(self) -> bool:
        """End the session on the site, then forget it here. True when the site confirmed it."""
        return await asyncio.to_thread(self._sign_out)

    def _sign_out(self) -> bool:
        with self._session_lock():
            session = self.store.load()
            try:
                return session is not None and site_sign_out(self.transport, session.tokens.refresh_token)
            finally:
                self.store.clear()

    async def user(self) -> User:
        session = await asyncio.to_thread(self.store.load)
        if session is None and self._sign_in_prompt is not None:
            await self._sign_in_prompt()
            session = await asyncio.to_thread(self.store.load)
        if session is None:
            raise _not_logged_in()
        if session.user_id:
            return User(session.user_id, session.username, session.review_language, session.currency)
        user = _user_from((await self.api("GET", _ME_PATH, action="read_user")).data)
        await asyncio.to_thread(self._remember_user, user)
        return user

    def _remember_user(self, user: User) -> None:
        with self._session_lock():
            session = self.store.load()
            # Only fill a gap: a sign-in made meanwhile already carries its own user.
            if session is not None and not session.user_id:
                self.store.save(
                    replace(session, user_id=user.id, username=user.username,
                            review_language=user.review_language, currency=user.currency)
                )

    # --- lookups ------------------------------------------------------------
    # Only a 404, an empty list or null reads as "not there". Anything else raises, because
    # a failed lookup taken for an empty one leads to a second copy of the same game.

    async def platforms(self) -> list[dict]:
        if self._platforms is None:
            data = (await self.api("GET", "/startup", auth="none", action="read_platforms")).data
            if not isinstance(data, dict) or not isinstance(data.get("platforms"), list):
                raise unexpected_reply("read_platforms")
            self._platforms = rows_of(data["platforms"], "read_platforms")
        return list(self._platforms)

    async def game(self, slug: str, *, full: bool = False) -> dict:
        safe = clean_slug(slug)
        result = await self.api(
            "GET",
            f"/games/slug/{safe}",
            params={"expand": "full"} if full else None,
            auth="optional",
            missing_ok=True,
            action="find_game",
        )
        if result.data is None or result.data == []:
            raise OpError(
                "game_not_found",
                f"Infinite Backlog has no game with the slug {safe}.",
                hint="Search for the game and use the slug from the results.",
                failure="not_found",
                details={"slug": safe},
            )
        game = result.data[0] if isinstance(result.data, list) else result.data
        if not isinstance(game, dict) or not str(game.get("id") or "").isdigit():
            raise unexpected_reply("find_game")
        return game

    async def copies(self, game_id: int) -> list[dict]:
        user = await self.user()
        result = await self.api(
            "GET",
            "/user_collections",
            params={"user_id": user.id, "game_id": int(game_id)},
            missing_ok=True,
            action="list_copies",
        )
        return rows_of(result.data, "list_copies")

    async def game_copy(self, slug: str, collection_id: int | str | None = None, *, full: bool = False) -> GameCopy:
        safe = clean_slug(slug)
        user = await self.user()
        game = await self.game(safe, full=full)
        game_id = int(game["id"])
        copies = await self.copies(game_id)
        chosen = await self.pick_copy(copies, collection_id, safe)
        return GameCopy(user, safe, game, game_id, copies, chosen)

    async def pick_copy(self, copies: list[dict], collection_id: int | str | None, slug: str) -> dict:
        """pick_row, with an error that names the platform of each copy, so one can be chosen from it."""
        try:
            return pick_row(copies, collection_id)
        except OpError as error:
            error.details["slug"] = slug
            if copies:
                try:
                    names = {p.get("id"): p.get("name") for p in await self.platforms()}
                except OpError:
                    names = {}  # the ids are still enough to choose with
                error.details["copies"] = [
                    {k: v for k, v in (slim_collection_row(row, names) or {}).items() if k in _CHOICE and v}
                    for row in copies
                ]
            raise

    async def related_games(self, game_id: int) -> list[dict]:
        result = await self.api(
            "GET",
            f"/games/{int(game_id)}/categories",
            params={"category": list(range(15))},
            auth="none",
            missing_ok=True,
            action="related_games",
        )
        return rows_of(result.data, "related_games")

    # --- writes -------------------------------------------------------------

    async def save_copies(self, rows: list[dict]) -> Any:
        """Create or update collection rows (a row with an id is an update)."""
        return (await self.api("POST", "/user_collections/bulk", body=rows, action="save_copies")).data

    @contextlib.asynccontextmanager
    async def write_lock(self) -> AsyncIterator[None]:
        """Keep the command line and the server from overwriting each other.

        Ask for approval before taking it, and read the record again inside it.
        """
        # Waiting here and not in a worker thread: a cancelled wait cannot then leave the lock
        # held, and waiters cannot use up the threads that the holder's own calls need.
        lock = FileLock(config_dir() / "write.lock", 0)
        deadline = time.monotonic() + WRITE_LOCK_TIMEOUT_S
        while True:
            try:
                lock.__enter__()
                break
            except OpError:
                if time.monotonic() >= deadline:
                    raise
            await asyncio.sleep(0.05)
        try:
            yield
        finally:
            lock.__exit__(None, None, None)

    async def approve(self, risk: Risk, title: str, preview: Mapping[str, Any]) -> None:
        if self.approver is None:
            raise OpError(
                "approval_unavailable",
                "This needs your approval, and there is no way to ask for it here, so nothing was changed.",
                hint="Run it where you can be asked, and confirm it there.",
                failure="input",
            )
        await self.approver(ApprovalRequest(risk, title, preview))


def _result(response: Response, verb: str, *, missing_ok: bool, action: str, token: str) -> ApiResult:
    if response.status == 404 and missing_ok:
        return ApiResult(None, 404, None)
    text = response.body.decode("utf-8", "replace")
    try:
        data: Any = json.loads(text) if text else None
    except ValueError:
        data = text
    if not 200 <= response.status < 300:
        # An error page can quote the request it was given, or only the start of the token in it.
        quoted = bool(token) and token[:24] in text
        raise _api_error(response.status, None if quoted else data, verb, action)
    total = str(response.headers.get("x-total-count") or "")
    return ApiResult(data, response.status, int(total) if total.isdigit() else None)


def _api_error(status: int, data: Any, verb: str, action: str) -> OpError:
    errors = data.get("errors") if isinstance(data, dict) else None
    if not isinstance(errors, list):
        errors = []
    details: dict[str, Any] = {"action": action, "status": status}
    if errors:
        details["errors"] = [
            {k: e.get(k) for k in ("code", "property", "message") if e.get(k)} for e in errors if isinstance(e, dict)
        ]
    elif data not in (None, ""):
        details["errors"] = (data if isinstance(data, str) else json.dumps(data, ensure_ascii=False))[:300]

    if status == 401:
        return _not_logged_in(details)
    if status == 403 and any(isinstance(e, dict) and e.get("code") == "FORBIDDEN" for e in errors):
        return OpError(
            "feature_locked",
            "Infinite Backlog does not allow this for your account. It is often a supporter feature.",
            hint="Check what your account includes on the website.",
            failure="api",
            details=details,
        )
    if status == 404:
        return OpError("api_error", "Infinite Backlog found nothing for this request.",
                       hint="Check the id or the name, then try again.", failure="not_found", details=details)
    hint = "Check the values, then try again."
    if status >= 500:
        hint = "Wait a moment, then try again."
        if verb in _NEVER_REPEATED:
            hint = "Check whether the change was saved before you try again."
    return OpError("api_error", f"Infinite Backlog refused the request with status {status}.", hint=hint,
                   failure="api", details=details)


def _not_logged_in(details: Mapping[str, Any] | None = None) -> OpError:
    return OpError("not_logged_in", "You are not signed in to Infinite Backlog.",
                   hint="Run ibl login in a terminal.", failure="sign_in", details=details)


def unexpected_reply(action: str) -> OpError:
    return OpError("unexpected_reply", "Infinite Backlog sent an answer that could not be understood.",
                   hint="Try again in a moment. Nothing was changed.", failure="api", details={"action": action})


def rows_of(data: Any, action: str) -> list[dict]:
    if data is None:
        return []
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise unexpected_reply(action)
    return data


def _user_from(data: Any) -> User:
    if not isinstance(data, dict) or not str(data.get("id") or "").isdigit() or not int(data["id"]):
        raise unexpected_reply("read_user")
    settings = data.get("settings")
    preferences = settings.get("preferences") if isinstance(settings, dict) else None
    language = preferences.get("review_language") if isinstance(preferences, dict) else None
    return User(int(data["id"]), str(data.get("username") or ""), language or "en", data.get("currency"))
